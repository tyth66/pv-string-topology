"""End-to-end association integration with real contracts and component identities."""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("sqlalchemy")
pytest.importorskip("pydantic_settings")
pytest.importorskip("httpx")
pytest.importorskip("multipart")
pytest.importorskip("celery")
pytest.importorskip("redis")

from fastapi.testclient import TestClient

from pv_service import worker
from pv_service.api import create_app
from pv_service.database import Repository
from pv_topology.contracts.association import associate
from pv_topology.contracts.bundle import build_bundle, read_bundle
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.contracts.electrical_tree import project_topology
from pv_topology.contracts.snapshot import StationSnapshot
from test_association_api import (
    ALICE_HEADERS,
    BOB_HEADERS,
    FakeStorage,
    _settings,
    _worker_dependencies,
)
from test_device_snapshot import _inverter, _mppt, _payload, _string


def _target(uid: str) -> dict[str, Any]:
    return {
        "status": "confirmed",
        "target_uid": uid,
        "candidates": [],
        "method": "observed",
        "basis": "原图与接入表确认",
        "evidence_uids": ["ev-original"],
    }


def _drawing_snapshot() -> StationSnapshot:
    frame_uid = "frame-1"
    unit_uid = "unit-1"
    source_uid = "source-1"
    evidence_uid = "ev-original"
    polygon = [[10.0, 10.0], [20.0, 10.0], [20.0, 16.0], [10.0, 16.0]]
    topology = {
        "station": {"uid": "station-1", "code": None, "name": "integration", "evidence_uids": []},
        "coordinate_frames": [{
            "uid": frame_uid,
            "type": "pdf_display",
            "unit": "pt",
            "origin": [0.0, 0.0],
            "x_direction": "right",
            "y_direction": "down",
            "bounds": [0.0, 0.0, 100.0, 100.0],
            "rotation_deg": 0,
            "registration_status": "independent",
        }],
        "coordinate_transforms": [],
        "modules": [{
            "uid": "module-1",
            "code": "MOD-001",
            "original_code": "M01",
            "code_source": "drawing",
            "evidence_uids": [evidence_uid],
            "geometry": {"coordinate_frame_uid": frame_uid, "polygon": polygon},
        }],
        "strings": [{
            "uid": "string-1",
            "code": "STR-001",
            "original_code": "S01",
            "code_source": "drawing",
            "label_status": "observed",
            "evidence_uids": [evidence_uid],
        }],
        "inverters": [{
            "uid": "inv-1",
            "code": "INV-001",
            "original_code": "INV01",
            "code_source": "drawing",
            "evidence_uids": [evidence_uid],
            "access_diagram": {"status": "present"},
        }],
        "mppts": [{
            "uid": "mppt-1",
            "code": "MPPT-001",
            "original_code": "MPPT1",
            "code_source": "drawing",
            "evidence_uids": [evidence_uid],
        }],
        "terminals": [{
            "uid": "term-1",
            "code": "TERM-001",
            "original_code": None,
            "code_source": "generated",
            "evidence_uids": [evidence_uid],
        }],
        "relations": {
            "mppt_inverters": [{
                "uid": "rel-mppt-inverter",
                "source_uid": "mppt-1",
                "target": _target("inv-1"),
            }],
            "terminal_mppts": [{
                "uid": "rel-terminal-mppt",
                "source_uid": "term-1",
                "target": _target("mppt-1"),
            }],
            "string_connections": [{
                "uid": "connection-1",
                "string_uid": "string-1",
                "inverter": _target("inv-1"),
                "mppt": _target("mppt-1"),
                "terminal": _target("term-1"),
                "connection_order": {
                    "status": "confirmed",
                    "value": 1,
                    "basis": "接入表第一行",
                    "evidence_uids": [evidence_uid],
                },
            }],
            "series": [{
                "uid": "series-1",
                "string_uid": "string-1",
                "module_uids": ["module-1"],
                "ordered_module_uids": ["module-1"],
                "confirmed_segments": [],
                "membership": {
                    "status": "confirmed",
                    "method": "observed",
                    "basis": "原图组串路径",
                    "evidence_uids": [evidence_uid],
                },
                "order": {
                    "status": "confirmed",
                    "method": "observed",
                    "basis": "原图单组件组串",
                    "evidence_uids": [evidence_uid],
                },
            }],
        },
    }
    evidence = {
        "sources": [{
            "uid": source_uid,
            "role": "main",
            "filename": "array.pdf",
            "media_type": "application/pdf",
            "sha256": "a" * 64,
            "size_bytes": 1234,
        }],
        "units": [{
            "uid": unit_uid,
            "source_uid": source_uid,
            "frame_uid": frame_uid,
            "kind": "pdf_page",
            "page": 1,
            "layout": None,
            "decision": "extract",
            "duplicate_of": None,
            "reason": "组串接线与原图坐标",
        }],
        "evidence": [{
            "uid": evidence_uid,
            "unit_uid": unit_uid,
            "coordinate_frame_uid": frame_uid,
            "bbox": [10.0, 10.0, 20.0, 16.0],
            "description": "原图组件轮廓与接入位置",
        }],
    }
    report = {
        "status": "completed",
        "unresolved_count": 0,
        "summary": {"module_count": 1, "assigned_module_count": 1, "string_count": 1},
        "counts": {},
        "claims": [],
        "coverage": {},
        "validation": {
            "coverage_complete": True,
            "references_valid": True,
            "replay_consistent": True,
            "revisions_resolved": True,
        },
    }
    return StationSnapshot(topology, evidence, {"issues": []}, report)


