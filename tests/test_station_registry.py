from __future__ import annotations

from copy import deepcopy

import pytest
pytest.importorskip("langchain_core")
pytest.importorskip("pydantic_settings")

from pv_topology.contracts import (
    build_cross_file_registration,
    build_entity_candidate_graph,
    build_station_entity_registry,
    collect_entity_nodes,
    merge_station_snapshots,
    validate_entity_candidate_graph,
    validate_station_entity_registry,
)
from pv_topology.contracts.drawing import assessment, uid
from pv_topology.contracts.integrity import validate_references
from pv_topology.contracts.station_merge import _namespace_snapshot
from pv_topology.contracts.snapshot import StationSnapshot


def _snapshot(name: str) -> StationSnapshot:
    frame = {
        "uid": f"frame-{name}", "type": "pdf_display", "unit": "pt", "origin": [0, 0],
        "x_direction": "right", "y_direction": "down", "bounds": [0, 0, 10, 10],
        "rotation_deg": 0, "registration_status": "independent",
    }
    source = {
        "uid": f"source-{name}", "role": "main", "filename": f"{name}.pdf",
        "sha256": "a" * 64, "size_bytes": 1, "media_type": "application/pdf",
    }
    unit = {
        "uid": f"unit-{name}", "source_uid": source["uid"], "kind": "pdf_page", "page": 1,
        "layout": None, "frame_uid": frame["uid"], "decision": "extract", "duplicate_of": None,
        "reason": "test",
    }
    evidence = {
        "uid": f"ev-{name}", "unit_uid": unit["uid"], "coordinate_frame_uid": frame["uid"],
        "bbox": [0, 0, 10, 10], "description": "test",
    }
    topology = {
        "station": {"uid": f"station-{name}", "code": None, "name": name, "evidence_uids": []},
        "coordinate_frames": [frame], "coordinate_transforms": [], "modules": [], "strings": [],
        "relations": {"series": [], "string_connections": [], "terminal_mppts": [], "mppt_inverters": []},
        "inverters": [], "mppts": [], "terminals": [],
    }
    report = {
        "status": "completed",
        "summary": {"module_count": 0, "assigned_module_count": 0, "string_count": 0, "series_edge_count": 0},
        "claims": [], "counts": {}, "unresolved_count": 0,
        "coverage": {"total_units": 1, "classified_units": 1, "extracted_units": 1,
                     "reference_units": 0, "ignored_units": 0},
        "validation": {"coverage_complete": True, "replay_consistent": True, "revisions_resolved": True},
    }
    return StationSnapshot(topology, {"sources": [source], "units": [unit], "evidence": [evidence]},
                           {"issues": []}, report)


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


def _reverse_snapshot(name: str, order=(1, 2)):
    snapshot = _snapshot(name)
    topology = deepcopy(snapshot.topology)
    evidence_uid = f"ev-{name}"
    modules = [{
        "uid": f"module-{name}-{index}",
        "code": f"S01-{index:02}",
        "original_code": None,
        "evidence_uids": [evidence_uid],
    } for index in range(1, len(order) + 1)]
    topology["modules"] = modules
    string_uid = f"string-{name}"
    topology["strings"] = [{
        "uid": string_uid,
        "code": "S01",
        "original_code": "S01",
        "evidence_uids": [evidence_uid],
    }]
    ordered = [modules[index - 1]["uid"] for index in order]
    series = {
        "uid": uid("series", string_uid),
        "string_uid": string_uid,
        "module_uids": sorted(row["uid"] for row in modules),
        "ordered_module_uids": ordered,
        "confirmed_segments": [],
        "membership": assessment(True, "原图组串走线", [evidence_uid]),
        "order": assessment(True, "原图组串走线", [evidence_uid]),
        "reverse_status": "supported",
        "membership_reverse_status": "supported",
        "label_binding_status": "supported",
        "edge_observations": [
            {"module_uids": list(pair), "evidence_uids": [evidence_uid]}
            for pair in zip(ordered, ordered[1:])
        ],
    }
    connection_uid = uid("connection", string_uid)
    connection = {"uid": connection_uid, "string_uid": string_uid}
    for field in ("inverter", "mppt", "terminal"):
        connection[field] = {
            **assessment(False, "设备关系待核查", [evidence_uid], "reasoned"),
            "target_uid": None,
            "observed_code": None,
            "candidates": [],
        }
    topology["relations"] = {
        "series": [series],
        "string_connections": [connection],
        "terminal_mppts": [],
        "mppt_inverters": [],
    }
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
    report.update(
        summary={
            "module_count": len(modules),
            "assigned_module_count": len(modules),
            "string_count": 1,
            "series_edge_count": max(len(modules) - 1, 0),
            "inverter_count": 0,
            "mppt_count": 0,
            "terminal_count": 0,
        },
        unresolved_count=len(issues),
    )
    report["reverse_check"] = {
        "strings": 1,
        "supported": 1,
        "conflict": 0,
        "insufficient": 0,
        "ambiguous": 0,
        "membership_supported": 1,
        "membership_insufficient": 0,
        "membership_ambiguous": 0,
        "label_bindings_supported": 1,
        "label_bindings_conflict": 0,
        "label_bindings_insufficient": 0,
        "checked_edges": max(len(modules) - 1, 0),
        "unsupported_edges": 0,
        "access_conflicts": 0,
        "labels_matched": 1,
    }
    return StationSnapshot(topology, deepcopy(snapshot.evidence), {"issues": issues}, report)


