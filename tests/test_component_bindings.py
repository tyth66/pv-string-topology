from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from typing import Any

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from pv_service.components import ComponentBinding, ComponentRegistry
from pv_topology.contracts.snapshot import StationSnapshot


def _polygon(offset: float = 0.0) -> list[list[float]]:
    return [[offset, 0.0], [offset + 4.0, 0.0], [offset + 4.0, 2.0], [offset, 2.0]]


def _snapshot(
    digest: str,
    modules: list[tuple[str, list[list[float]]]],
    *,
    source_uid: str = "source-1",
    unit_uid: str = "unit-1",
    frame_uid: str = "frame-1",
    page: int = 1,
    registrations: list[dict[str, Any]] | None = None,
) -> StationSnapshot:
    source = {"uid": source_uid, "role": "main", "sha256": digest}
    unit = {
        "uid": unit_uid,
        "source_uid": source_uid,
        "frame_uid": frame_uid,
        "kind": "pdf_page",
        "page": page,
        "layout": None,
    }
    evidence_rows = []
    module_rows = []
    for module_uid, polygon in modules:
        evidence_uid = f"ev-{module_uid}"
        evidence_rows.append({
            "uid": evidence_uid,
            "unit_uid": unit_uid,
            "coordinate_frame_uid": frame_uid,
            "bbox": [0.0, 0.0, 10.0, 10.0],
        })
        module_rows.append({
            "uid": module_uid,
            "geometry": {"coordinate_frame_uid": frame_uid, "polygon": polygon},
            "evidence_uids": [evidence_uid],
        })
    topology = {
        "station": {"uid": "station-1"},
        "coordinate_frames": [{"uid": frame_uid}],
        "coordinate_transforms": [],
        "modules": module_rows,
        "cross_file_registrations": list(registrations or []),
    }
    evidence = {
        "sources": [source],
        "units": [unit],
        "evidence": evidence_rows,
    }
    return StationSnapshot(topology, evidence, {"issues": []}, {"status": "completed"})


def _registration(uid: str, left: str, right: str, *, status: str = "confirmed") -> dict[str, Any]:
    return {
        "uid": uid,
        "left": {"booklet_id": "main", "unit_uid": "unit-left", "region_id": None, "object_uid": left},
        "right": {"booklet_id": "ref", "unit_uid": "unit-right", "region_id": None, "object_uid": right},
        "judgment": "matched" if status == "confirmed" else "uncertain",
        "status": status,
        "evidence_class": "direct" if status == "confirmed" else "unresolved",
    }


def _registry() -> ComponentRegistry:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    return ComponentRegistry(engine)


def test_bind_is_idempotent_scoped_and_reuses_exact_source_geometry() -> None:
    registry = _registry()
    digest = "a" * 64
    first = _snapshot(digest, [("M17", _polygon())])

    initial = registry.bind("alice", "plant-1", "drawing-v1", first)
    assert list(initial) == ["M17"]
    component_id = initial["M17"]
    assert registry.bind("alice", "plant-1", "drawing-v1", first) == initial

    second = _snapshot(
        digest,
        [("M42", _polygon())],
        source_uid="renamed-source",
        unit_uid="renamed-unit",
        frame_uid="renamed-frame",
    )
    assert registry.bind("alice", "plant-1", "drawing-v2", second) == {"M42": component_id}

    other_plant = registry.bind("alice", "plant-2", "drawing-v1", first)
    assert other_plant["M17"] != component_id
    assert registry.bind("bob", "plant-1", "drawing-v1", first)["M17"] != component_id

    record = registry.get("alice", "plant-1", component_id)
    assert record is not None
    assert record["component_id"] == component_id
    assert [(row["kind"], row["version"], row["reference_id"]) for row in record["history"]] == [
        ("drawing", "drawing-v1", "M17"),
        ("drawing", "drawing-v2", "M42"),
    ]
    assert record["history"][0]["basis"] == "initial_registration"
    assert record["history"][1]["basis"] == "source_geometry"
    assert registry.get("bob", "plant-1", component_id) is None


def test_bind_does_not_infer_identity_from_geometry_alone() -> None:
    registry = _registry()
    digest = "a" * 64
    first = registry.bind("alice", "plant-1", "drawing-v1", _snapshot(digest, [("M1", _polygon())]))
    component_id = first["M1"]

    moved = registry.bind(
        "alice", "plant-1", "drawing-v2", _snapshot(digest, [("M1", _polygon(0.5))]),
    )
    assert moved["M1"] != component_id

    revised_source = registry.bind(
        "alice", "plant-1", "drawing-v3", _snapshot("b" * 64, [("M1", _polygon())]),
    )
    assert revised_source["M1"] not in {component_id, moved["M1"]}

    with pytest.raises(ValueError, match="already bound"):
        registry.bind("alice", "plant-1", "drawing-v1", _snapshot(digest, [("M1", _polygon(0.5))]))
    record = registry.get("alice", "plant-1", component_id)
    assert record is not None
    assert len(record["history"]) == 1


def test_bind_is_idempotent_after_json_float_roundtrip() -> None:
    registry = _registry()
    polygon = [[0.0, 0.0], [4.0, 0.0], [4.0, 2.0], [0.0, 2.0]]
    snapshot = _snapshot("a" * 64, [("M17", polygon)])
    initial = registry.bind("alice", "plant-1", "drawing-v1", snapshot)
    where = (
        ComponentBinding.owner == "alice",
        ComponentBinding.plant_id == "plant-1",
        ComponentBinding.version == "drawing-v1",
        ComponentBinding.reference_id == "M17",
    )
    with Session(registry.engine) as session, session.begin():
        row = session.scalars(select(ComponentBinding).where(*where)).one()
        row.geometry = [[0.0, 0.0], [4.0, 0.0], [4.0, 2.0000000000000004], [0.0, 2.0]]
    with Session(registry.engine) as session:
        assert session.scalars(select(ComponentBinding.geometry).where(*where)).one()[2][1] == 2.0000000000000004
    assert registry.bind("alice", "plant-1", "drawing-v1", snapshot) == initial