class _BundleStorage(FakeStorage):
    """Keep the fake storage surface while reading real 2.0 bundles."""

    def __init__(self) -> None:
        super().__init__()
        self.bundles: dict[str, dict[str, Any]] = {}

    def published_snapshot(self, job_id: str, index: dict[str, Any]) -> StationSnapshot:
        assert index["job_id"] == job_id
        if job_id not in self.bundles:
            raise FileNotFoundError(job_id)
        return read_bundle(deepcopy(self.bundles[job_id]))


def _publish_drawing(repo: Repository, storage: _BundleStorage) -> tuple[str, str]:
    bundle = build_bundle("drawing-1", _drawing_snapshot(), "2026-12-22T00:00:00Z")
    accepted = read_bundle(deepcopy(bundle))
    version = bundle["manifest.json"]["version"]
    assert accepted.topology["modules"][0]["geometry"]["polygon"] == [
        [10.0, 10.0], [20.0, 10.0], [20.0, 16.0], [10.0, 16.0],
    ]

    repo.create("alice", "site-a", "drawing-1", {"main.pdf": "a" * 64}, None, plant_id="819")
    assert repo.claim("drawing-1", "drawing-attempt") is not None
    index = {
        "schema_version": "2.0",
        "job_id": "drawing-1",
        "version": version,
        "preview": False,
        "status": "completed",
        "total": 1,
    }
    assert repo.finish("drawing-1", "drawing-attempt", "completed", {"version": version}, index=index)
    storage.bundles["drawing-1"] = bundle
    storage.originals["drawing-1"] = {"main.pdf": b"%PDF-1.7 original"}
    return version, bundle["evidence.json"]["sources"][0]["sha256"]


def _devices(active_string: str) -> dict[str, Any]:
    inverter = _inverter("inv-device-1", [
        _mppt("device-mppt-1", 1, [
            _string("device-string-a", 1, is_main=active_string == "device-string-a", count=1),
            _string("device-string-b", 2, is_main=active_string == "device-string-b", count=1),
        ]),
    ])
    inverter["name"] = "INV01"
    return _payload([inverter])


def _string_views(tree: dict[str, Any]) -> dict[str, dict[str, Any]]:
    inverter = tree["inverters"][0]
    return {
        string["id"]: string
        for mppt in inverter["mppts"]
        for string in mppt["strings"]
    }