def _confirmed_registrations(snapshot):
    return [{
        **row,
        "judgment": "matched",
        "status": "confirmed",
        "evidence_class": "direct",
        "basis": {"title": [], "number": row["evidence_uids"], "geometry": []},
        "reason": "两册原图编号和几何位置一致。",
    } for row in snapshot.topology["cross_file_registrations"]]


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


def test_station_merge_recomputes_reverse_check_and_merges_matched_series():
    from pv_topology.contracts.bundle import build_bundle, read_bundle

    booklets = [
        ("dc", _reverse_snapshot("dc", (1, 2))),
        ("access", _reverse_snapshot("access", (2, 1))),
    ]
    booklets[0][1].report["reverse_check"].update(
        cross_page={
            "columns": 1,
            "matched": 1,
            "agreeing_views": [{"codes": 1}],
        },
        excluded_outlines={
            "count": 1,
            "by_kind": {"band": 1},
            "examples": [{"unit_id": "dc"}],
        },
    )
    booklets[1][1].report["reverse_check"].update(
        cross_page={
            "columns": 1,
            "matched": 0,
            "agreeing_views": [{"codes": 2}],
        },
        excluded_outlines={
            "count": 2,
            "by_kind": {"band": 2},
            "examples": [{"unit_id": "access"}],
        },
    )
    pending = merge_station_snapshots("job-1", "site", booklets)
    assert pending.report["reverse_check"]["strings"] == 2
    assert pending.report["reverse_check"]["supported"] == 2
    assert pending.report["reverse_check"]["checked_edges"] == 2

    accepted = merge_station_snapshots(
        "job-1", "site", booklets, registrations=_confirmed_registrations(pending),
    )

    assert accepted.report["summary"]["module_count"] == 2
    assert accepted.report["summary"]["assigned_module_count"] == 2
    assert accepted.report["summary"]["string_count"] == 1
    assert accepted.report["summary"]["series_edge_count"] == 1
    series, = accepted.topology["relations"]["series"]
    assert sorted(series["ordered_module_uids"]) == series["module_uids"]
    observation, = series["edge_observations"]
    assert len(observation["evidence_uids"]) == 2
    reverse = accepted.report["reverse_check"]
    assert reverse["strings"] == 1
    assert reverse["supported"] == 1
    assert reverse["checked_edges"] == 1
    assert reverse["unsupported_edges"] == 0
    assert reverse["cross_page"] == {
        "columns": 2,
        "matched": 1,
        "agreeing_views": [{"codes": 1}, {"codes": 2}],
    }
    assert reverse["excluded_outlines"] == {
        "count": 3,
        "by_kind": {"band": 3},
        "examples": [{"unit_id": "dc"}, {"unit_id": "access"}],
    }
    validate_references(accepted.bodies())
    read_bundle(build_bundle("job-1", accepted, "2026-12-20T00:00:00+00:00"))


