from __future__ import annotations

from typing import Any

import pytest

pytest.importorskip("sqlalchemy")

from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from pv_service.components import ComponentRegistry
from pv_topology.contracts.snapshot import StationSnapshot


def _polygon(offset: float = 0.0) -> list[list[float]]:
    return [[offset, 0.0], [offset + 4.0, 0.0], [offset + 4.0, 2.0], [offset, 2.0]]


def _rotated_polygon(offset: float = 0.0) -> list[list[float]]:
    return [[offset, 2.0], [offset, 0.0], [offset + 4.0, 0.0], [offset + 4.0, 2.0]]


def _page_snapshot(
    pages: list[dict[str, Any]],
) -> StationSnapshot:
    topology: dict[str, Any] = {
        "station": {"uid": "station-1"},
        "coordinate_frames": [],
        "coordinate_transforms": [],
        "modules": [],
        "cross_file_registrations": [],
    }
    evidence: dict[str, Any] = {"sources": [], "units": [], "evidence": []}
    for page in pages:
        source_uid = page["source_uid"]
        unit_uid = page["unit_uid"]
        frame_uid = page["frame_uid"]
        evidence["sources"].append(
            {
                "uid": source_uid,
                "role": "main",
                "sha256": page["digest"],
            }
        )
        unit = {
            "uid": unit_uid,
            "source_uid": source_uid,
            "frame_uid": frame_uid,
            "kind": page.get("kind", "pdf_page"),
            "page": page.get("page", 1),
            "layout": page.get("layout"),
        }
        evidence["units"].append(unit)
        topology["coordinate_frames"].append(
            {
                "uid": frame_uid,
                "type": "pdf_display",
                "unit": "pt",
                "bounds": [0.0, 0.0, 100.0, 100.0],
                "x_direction": "right",
                "y_direction": "down",
            }
        )
        for module_uid, polygon in page["modules"]:
            evidence_uid = f"ev-{page['version_id']}-{module_uid}"
            evidence["evidence"].append(
                {
                    "uid": evidence_uid,
                    "unit_uid": unit_uid,
                    "coordinate_frame_uid": frame_uid,
                    "bbox": [0.0, 0.0, 10.0, 10.0],
                }
            )
            topology["modules"].append(
                {
                    "uid": module_uid,
                    "geometry": {"coordinate_frame_uid": frame_uid, "polygon": polygon},
                    "evidence_uids": [evidence_uid],
                }
            )
    return StationSnapshot(topology, evidence, {"issues": []}, {"status": "completed"})


def _page(
    digest: str,
    modules: list[tuple[str, list[list[float]]]],
    *,
    suffix: str,
    page: int = 1,
    **overrides: Any,
) -> dict[str, Any]:
    return {
        "source_uid": f"source-{suffix}",
        "unit_uid": f"unit-{suffix}",
        "frame_uid": f"frame-{suffix}",
        "digest": digest,
        "version_id": suffix,
        "page": page,
        "modules": modules,
        **overrides,
    }


def _registry() -> ComponentRegistry:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    return ComponentRegistry(engine)


def test_reexport_inherits_by_complete_unique_page_layout_and_keeps_history() -> None:
    registry = _registry()
    initial = registry.bind(
        "alice",
        "plant-1",
        "drawing-v1",
        _page_snapshot([_page("a" * 64, [("M-0", _polygon()), ("M-10", _polygon(10.0))], suffix="v1")]),
    )

    exported = _page_snapshot(
        [
            _page(
                "b" * 64,
                [("M-NEW-10", _rotated_polygon(10.0)), ("M-NEW-0", _polygon())],
                suffix="v2",
            )
        ]
    )
    rebound = registry.bind("alice", "plant-1", "drawing-v2", exported)

    assert rebound == {"M-NEW-0": initial["M-0"], "M-NEW-10": initial["M-10"]}
    assert registry.bind("alice", "plant-1", "drawing-v2", exported) == rebound
    record = registry.get("alice", "plant-1", initial["M-0"])
    assert record is not None
    assert [(row["version"], row["reference_id"]) for row in record["history"]] == [
        ("drawing-v1", "M-0"),
        ("drawing-v2", "M-NEW-0"),
    ]
    assert record["history"][1]["basis"] == "reexported_source_page"
    assert record["history"][1]["candidates"] == [initial["M-0"]]