def test_electrical_tree_keeps_confirmed_path_without_attaching_disputed_members():
    drawing = _drawing_snapshot()
    drawing.topology["relations"]["series"][0]["membership"]["status"] = "unresolved"
    devices = read_devices(_devices("device-string-a"), "819")
    mapping = associate(drawing, devices, drawing_version="v1")
    tree = project_topology(mapping, drawing, devices)
    active = _string_views(tree)["device-string-a"]
    assert active["association"]["status"] == "confirmed"
    assert active["association"]["membership_status"] == "unresolved"
    assert active["components"] == []
    assert [m["module_uid"] for m in tree["unassigned_components"]] == ["module-1"]
    assert tree["unassociated_drawing_strings"] == []
    assert not tree["coverage"]["four_level_complete"]
    assert not tree["coverage"]["drawing_paths_complete"]
    assert tree["coverage"]["active_strings_with_modules"] == 0
    assert tree["coverage"]["count_basis"] == {"membership_unresolved": 1}


def test_electrical_tree_separates_possible_devices_and_rejects_tampered_mapping():
    drawing = _drawing_snapshot()
    devices = read_devices(_payload([
        _inverter(key, [_mppt(key + "-m", 1, [_string(key + "-s", 1)])]) for key in ("one", "two")
    ]), "819")
    mapping = associate(drawing, devices, drawing_version="v1", component_ids={"module-1": "c1"})
    tree = project_topology(mapping, drawing, devices)
    for inv in tree["inverters"]:
        slot = inv["mppts"][0]["strings"][0]
        assert slot["association"]["status"] == "candidate"
        assert not slot["components"] and "drawing" not in slot
    pending, = tree["unassociated_drawing_strings"]
    assert [m["component_id"] for m in pending["components"]] == ["c1"]
    assert pending["association"]["status"] == "candidate"
    assert tree["unassigned_components"] == []
    assert tree["coverage"]["drawing_paths_complete"]
    assert not tree["coverage"]["four_level_complete"]
    assert tree["coverage"]["active_strings_with_modules"] == 0
    mapping["strings"]["string-1"]["device_string_id"] = "one-s"
    with pytest.raises(ValueError, match="Unconfirmed paths"):
        project_topology(mapping, drawing, devices)


def test_drawing_tree_never_promotes_unverified_parent_or_device_mppt():
    drawing = _drawing_snapshot()
    devices = read_devices(_devices("device-string-a"), "819")
    edges = drawing.topology["relations"]
    edges["mppt_inverters"][0]["source_checks"] = {"target": "not_checked"}
    edges["string_connections"][0]["source_checks"] = dict(inverter="supported", mppt="not_checked",
                                                           terminal="unresolved", connection_order="supported")
    mapping = associate(drawing, devices, drawing_version="v1")
    tree = project_topology(mapping, drawing, devices)
    inverter, = tree["drawing_inverters"]
    assert inverter["mppts"] == []
    assert inverter["string_uids_without_mppt"] == ["string-1"]
    unplaced, = tree["unparented_drawing_mppts"]
    assert (unplaced["uid"], unplaced["parent_check"]) == ("mppt-1", "not_checked")
    assert tree["coverage"]["drawing_strings_with_mppt"] == 0
    assert not tree["coverage"]["drawing_paths_complete"]
    edges["string_connections"][0]["source_checks"]["inverter"] = "unresolved"
    mapping = associate(drawing, devices, drawing_version="v2")
    tree = project_topology(mapping, drawing, devices)
    assert tree["unparented_drawing_string_uids"] == ["string-1"]
    assert tree["drawing_inverters"][0]["string_uids_without_mppt"] == []
    pending, = tree["unassociated_drawing_strings"]
    assert pending["drawing"]["inverter_uid"] is None
    assert pending["drawing"]["mppt_uid"] is None


def test_unparented_track_keeps_string_index_without_a_complete_drawing_path():
    drawing = _drawing_snapshot()
    relations = drawing.topology["relations"]
    relations["mppt_inverters"][0]["source_checks"] = {"target": "not_checked"}
    relations["string_connections"][0]["source_checks"] = {
        "inverter": "unresolved", "mppt": "supported", "connection_order": "unresolved"}
    devices = read_devices(_devices("device-string-a"), "819")
    mapping = associate(drawing, devices, drawing_version="v1")
    tree = project_topology(mapping, drawing, devices)
    track, = tree["unparented_drawing_mppts"]
    assert track["string_uids"] == ["string-1"]
    assert not tree["coverage"]["drawing_paths_complete"]
    assert tree["coverage"]["drawing_strings_with_mppt"] == 0