def test_verified_cross_link_reuses_identity_and_unconfirmed_link_does_not() -> None:
    registry = _registry()
    old_component = registry.bind(
        "alice", "plant-1", "drawing-v1", _snapshot("a" * 64, [("M-OLD", _polygon())]),
    )["M-OLD"]

    confirmed = _snapshot(
        "b" * 64,
        [("M-NEW", _polygon(20.0))],
        registrations=[_registration("link-confirmed", "M-NEW", "M-OLD")],
    )
    assert registry.bind("alice", "plant-1", "drawing-v2", confirmed) == {"M-NEW": old_component}

    followup = _snapshot(
        "b" * 64,
        [("M-NEW-COPY", _polygon(20.0))],
        source_uid="source-copy",
        unit_uid="unit-copy",
        frame_uid="frame-copy",
    )
    assert registry.bind("alice", "plant-1", "drawing-v3", followup) == {"M-NEW-COPY": old_component}

    unconfirmed = _snapshot(
        "c" * 64,
        [("M-MAYBE", _polygon(30.0))],
        registrations=[_registration("link-unconfirmed", "M-MAYBE", "M-OLD", status="unresolved")],
    )
    maybe_component = registry.bind("alice", "plant-1", "drawing-v4", unconfirmed)["M-MAYBE"]
    assert maybe_component != old_component

    record = registry.get("alice", "plant-1", old_component)
    assert record is not None
    assert record["history"][1]["basis"] == "verified_cross_link"
    assert record["history"][1]["evidence"]["cross_link_uids"] == ["link-confirmed"]


def test_conflicting_verified_links_leave_modules_unresolved() -> None:
    registry = _registry()
    digest = "a" * 64
    base = registry.bind(
        "alice",
        "plant-1",
        "drawing-v1",
        _snapshot(digest, [("M1", _polygon()), ("M2", _polygon(10.0))]),
    )
    assert len(set(base.values())) == 2

    conflicting = _snapshot(
        digest,
        [("M1", _polygon()), ("M2", _polygon(10.0))],
        registrations=[_registration("link-conflict", "M1", "M2")],
    )
    assert registry.bind("alice", "plant-1", "drawing-v2", conflicting) == {}
    assert registry.bind("alice", "plant-1", "drawing-v2", conflicting) == {}
    for component_id in base.values():
        record = registry.get("alice", "plant-1", component_id)
        assert record is not None
        assert len(record["history"]) == 1

    without_link = _snapshot(digest, [("M1", _polygon()), ("M2", _polygon(10.0))])
    assert registry.bind("alice", "plant-1", "drawing-v3", without_link) == base


def test_link_is_versioned_immutable_and_reported_in_history() -> None:
    registry = _registry()
    bound = registry.bind("alice", "plant-1", "drawing-v1", _snapshot("a" * 64, [("M1", _polygon())]))
    component_id = bound["M1"]
    other_component = registry.bind("alice", "plant-1", "drawing-v2", _snapshot("b" * 64, [("M2", _polygon(10.0))]))["M2"]

    image = registry.link(
        "alice", "plant-1", component_id, "image", "ortho-v1", "P5",
        evidence={"registration": "verified-control-points", "outline_iou": 0.99},
    )
    assert image["kind"] == "image"
    assert image["version"] == "ortho-v1"
    assert image["reference_id"] == "P5"
    assert registry.link(
        "alice", "plant-1", component_id, "image", "ortho-v1", "P5",
        evidence={"outline_iou": 0.99, "registration": "verified-control-points"},
    ) == image

    registry.link(
        "alice", "plant-1", component_id, "defect", "inspection-1", "D9",
        evidence={"image_version": "ortho-v1", "image_component_id": "P5", "identity_version": "drawing-v1"},
    )
    registry.link(
        "alice", "plant-1", component_id, "defect", "inspection-2", "D9",
        evidence={"image_version": "ortho-v2", "image_component_id": "P5", "identity_version": "drawing-v1"},
    )

    with pytest.raises(ValueError, match="immutably"):
        registry.link(
            "alice", "plant-1", other_component, "image", "ortho-v1", "P5",
            evidence={"registration": "verified-control-points", "outline_iou": 0.99},
        )
    with pytest.raises(ValueError, match="Unknown station component"):
        registry.link("alice", "plant-2", component_id, "image", "ortho-v3", "P6")

    record = registry.get("alice", "plant-1", component_id)
    assert record is not None
    assert [(row["kind"], row["version"], row["reference_id"]) for row in record["history"]] == [
        ("drawing", "drawing-v1", "M1"),
        ("image", "ortho-v1", "P5"),
        ("defect", "inspection-1", "D9"),
        ("defect", "inspection-2", "D9"),
    ]
    assert record["history"][2]["evidence"]["image_component_id"] == "P5"


def test_concurrent_binds_return_one_component_identity() -> None:
    registry = _registry()
    digest = "a" * 64

    def bind(version: str) -> str:
        snapshot = _snapshot(digest, [(f"M-{version}", _polygon())])
        return registry.bind("alice", "plant-1", version, snapshot)[f"M-{version}"]

    with ThreadPoolExecutor(max_workers=4) as pool:
        component_ids = list(pool.map(bind, [f"v{index}" for index in range(4)]))
    assert len(set(component_ids)) == 1