def test_different_drawing_reusing_one_local_coordinate_does_not_inherit() -> None:
    registry = _registry()
    initial = registry.bind(
        "alice",
        "plant-1",
        "drawing-v1",
        _page_snapshot([_page("a" * 64, [("M-0", _polygon()), ("M-10", _polygon(10.0))], suffix="v1")]),
    )
    other = registry.bind(
        "alice",
        "plant-1",
        "drawing-v2",
        _page_snapshot([_page("b" * 64, [("N-0", _polygon()), ("N-20", _polygon(20.0))], suffix="v2")]),
    )

    assert other["N-0"] not in set(initial.values())
    assert other["N-20"] not in set(initial.values())


def test_local_page_change_does_not_inherit_unchanged_neighbor() -> None:
    registry = _registry()
    initial = registry.bind(
        "alice",
        "plant-1",
        "drawing-v1",
        _page_snapshot([_page("a" * 64, [("M-0", _polygon()), ("M-10", _polygon(10.0))], suffix="v1")]),
    )
    changed = registry.bind(
        "alice",
        "plant-1",
        "drawing-v2",
        _page_snapshot([_page("b" * 64, [("M-0", _polygon()), ("M-11", _polygon(11.0))], suffix="v2")]),
    )

    assert set(changed.values()).isdisjoint(initial.values())


def test_identical_page_layouts_with_different_historical_identities_stay_unresolved() -> None:
    registry = _registry()
    registry.bind(
        "alice",
        "plant-1",
        "drawing-v1",
        _page_snapshot(
            [
                _page("a" * 64, [("A-0", _polygon()), ("A-10", _polygon(10.0))], suffix="a"),
                _page("b" * 64, [("B-0", _polygon()), ("B-10", _polygon(10.0))], suffix="b"),
            ]
        ),
    )
    rebound = registry.bind(
        "alice",
        "plant-1",
        "drawing-v2",
        _page_snapshot([_page("c" * 64, [("N-0", _polygon()), ("N-10", _polygon(10.0))], suffix="c")]),
    )

    assert rebound == {}
    history_base = (
        registry.engine.connect()
        .exec_driver_sql(
            "select reference_id, status, basis from station_component_bindings where version = 'drawing-v2'"
        )
        .fetchall()
    )
    assert {row[1] for row in history_base} == {"unresolved"}
    assert {row[2] for row in history_base} == {"unresolved_ambiguous"}


def test_incomplete_layout_metadata_does_not_inherit() -> None:
    registry = _registry()
    initial = registry.bind(
        "alice",
        "plant-1",
        "drawing-v1",
        _page_snapshot([_page("a" * 64, [("M-0", _polygon()), ("M-10", _polygon(10.0))], suffix="v1")]),
    )
    incomplete = registry.bind(
        "alice",
        "plant-1",
        "drawing-v2",
        _page_snapshot(
            [
                _page(
                    "b" * 64,
                    [("N-0", _polygon()), ("N-10", _polygon(10.0))],
                    suffix="v2",
                    kind="cad_layout",
                    page=None,
                    layout=None,
                )
            ]
        ),
    )

    assert set(incomplete.values()).isdisjoint(initial.values())


def test_same_original_single_module_keeps_identity_when_ring_start_changes():
    registry = _registry()
    def bind(version, digest, polygon):
        snap = _page_snapshot([_page(digest, [(version, polygon)], suffix=version)])
        return registry.bind("alice", "plant-1", version, snap)[version]
    first = bind("v1", "a" * 64, _polygon())
    assert bind("v2", "a" * 64, _rotated_polygon()) == first
    assert bind("v3", "b" * 64, _rotated_polygon()) != first


def test_incomplete_layout_in_another_booklet_does_not_reset_verified_page():
    registry = _registry()
    def bind(version, digest):
        snap = _page_snapshot([
            _page(digest, [(version + "M", _polygon()), (version + "N", _polygon(10))], suffix=version),
            _page("c" * 64, [(version + "L", _polygon())], suffix=version + "L",
                  kind="cad_layout", page=None, layout=None),
        ])
        return registry.bind("alice", "plant-1", version, snap)
    first = bind("v1", "a" * 64)
    second = bind("v2", "b" * 64)
    assert second["v2M"] == first["v1M"]
    assert second["v2N"] == first["v1N"]