def test_device_path_uses_json_mppt_and_drawing_count_without_inventing_access():
    drawing = _drawing_snapshot()
    relations = drawing.topology["relations"]
    relations["string_connections"][0]["source_checks"] = {
        "inverter": "supported", "mppt": "unresolved", "terminal": "unresolved", "connection_order": "supported"}
    raw = _devices("device-string-a")
    raw["result"]["data"]["electrical_structure"]["inverters"][0]["mppts"][0]["strings"][0]["componentCount"] = None
    devices = read_devices(raw, "819")
    mapping = associate(drawing, devices, drawing_version="v1")
    assert not project_topology(mapping, drawing, devices)["coverage"]["four_level_complete"]
    mapping = associate(drawing, devices, drawing_version="v1", component_ids={"module-1": "c1"})
    tree = project_topology(mapping, drawing, devices)
    coverage = tree["coverage"]
    assert coverage["four_level_complete"] and not coverage["drawing_paths_complete"]
    assert coverage["mppt_check"] == {"unobserved": 1}
    assert coverage["configured_active_strings"] == 0 and coverage["count_basis"] == {"drawing": 1}
    assert _string_views(tree)["device-string-a"]["drawing"]["mppt_uid"] is None


def test_electrical_tree_keeps_the_located_model_separate_from_both_snapshots():
    drawing = _drawing_snapshot()
    drawing.topology["terminals"][0]["usage_status"] = "used"
    devices = read_devices(_devices("device-string-a"), "819")
    located = dict(model="MAX 110KTL3-X LV", evidence_uid="ev-original", unit_uid="unit-1",
                   code_word=8, model_words=[11, 12])
    mapping = associate(drawing, devices, drawing_version="v1", observations={"inverter_models": {"inv-1": located}})
    tree = project_topology(mapping, drawing, devices)
    original, = tree["drawing_inverters"]
    assert original["model"] is None
    assert original["model_observation"] == dict(located, coordinate_frame_uid="frame-1")
    assert tree["inverters"][0].get("model") == devices.inverters[0].get("model")


def test_electrical_tree_preserves_device_mppt_and_drawing_discrepancy():
    drawing = _drawing_snapshot()
    drawing.topology["mppts"][0]["original_code"] = "MPPT3"
    devices = read_devices(_devices("device-string-a"), "819")
    mapping = associate(drawing, devices, drawing_version="v1")
    tree = project_topology(mapping, drawing, devices)
    track = tree["inverters"][0]["mppts"][0]
    assert track["mpptNo"] == 1
    original, = tree["drawing_inverters"][0]["mppts"]
    assert original["original_code"] == "MPPT3" and original["string_uids"] == ["string-1"]
    assert original["source_frame_uids"] == ["frame-1"]
    assert tree["coverage"]["mppt_check"] == {"different": 1}
    assert tree["coverage"]["idle_strings"] == 1
    row = track["strings"][0]["association"]
    assert (row["drawing_mppt_no"], row["device_mppt_no"], row["mppt_check"]) == (3, 1, "different")