def test_station_merge_marks_conflicting_matched_series_order_unresolved():
    from pv_topology.contracts.bundle import build_bundle, read_bundle

    booklets = [
        ("dc", _reverse_snapshot("dc", (1, 2, 3))),
        ("access", _reverse_snapshot("access", (1, 3, 2))),
    ]
    pending = merge_station_snapshots("job-1", "site", booklets)
    accepted = merge_station_snapshots(
        "job-1", "site", booklets, registrations=_confirmed_registrations(pending),
    )

    series, = accepted.topology["relations"]["series"]
    assert series["ordered_module_uids"] is None
    assert series["confirmed_segments"] == []
    assert series["edge_observations"] == []
    assert len(series["unresolved_edges"]) == 3
    assert series["reverse_status"] == "ambiguous"
    assert accepted.report["summary"]["series_edge_count"] == 0
    assert accepted.report["reverse_check"]["ambiguous"] == 1
    assert accepted.report["reverse_check"]["checked_edges"] == 3
    conflict, = [
        issue for issue in accepted.issues["issues"]
        if issue["type"] == "cross_file_relation_conflict"
    ]
    assert conflict["target_uid"] == series["uid"]
    assert conflict["field"] == "order"
    validate_references(accepted.bodies())
    read_bundle(build_bundle("job-1", accepted, "2026-12-20T00:00:00+00:00"))


def test_station_merge_keeps_partial_and_unresolved_matched_series_unresolved():
    from pv_topology.contracts.bundle import build_bundle, read_bundle

    access = _reverse_snapshot("access", (1, 2, 3))
    series = access.topology["relations"]["series"][0]
    evidence_uid = "ev-access"
    series.update(
        ordered_module_uids=None,
        confirmed_segments=[[row["uid"] for row in access.topology["modules"]]],
        membership=assessment(False, "原图成员未确认", [evidence_uid], "reasoned"),
        order=assessment(False, "原图顺序未确认", [evidence_uid], "reasoned"),
        membership_reverse_status="insufficient",
        reverse_status="insufficient",
    )
    for field, reason in (("membership", "原图成员未确认"), ("order", "原图顺序未确认")):
        access.issues["issues"].append({
            "uid": uid("issue", series["uid"], field),
            "type": f"series_{field}_unresolved",
            "status": "unresolved",
            "target_uid": series["uid"],
            "field": field,
            "reason": reason,
            "related_uids": [],
            "candidate_uids": [],
            "evidence_uids": [evidence_uid],
        })
    access.report["unresolved_count"] = len(access.issues["issues"])
    access.report["reverse_check"].update(
        supported=0,
        insufficient=1,
        membership_supported=0,
        membership_insufficient=1,
    )
    booklets = [
        ("dc", _reverse_snapshot("dc", (1, 2))),
        ("access", access),
    ]
    pending = merge_station_snapshots("job-1", "site", booklets)
    accepted = merge_station_snapshots(
        "job-1", "site", booklets, registrations=_confirmed_registrations(pending),
    )

    series, = accepted.topology["relations"]["series"]
    assert accepted.report["summary"]["module_count"] == 3
    assert accepted.report["summary"]["assigned_module_count"] == 3
    assert accepted.report["summary"]["string_count"] == 1
    assert accepted.report["summary"]["series_edge_count"] == 0
    assert series["ordered_module_uids"] is None
    assert series["confirmed_segments"] == []
    assert series["membership"]["status"] == "unresolved"
    assert series["membership_reverse_status"] == "insufficient"
    assert series["reverse_status"] == "ambiguous"
    assert len(series["unresolved_edges"]) == 2
    reverse = accepted.report["reverse_check"]
    assert reverse["membership_insufficient"] == 1
    assert reverse["ambiguous"] == 1
    assert reverse["checked_edges"] == 2
    validate_references(accepted.bodies())
    read_bundle(build_bundle("job-1", accepted, "2026-12-20T00:00:00+00:00"))


def test_station_merge_reports_unresolved_same_number_entities_once():
    from pv_topology.contracts.bundle import build_bundle, read_bundle

    booklets = [
        ("dc", _mergeable_snapshot("dc")),
        ("access", _mergeable_snapshot("access")),
    ]
    merged = merge_station_snapshots("job-1", "site", booklets)

    registry = merged.topology["station_entity_registry"]
    candidate_ids = {row["uid"] for row in registry["candidate_graph"]["candidates"]}
    assert len(candidate_ids) == 2
    assert {row["candidate_id"] for row in registry["unresolved_decisions"]} == candidate_ids
    match_issues = [
        issue for issue in merged.issues["issues"]
        if issue["type"] == "cross_file_entity_match_unresolved"
    ]
    assert {issue["target_uid"] for issue in match_issues} == candidate_ids
    assert not [
        issue for issue in merged.issues["issues"]
        if issue["type"] == "cross_file_registration_unresolved"
    ]
    assert len(merged.topology["strings"]) == 2
    assert len(merged.topology["modules"]) == 2
    assert merged.report["summary"]["string_count"] == 2
    assert merged.report["evidence_summary"]["unresolved"] == 2
    assert merged.report["unresolved_count"] == len(merged.issues["issues"])
    validate_references(merged.bodies())
    read_bundle(build_bundle("job-1", merged, "2026-12-20T00:00:00+00:00"))


