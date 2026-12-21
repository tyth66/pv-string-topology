from __future__ import annotations

from copy import deepcopy

from pv_topology.contracts import (
    build_cross_file_registration,
    build_entity_candidate_graph,
    build_station_entity_registry,
    merge_station_snapshots,
)
from pv_topology.contracts.drawing import assessment, uid
from pv_topology.contracts.station_merge import _namespace_snapshot
from pv_topology.contracts.snapshot import StationSnapshot

from test_station_merge import _snapshot


def _snapshot_with_entities(name: str, *, string_code: str = "S01"):
    snapshot = _snapshot(name)
    topology = deepcopy(snapshot.topology)
    topology["strings"] = [{
        "uid": f"string-{name}",
        "code": string_code,
        "original_code": string_code,
        "evidence_uids": [f"ev-{name}"],
    }]
    topology["modules"] = [{
        "uid": f"module-{name}",
        "code": f"{string_code}-01",
        "original_code": None,
        "evidence_uids": [f"ev-{name}"],
    }]
    return type(snapshot)(topology, snapshot.evidence, snapshot.issues, snapshot.report)


def _mergeable_snapshot(name: str):
    snapshot = _snapshot(name)
    topology = deepcopy(snapshot.topology)
    evidence_uid = f"ev-{name}"
    module_uid = f"module-{name}"
    string_uid = f"string-{name}"
    topology["modules"] = [{
        "uid": module_uid,
        "code": "S01-01",
        "original_code": None,
        "evidence_uids": [evidence_uid],
    }]
    topology["strings"] = [{
        "uid": string_uid,
        "code": "S01",
        "original_code": "S01",
        "evidence_uids": [evidence_uid],
        "declared_module_count": 1,
    }]
    topology["relations"] = {
        "series": [{
            "uid": uid("series", string_uid),
            "string_uid": string_uid,
            "module_uids": [module_uid],
            "ordered_module_uids": [module_uid],
            "confirmed_segments": [],
            "membership": assessment(True, "原图组串走线", [evidence_uid]),
            "order": assessment(True, "原图组串走线", [evidence_uid]),
        }],
        "string_connections": [{
            "uid": uid("connection", string_uid),
            "string_uid": string_uid,
            **{
                field: {
                    **assessment(False, "设备关系待核查", [evidence_uid], "reasoned"),
                    "target_uid": None,
                    "observed_code": None,
                    "candidates": [],
                }
                for field in ("inverter", "mppt", "terminal")
            },
        }],
        "terminal_mppts": [],
        "mppt_inverters": [],
    }
    connection_uid = topology["relations"]["string_connections"][0]["uid"]
    issues = [{
        "uid": uid("issue", connection_uid, field),
        "type": "connection_unresolved",
        "status": "unresolved",
        "target_uid": connection_uid,
        "field": field,
        "reason": "设备关系待核查",
        "related_uids": [],
        "candidate_uids": [],
        "evidence_uids": [evidence_uid],
    } for field in ("inverter", "mppt", "terminal")]
    report = deepcopy(snapshot.report)
    report["summary"] = {
        "module_count": 1,
        "assigned_module_count": 1,
        "string_count": 1,
        "series_edge_count": 0,
    }
    report["unresolved_count"] = len(issues)
    evidence = deepcopy(snapshot.evidence)
    evidence["model_confirmation"] = {"schema_version": 1, "batches": []}
    return StationSnapshot(topology, evidence, {"issues": issues}, report)


def test_entity_candidate_graph_matches_same_number_across_booklets():
    localized = [
        ("dc", _namespace_snapshot(_snapshot_with_entities("dc"), "job-1", "dc")),
        ("access", _namespace_snapshot(_snapshot_with_entities("access"), "job-1", "access")),
    ]

    graph = build_entity_candidate_graph("job-1", localized)

    string_nodes = [row for row in graph["nodes"] if row["entity_kind"] == "string"]
    candidates = [
        row for row in graph["candidates"]
        if {row["left"]["object_uid"], row["right"]["object_uid"]}
        == {node["object_uid"] for node in string_nodes}
    ]
    assert len(candidates) == 1
    assert candidates[0]["blocking_basis"] == ["kind", "number"]
    assert candidates[0]["left"]["booklet_id"] == "access"
    assert candidates[0]["right"]["booklet_id"] == "dc"


def test_station_registry_merges_confirmed_entity_and_preserves_sources():
    localized = [
        ("dc", _namespace_snapshot(_snapshot_with_entities("dc"), "job-1", "dc")),
        ("access", _namespace_snapshot(_snapshot_with_entities("access"), "job-1", "access")),
    ]
    graph = build_entity_candidate_graph("job-1", localized)
    string_object_uids = {
        row["object_uid"] for row in graph["nodes"] if row["entity_kind"] == "string"
    }
    candidate = next(
        row for row in graph["candidates"]
        if row["left"]["booklet_id"] == "access"
        and {row["left"]["object_uid"], row["right"]["object_uid"]} <= string_object_uids
    )
    evidence_ids = set(candidate["evidence_uids"])
    registration = build_cross_file_registration(
        "job-1",
        {
            "booklet_id": candidate["left"]["booklet_id"],
                "unit_uid": candidate["left"]["unit_uid"],
            "region_id": None,
            "object_uid": candidate["left"]["object_uid"],
        },
        {
            "booklet_id": candidate["right"]["booklet_id"],
                "unit_uid": candidate["right"]["unit_uid"],
            "region_id": None,
            "object_uid": candidate["right"]["object_uid"],
        },
        judgment="matched",
        status="confirmed",
        basis={"title": [], "number": sorted(evidence_ids), "geometry": []},
        evidence_uids=sorted(evidence_ids),
        reason="两册原图组串编号一致。",
    )

    registry = build_station_entity_registry("job-1", localized, [registration])

    string_sources = [
        row["object_uid"] for row in registry["candidate_graph"]["nodes"]
        if row["entity_kind"] == "string"
    ]
    assert len(string_sources) == 2
    assert registry["source_to_station_uid"][string_sources[0]] == registry["source_to_station_uid"][string_sources[1]]
    merged = [row for row in registry["entities"] if row["entity_kind"] == "string"]
    assert len(merged) == 1
    assert len(merged[0]["sources"]) == 2
    assert next(
        row for row in registry["decisions"] if row["candidate_id"] == candidate["uid"]
    )["status"] == "confirmed"