def test_component_tree_lookup_and_rematch_use_real_contracts(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    repo = Repository(settings)
    storage = _BundleStorage()
    drawing_version, source_digest = _publish_drawing(repo, storage)
    queued: list[str] = []
    provider_calls: list[tuple[str, str]] = []
    device_payload = {"value": _devices("device-string-a")}

    def fetch_devices(owner: str, plant_id: str) -> dict[str, Any]:
        provider_calls.append((owner, plant_id))
        return deepcopy(device_payload["value"])

    app = create_app(settings, repository=repo, storage=storage, enqueue=queued.append)
    with TestClient(app) as client:
        created = client.post(
            "/plants/819/associations",
            headers=ALICE_HEADERS,
            data={"drawing_job_id": "drawing-1"},
        )
        assert created.status_code == 202
        first_run = created.json()["run_id"]
        assert queued == [first_run]

        first = worker.execute_job(
            first_run,
            dependencies=_worker_dependencies(settings, repo, storage, fetcher=fetch_devices),
        )
        assert first["status"] == "completed"
        first_mapping_id = first["mapping_id"]

        first_view = client.get(f"/associations/{first_run}", headers=ALICE_HEADERS).json()
        assert first_view["status"] == "completed"
        assert first_view["drawing_version"] == drawing_version
        first_device_version = first_view["device_version"]

        mapping = client.get(f"/mappings/{first_mapping_id}", headers=ALICE_HEADERS)
        assert mapping.status_code == 200
        component_id = mapping.json()["component_ids"]["module-1"]
        assert mapping.json()["strings"]["string-1"]["device_string_id"] == "device-string-a"

        space = client.get(f"/mappings/{first_mapping_id}/space", headers=ALICE_HEADERS)
        assert space.status_code == 200
        assert space.json()["mapping_id"] == first_mapping_id
        assert space.json()["drawing_version"] == drawing_version
        point = space.json()["modules"]["module-1"]
        assert point["component_id"] == component_id
        assert point["centroid"] == [15, 13]
        assert point["drawing_string_uid"] == "string-1"
        assert point["device_string_id"] == "device-string-a"
        assert point["association_status"] == "confirmed"

        tree = client.get(f"/mappings/{first_mapping_id}/devices", headers=ALICE_HEADERS)
        assert tree.status_code == 200
        assert tree.json()["inverters"][0]["id"] == "inv-device-1"
        assert tree.json()["inverters"][0]["association"]["status"] == "confirmed"
        strings = _string_views(tree.json())
        attached = strings["device-string-a"]["association"]
        assert attached["status"] == "confirmed"
        assert attached["module_uids"] == ["module-1"]
        assert attached["component_ids_by_module_uid"] == {"module-1": component_id}
        assert strings["device-string-b"]["association"]["status"] == "idle"

        topology = client.get(f"/mappings/{first_mapping_id}/topology", headers=ALICE_HEADERS)
        assert topology.status_code == 200
        body = topology.json()
        assert body["mapping_id"] == first_mapping_id
        assert body["drawing_version"] == drawing_version
        assert body["device_version"] == first_device_version
        assert body["unassociated_drawing_strings"] == body["unassigned_components"] == []
        assert body["coverage"]["four_level_complete"] and body["coverage"]["drawing_paths_complete"]
        assert body["coverage"]["active_strings_with_modules"] == body["coverage"]["configured_active_strings"] == 1
        assert body["coverage"]["count_basis"] == {"matched": 1}
        assert body["coordinate_frames"][0]["page"] == 1
        assert body["coordinate_frames"][0]["source_uid"] == body["sources"][0]["uid"]
        active = _string_views(body)["device-string-a"]
        assert active["association"]["mppt_check"] == "matched"
        assert active["drawing"]["original_code"] == "S01"
        assert active["drawing"]["source_frame_uids"] == ["frame-1"]
        assert active["drawing"]["mppt_uid"] == body["drawing_inverters"][0]["mppts"][0]["uid"]
        assert active["drawing"]["inverter_uid"] == body["drawing_inverters"][0]["uid"]
        assert active["components"] == [dict(
            module_uid="module-1", component_id=component_id, original_code="M01",
            geometry=_drawing_snapshot().topology["modules"][0]["geometry"],
        )]
        assert _string_views(body)["device-string-b"]["components"] == []

        module = client.get(
            f"/mappings/{first_mapping_id}/modules/module-1", headers=ALICE_HEADERS,
        )
        assert module.status_code == 200
        assert module.json()["component_id"] == component_id
        assert module.json()["device_inverter_id"] == "inv-device-1"
        assert module.json()["device_string_id"] == "device-string-a"
        assert module.json()["component_ids_by_module_uid"] == {"module-1": component_id}

        component = client.get(
            f"/plants/819/components/{component_id}",
            params={"mapping_id": first_mapping_id},
            headers=ALICE_HEADERS,
        )
        assert component.status_code == 200
        component_body = component.json()
        assert component_body["component_id"] == component_id
        assert component_body["history"][0]["kind"] == "drawing"
        assert component_body["history"][0]["version"] == drawing_version
        assert component_body["history"][0]["reference_id"] == "module-1"
        assert component_body["history"][0]["source_digest"] == source_digest
        assert component_body["history"][0]["geometry"] == [
            [10.0, 10.0], [20.0, 10.0], [20.0, 16.0], [10.0, 16.0],
        ]
        assert component_body["history"][0]["evidence"]["evidence_uids"] == ["ev-original"]
        assert component_body["electrical"][0]["device_string_id"] == "device-string-a"
        assert component_body["electrical"][0]["device_inverter_id"] == "inv-device-1"

        for path in (
            f"/associations/{first_run}",
            f"/mappings/{first_mapping_id}",
            f"/mappings/{first_mapping_id}/devices",
            f"/mappings/{first_mapping_id}/topology",
            f"/mappings/{first_mapping_id}/space",
            f"/mappings/{first_mapping_id}/modules/module-1",
            f"/plants/819/components/{component_id}",
        ):
            assert client.get(path, headers=BOB_HEADERS).status_code == 404

        device_payload["value"] = _devices("device-string-b")
        rematch_response = client.post(
            f"/associations/{first_run}/rematch", headers=ALICE_HEADERS,
        )
        assert rematch_response.status_code == 202
        rematch_run = rematch_response.json()["run_id"]
        assert rematch_run != first_run
        assert rematch_response.json()["drawing_job_id"] == "drawing-1"
        assert queued == [first_run, rematch_run]

        rematched = worker.execute_job(
            rematch_run,
            dependencies=_worker_dependencies(settings, repo, storage, fetcher=fetch_devices),
        )
        assert rematched["status"] == "completed"
        second_mapping_id = rematched["mapping_id"]
        assert second_mapping_id != first_mapping_id
        second_view = client.get(f"/associations/{rematch_run}", headers=ALICE_HEADERS).json()
        assert second_view["previous_mapping_id"] == first_mapping_id
        assert second_view["device_version"] != first_device_version

        second_module = client.get(
            f"/mappings/{second_mapping_id}/modules/module-1", headers=ALICE_HEADERS,
        ).json()
        assert second_module["component_id"] == component_id
        second_space = client.get(f"/mappings/{second_mapping_id}/space", headers=ALICE_HEADERS).json()
        assert second_space["modules"]["module-1"]["component_id"] == component_id
        assert second_space["modules"]["module-1"]["device_string_id"] == "device-string-b"
        assert second_module["device_inverter_id"] == "inv-device-1"
        assert second_module["device_string_id"] == "device-string-b"

        second_tree = client.get(
            f"/mappings/{second_mapping_id}/devices", headers=ALICE_HEADERS,
        ).json()
        second_strings = _string_views(second_tree)
        assert second_strings["device-string-a"]["association"]["status"] == "idle"
        rebound = second_strings["device-string-b"]["association"]
        assert rebound["status"] == "confirmed"
        assert rebound["component_ids_by_module_uid"] == {"module-1": component_id}
        for version, target in ((first_mapping_id, "device-string-a"), (second_mapping_id, "device-string-b")):
            current = client.get(f"/mappings/{version}/topology", headers=ALICE_HEADERS).json()
            assert current["mapping_id"] == version
            slots = _string_views(current)
            assert [key for key, slot in slots.items() if slot["components"]] == [target]
            assert slots[target]["components"][0]["component_id"] == component_id

        rematched_component = client.get(
            f"/plants/819/components/{component_id}",
            params={"mapping_id": second_mapping_id},
            headers=ALICE_HEADERS,
        ).json()
        assert rematched_component["component_id"] == component_id
        assert len(rematched_component["history"]) == 1
        assert rematched_component["electrical"][0]["device_string_id"] == "device-string-b"

        historical = client.get(
            f"/mappings/{first_mapping_id}/modules/module-1", headers=ALICE_HEADERS,
        ).json()
        assert historical["device_string_id"] == "device-string-a"
        assert provider_calls == [("alice", "819"), ("alice", "819")]
    repo.close()
