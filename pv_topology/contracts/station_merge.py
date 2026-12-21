"""Merge independently accepted booklet snapshots into one station snapshot."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
from itertools import combinations

from .drawing import uid
from .integrity import validate_references
from .registration import (
    build_cross_file_registration,
    registration_metrics,
    validate_cross_file_registration,
)
from .snapshot import StationSnapshot
from .station_registry import (
    apply_station_entity_registry,
    build_entity_candidate_graph,
    build_station_entity_registry,
)


def _uid_map(value, station_id, booklet_id, result=None):
    result = result if result is not None else {}
    if isinstance(value, dict):
        identifier = value.get("uid")
        if isinstance(identifier, str) and identifier:
            result[identifier] = uid("station-object", station_id, booklet_id, identifier)
        for item in value.values():
            _uid_map(item, station_id, booklet_id, result)
    elif isinstance(value, list):
        for item in value:
            _uid_map(item, station_id, booklet_id, result)
    return result


def _rewrite_uids(value, mapping):
    if isinstance(value, dict):
        return {key: _rewrite_uids(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite_uids(item, mapping) for item in value]
    return mapping.get(value, value) if isinstance(value, str) else value


def _namespace_snapshot(snapshot, station_id, booklet_id):
    bodies = snapshot.bodies()
    mapping = _uid_map(bodies, station_id, booklet_id)
    return StationSnapshot(*(_rewrite_uids(bodies[name], mapping) for name in ("topology", "evidence", "issues", "report")))


def _rewrite_station_reference(value, old_uid, new_uid):
    return new_uid if value == old_uid else value


def _copy_issue(issue, snapshot, station_uid, station_id, booklet_id):
    old_station_uid = snapshot.topology["station"]["uid"]
    result = deepcopy(issue)
    result["uid"] = uid("issue", station_id, booklet_id, issue["uid"])
    result["target_uid"] = _rewrite_station_reference(result["target_uid"], old_station_uid, station_uid)
    result["related_uids"] = [
        _rewrite_station_reference(item, old_station_uid, station_uid)
        for item in result["related_uids"]
    ]
    result["candidate_uids"] = [
        _rewrite_station_reference(item, old_station_uid, station_uid)
        for item in result["candidate_uids"]
    ]
    return result


def _copy_claim(claim, snapshot, station_uid):
    result = deepcopy(claim)
    result["target_uid"] = _rewrite_station_reference(
        result["target_uid"], snapshot.topology["station"]["uid"], station_uid
    )
    return result


def _rewrite_compiled_reference(value, source_to_station_uid, relation_uid_mapping):
    localized = source_to_station_uid.get(value, value)
    return relation_uid_mapping.get(localized, localized)


def _anchor_evidence(station_id, booklet_id, snapshot):
    units = snapshot.evidence.get("units") or []
    frames = {row["uid"]: row for row in snapshot.topology.get("coordinate_frames", [])}
    if not units:
        raise ValueError(f"Booklet {booklet_id} has no page evidence for cross-file review")
    unit = units[0]
    frame = frames[unit["frame_uid"]]
    evidence_uid = uid("ev", station_id, "cross-file-anchor", booklet_id, unit["uid"])
    return {
        "uid": evidence_uid,
        "unit_uid": unit["uid"],
        "coordinate_frame_uid": unit["frame_uid"],
        "bbox": list(frame["bounds"]),
        "description": "跨册匹配待确认的原图页面范围",
    }


def merge_station_snapshots(
    station_id,
    project,
    booklets,
    registrations=(),
    *,
    expected=None,
    registration_evidence=(),
    station_confirmation=None,
):
    if not isinstance(booklets, list) or not booklets:
        raise ValueError("station merge requires at least one booklet snapshot")
    seen_booklets = set()
    for booklet_id, snapshot in booklets:
        if not isinstance(booklet_id, str) or not booklet_id or booklet_id in seen_booklets:
            raise ValueError("station merge has duplicate or invalid booklet ids")
        if not isinstance(snapshot, StationSnapshot):
            raise TypeError("station merge expects StationSnapshot values")
        seen_booklets.add(booklet_id)

    station_uid = uid("station", station_id)
    topology = {
        "station": {"uid": station_uid, "code": None, "name": project, "evidence_uids": []},
        "booklets": [],
        "coordinate_frames": [],
        "coordinate_transforms": [],
        "modules": [],
        "strings": [],
        "relations": {},
        "inverters": [],
        "mppts": [],
        "terminals": [],
        "cross_file_registrations": [],
    }
    evidence = {"sources": [], "units": [], "evidence": []}
    issues = []
    claims = []
    reports = []
    confirmation_records = []
    localized_booklets = []
    for booklet_id, source_snapshot in booklets:
        snapshot = _namespace_snapshot(source_snapshot, station_id, booklet_id)
        localized_booklets.append((booklet_id, snapshot))
        booklet_sources = snapshot.evidence.get("sources") or []
        source_uids = [source["uid"] for source in booklet_sources]
        topology["booklets"].append({
            "uid": uid("booklet", station_id, booklet_id),
            "booklet_id": booklet_id,
            "source_uids": source_uids,
            "status": snapshot.report["status"],
        })
        evidence["sources"].extend({**deepcopy(row), "booklet_id": booklet_id} for row in booklet_sources)
        evidence["units"].extend({**deepcopy(row), "booklet_id": booklet_id} for row in snapshot.evidence.get("units", []))
        evidence["evidence"].extend(deepcopy(snapshot.evidence.get("evidence", [])))
        for key in ("coordinate_frames", "coordinate_transforms", "modules", "strings", "inverters", "mppts", "terminals"):
            topology[key].extend(deepcopy(snapshot.topology.get(key, [])))
        for name, rows in snapshot.topology.get("relations", {}).items():
            topology["relations"].setdefault(name, []).extend(deepcopy(rows))
        issues.extend(
            _copy_issue(issue, snapshot, station_uid, station_id, booklet_id)
            for issue in snapshot.issues.get("issues", [])
        )
        claims.extend(_copy_claim(claim, snapshot, station_uid) for claim in snapshot.report.get("claims", []))
        reports.append(snapshot.report)
        record = snapshot.evidence.get("model_confirmation")
        if isinstance(record, dict):
            confirmation_records.append({"booklet_id": booklet_id, **deepcopy(record)})

    if confirmation_records:
        evidence["model_confirmation"] = {"booklets": confirmation_records}

    evidence["evidence"].extend(deepcopy(row) for row in registration_evidence)
    if isinstance(station_confirmation, dict):
        evidence["station_confirmation"] = deepcopy(station_confirmation)

    known_evidence = {row["uid"] for row in evidence["evidence"]}
    explicit = [validate_cross_file_registration(row, booklet_ids=seen_booklets, evidence_ids=known_evidence)
                for row in registrations]
    candidate_graph = build_entity_candidate_graph(station_id, localized_booklets)
    candidate_registrations = []
    for candidate in candidate_graph["candidates"]:
        candidate_registrations.append(build_cross_file_registration(
            station_id,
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
            judgment="uncertain",
            status="unresolved",
            evidence_uids=candidate["evidence_uids"],
            reason="候选实体尚未完成站级原图确认。",
        ))
    registration_by_id = {row["uid"]: row for row in [*candidate_registrations, *explicit]}
    all_registrations = list(registration_by_id.values())
    explicit_pairs = {
        frozenset((row["left"]["booklet_id"], row["right"]["booklet_id"])) for row in all_registrations
    }
    topology["cross_file_registrations"].extend(all_registrations)
    booklet_uids = {row["booklet_id"]: row["uid"] for row in topology["booklets"]}
    for registration in all_registrations:
        if registration["status"] != "unresolved":
            continue
        issues.append({
            "uid": uid("issue", registration["uid"], "match"),
            "type": "cross_file_registration_unresolved",
            "status": "unresolved",
            "target_uid": registration["uid"],
            "field": "match",
            "reason": registration["reason"],
            "related_uids": [
                booklet_uids[registration["left"]["booklet_id"]],
                booklet_uids[registration["right"]["booklet_id"]],
            ],
            "candidate_uids": [],
            "evidence_uids": registration["evidence_uids"],
        })
    if len(booklets) > 1:
        anchors = {
            booklet_id: _anchor_evidence(station_id, booklet_id, snapshot)
            for booklet_id, snapshot in localized_booklets
        }
        evidence["evidence"].extend(anchors.values())
        for left, right in combinations((booklet_id for booklet_id, _ in localized_booklets), 2):
            if frozenset((left, right)) in explicit_pairs:
                continue
            registration = build_cross_file_registration(
                station_id,
                {"booklet_id": left, "unit_uid": anchors[left]["unit_uid"], "region_id": None, "object_uid": None},
                {"booklet_id": right, "unit_uid": anchors[right]["unit_uid"], "region_id": None, "object_uid": None},
                judgment="uncertain",
                status="unresolved",
                evidence_uids=[anchors[left]["uid"], anchors[right]["uid"]],
                reason="尚未完成两册图纸之间的对象匹配，关系保留为未决。",
            )
            topology["cross_file_registrations"].append(registration)
            issues.append({
                "uid": uid("issue", registration["uid"], "match"),
                "type": "cross_file_registration_unresolved",
                "status": "unresolved",
                "target_uid": registration["uid"],
                "field": "match",
                "reason": registration["reason"],
                "related_uids": [booklet_uids[left], booklet_uids[right]],
                "candidate_uids": [],
                "evidence_uids": registration["evidence_uids"],
            })

    registry = build_station_entity_registry(
        station_id,
        localized_booklets,
        all_registrations,
        additional_evidence_ids=known_evidence,
    )
    topology["entity_candidate_graph"] = deepcopy(registry["candidate_graph"])
    topology["station_entity_registry"] = deepcopy(registry)
    topology, source_to_station_uid, registry_conflicts, relation_uid_mapping = apply_station_entity_registry(
        topology, registry,
    )
    for issue in issues:
        issue["target_uid"] = _rewrite_compiled_reference(
            issue["target_uid"], source_to_station_uid, relation_uid_mapping,
        )
        issue["related_uids"] = [_rewrite_compiled_reference(
            item, source_to_station_uid, relation_uid_mapping,
        ) for item in issue["related_uids"]]
        issue["candidate_uids"] = [_rewrite_compiled_reference(
            item, source_to_station_uid, relation_uid_mapping,
        ) for item in issue["candidate_uids"]]
    for claim in claims:
        claim["target_uid"] = _rewrite_compiled_reference(
            claim["target_uid"], source_to_station_uid, relation_uid_mapping,
        )
    existing_issue_keys = {(item["target_uid"], item["field"]) for item in issues}
    candidate_by_id = {row["uid"]: row for row in registry["candidate_graph"]["candidates"]}
    for decision in registry["unresolved_decisions"]:
        candidate = candidate_by_id[decision["candidate_id"]]
        issue_key = (decision["candidate_id"], "identity_match")
        if issue_key in existing_issue_keys:
            continue
        issues.append({
            "uid": uid("issue", decision["candidate_id"], "identity_match"),
            "type": "cross_file_entity_match_unresolved",
            "status": "unresolved",
            "target_uid": decision["candidate_id"],
            "field": "identity_match",
            "reason": decision["reason"],
            "related_uids": [candidate["left"]["object_uid"], candidate["right"]["object_uid"]],
            "candidate_uids": [],
            "evidence_uids": decision["evidence_uids"],
        })
    for conflict in registry_conflicts:
        relation_uid = conflict["relation_uid"]
        issue_key = (relation_uid, conflict["field"])
        if issue_key in existing_issue_keys:
            continue
        issues.append({
            "uid": uid("issue", relation_uid, conflict["field"]),
            "type": "cross_file_relation_conflict",
            "status": "unresolved",
            "target_uid": relation_uid,
            "field": conflict["field"],
            "reason": "跨册来源对同一拓扑关系给出了不同目标。",
            "related_uids": [],
            "candidate_uids": conflict["candidate_uids"],
            "evidence_uids": conflict["evidence_uids"],
        })

    report_summary = Counter()
    coverage = Counter()
    for report in reports:
        report_summary.update({key: value for key, value in report.get("summary", {}).items() if isinstance(value, int)})
        coverage.update({key: value for key, value in report.get("coverage", {}).items() if isinstance(value, int)})
    if expected is not None and report_summary.get("string_count", 0) != expected:
        evidence_uids = [row["uid"] for row in evidence["evidence"][:1]]
        if not evidence_uids:
            raise ValueError("Station count mismatch has no original drawing evidence")
        actual = report_summary.get("string_count", 0)
        issues.append({
            "uid": uid("issue", station_id, "station-string-count"),
            "type": "station_string_count_mismatch",
            "status": "unresolved",
            "target_uid": station_uid,
            "field": "string_count",
            "reason": f"站级期望组串数为 {expected}，册级合计提取 {actual}，差异尚未根据原图确认。",
            "related_uids": [],
            "candidate_uids": [],
            "evidence_uids": evidence_uids,
        })
    registration_counts = registration_metrics(topology["cross_file_registrations"])
    booklet_confirmation_counts = Counter()
    for record in confirmation_records:
        booklet_confirmation_counts.update((record.get("summary") or {}).get("evidence_class_counts") or {})
    station_confirmation_summary = (evidence.get("station_confirmation") or {}).get("summary") or {}
    registration_summary = (
        station_confirmation_summary.get("evidence_class_counts")
        if station_confirmation_summary
        else registration_counts
    )
    evidence_summary = {
        key: booklet_confirmation_counts.get(key, 0) + registration_summary.get(key, 0)
        for key in ("direct", "inferred", "unresolved")
    }
    report = {
        "status": "completed_with_unresolved" if issues else "completed",
        "summary": {**dict(report_summary), "booklet_count": len(booklets),
                    "cross_file_registration_count": len(topology["cross_file_registrations"])},
        "claims": claims,
        "counts": {"booklets": len(booklets)},
        "unresolved_count": len(issues),
        "coverage": dict(coverage),
        "booklet_count": len(booklets),
        "page_coverage": dict(coverage),
        "direct_evidence_count": evidence_summary["direct"],
        "inferred_evidence_count": evidence_summary["inferred"],
        "unresolved_relation_count": evidence_summary["unresolved"],
        "cross_file_registration_coverage": {
            **registration_counts,
            "total": len(topology["cross_file_registrations"]),
        },
        "validation": {
            "coverage_complete": all(report.get("validation", {}).get("coverage_complete", False) for report in reports),
            "references_valid": True,
            "replay_consistent": all(report.get("validation", {}).get("replay_consistent", False) for report in reports),
            "revisions_resolved": all(report.get("validation", {}).get("revisions_resolved", False) for report in reports),
            "cross_file_registration_complete": registration_counts["unresolved"] == 0,
        },
        "evidence_summary": evidence_summary,
    }
    snapshot = StationSnapshot(topology, evidence, {"issues": issues}, report)
    validate_references(snapshot.bodies())
    return snapshot