def test_station_merge_does_not_accept_reverse_conflict():
    snapshot = _reverse_snapshot("dc", (1, 2))
    snapshot.topology["relations"]["series"][0]["reverse_status"] = "conflict"
    snapshot.report["reverse_check"]["supported"] = 0
    snapshot.report["reverse_check"]["conflict"] = 1

    with pytest.raises(ValueError, match="Reverse check"):
        merge_station_snapshots("job-1", "site", [("dc", snapshot)])


def test_entity_candidate_graph_indexes_booklet_evidence_once():
    class CountingEvidence(list):
        def __init__(self, values):
            super().__init__(values)
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    snapshot = _snapshot_with_entities("dc")
    evidence = deepcopy(snapshot.evidence)
    evidence["evidence"] = CountingEvidence(evidence["evidence"])
    snapshot = StationSnapshot(snapshot.topology, evidence, snapshot.issues, snapshot.report)

    nodes = collect_entity_nodes([("dc", snapshot)])

    assert len(nodes) == 2
    assert evidence["evidence"].iterations == 1


def test_entity_validation_normalizes_large_id_sets_once():
    class CountingIds:
        def __init__(self, values):
            self.values = set(values)
            self.iterations = 0

        def __iter__(self):
            self.iterations += 1
            return iter(self.values)

    localized = [
        ("dc", _namespace_snapshot(_snapshot_with_entities("dc"), "job-1", "dc")),
        ("access", _namespace_snapshot(_snapshot_with_entities("access"), "job-1", "access")),
    ]
    graph = build_entity_candidate_graph("job-1", localized)
    evidence_ids = {
        evidence for node in graph["nodes"] for evidence in node["evidence_uids"]
    }
    booklets = CountingIds({"dc", "access"})
    evidence = CountingIds(evidence_ids)
    validate_entity_candidate_graph(graph, booklet_ids=booklets, evidence_ids=evidence)
    assert booklets.iterations == 1
    assert evidence.iterations == 1

    registry = build_station_entity_registry("job-1", localized, candidate_graph=graph)
    booklets = CountingIds({"dc", "access"})
    evidence = CountingIds(evidence_ids)
    validate_station_entity_registry(registry, booklet_ids=booklets, evidence_ids=evidence)
    assert booklets.iterations == 1
    assert evidence.iterations == 1


@pytest.mark.parametrize("order", ["ABC", "CBA"])
@pytest.mark.parametrize("negative", ["all", "string"])
def test_negative_identity_blocks_transitive_merge_and_double_membership(order, negative):
    from pv_topology.contracts.bundle import build_bundle, read_bundle

    books = [(key, _mergeable_snapshot(key)) for key in order]
    pending = merge_station_snapshots("job-1", "site", books)
    registrations = _confirmed_registrations(pending)
    strings = {row["object_uid"] for row in pending.topology["entity_candidate_graph"]["nodes"]
               if row["entity_kind"] == "string"}
    for reg in registrations:
        if {reg[side]["booklet_id"] for side in ("left", "right")} == {"A", "C"}:
            if negative == "all" or reg["left"]["object_uid"] in strings:
                reg.update(judgment="not_matched", reason="原图明确为不同对象")
    merged = merge_station_snapshots("job-1", "site", books, registrations=registrations)
    checked = read_bundle(build_bundle("job-1", merged, "2026-12-22"))
    assert len(checked.topology["strings"]) == len(checked.topology["modules"]) == 3
    assert checked.report["validation"]["cross_file_registration_complete"] is False
    assert any(row["field"] == "identity_match" for row in checked.issues["issues"])
    assert all(row["judgment"] != "matched" for row in checked.topology["cross_file_registrations"])
    assert all(row["status"] == "confirmed" for row in registrations)