def test_station_registry_keeps_unconfirmed_candidate_as_unresolved():
    localized = [
        ("dc", _namespace_snapshot(_snapshot_with_entities("dc"), "job-1", "dc")),
        ("access", _namespace_snapshot(_snapshot_with_entities("access"), "job-1", "access")),
    ]

    registry = build_station_entity_registry("job-1", localized)

    assert len(registry["unresolved_decisions"]) == 2
    assert all(row["status"] == "unresolved" for row in registry["unresolved_decisions"])
    string_sources = [
        row["object_uid"] for row in registry["candidate_graph"]["nodes"]
        if row["entity_kind"] == "string"
    ]
    assert registry["source_to_station_uid"][string_sources[0]] != registry["source_to_station_uid"][string_sources[1]]


def test_station_merge_compiles_confirmed_entities_into_one_topology_object():
    booklets = [
        ("dc", _mergeable_snapshot("dc")),
        ("access", _mergeable_snapshot("access")),
    ]
    pending = merge_station_snapshots("job-1", "site", booklets)
    registrations = [{
        **row,
        "judgment": "matched",
        "status": "confirmed",
        "evidence_class": "direct",
        "basis": {"title": [], "number": row["evidence_uids"], "geometry": []},
        "reason": "两册原图编号一致。",
    } for row in pending.topology["cross_file_registrations"]]

    accepted = merge_station_snapshots("job-1", "site", booklets, registrations=registrations)

    registry = accepted.topology["station_entity_registry"]
    assert not registry["unresolved_decisions"]
    assert len(accepted.topology["strings"]) == 1
    assert len(accepted.topology["modules"]) == 1
    assert len(accepted.topology["relations"]["series"]) == 1
    assert len(accepted.topology["relations"]["string_connections"]) == 1
    assert accepted.topology["relations"]["series"][0]["ordered_module_uids"]


def test_station_merge_accepts_new_station_review_evidence_for_entity_decisions():
    booklets = [
        ("dc", _mergeable_snapshot("dc")),
        ("access", _mergeable_snapshot("access")),
    ]
    pending = merge_station_snapshots("job-1", "site", booklets)
    station_evidence = deepcopy(pending.evidence["evidence"][0])
    station_evidence["uid"] = "ev-station-registration-confirmation"
    registrations = [{
        **row,
        "judgment": "matched",
        "status": "confirmed",
        "evidence_class": "direct",
        "basis": {"title": [station_evidence["uid"]], "number": [], "geometry": []},
        "evidence_uids": [station_evidence["uid"]],
        "reason": "站级复核原图中的编号一致。",
    } for row in pending.topology["cross_file_registrations"]]

    accepted = merge_station_snapshots(
        "job-1",
        "site",
        booklets,
        registrations=registrations,
        registration_evidence=[station_evidence],
    )

    assert not accepted.topology["station_entity_registry"]["unresolved_decisions"]
    assert all(row["status"] == "confirmed" for row in accepted.topology["station_entity_registry"]["decisions"])


def test_entity_candidate_graph_uses_string_hierarchy_for_unlabeled_modules():
    localized = []
    for name in ("dc", "access"):
        snapshot = _snapshot(name)
        topology = deepcopy(snapshot.topology)
        string_uid = f"string-{name}"
        module_uids = [f"module-{name}-1", f"module-{name}-2"]
        topology["strings"] = [{
            "uid": string_uid,
            "code": "S01",
            "original_code": "S01",
            "evidence_uids": [f"ev-{name}"],
        }]
        topology["modules"] = [{
            "uid": module_uid,
            "code": None,
            "original_code": None,
            "evidence_uids": [f"ev-{name}"],
        } for module_uid in module_uids]
        topology["relations"]["series"] = [{
            "uid": f"series-{name}",
            "string_uid": string_uid,
            "module_uids": module_uids,
            "ordered_module_uids": module_uids,
        }]
        localized.append((name, _namespace_snapshot(type(snapshot)(topology, snapshot.evidence, snapshot.issues, snapshot.report), "job-1", name)))

    graph = build_entity_candidate_graph("job-1", localized)

    module_uids = {row["object_uid"] for row in graph["nodes"] if row["entity_kind"] == "module"}
    module_candidates = [
        row for row in graph["candidates"]
        if {row["left"]["object_uid"], row["right"]["object_uid"]} <= module_uids
    ]
    assert len(module_candidates) == 2
    assert all(row["blocking_basis"] == ["hierarchy", "kind"] for row in module_candidates)
