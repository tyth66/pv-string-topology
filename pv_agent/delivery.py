"""Reproduce the working station and freeze exactly the evidence accepted for release."""

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel

from pv_topology import tools
from pv_topology.contracts import issue_can_defer
from pv_topology.extract.region_extraction import fingerprint
from pv_topology.tools.evidence import _validate_evidence
from pv_topology.tools.regions import source_errors


class Delivery(BaseModel):
    version: str
    status: Literal["completed", "completed_with_unresolved"]
    input_hashes: dict[str, str]
    scope: dict
    settings: dict
    corrections: dict
    result: dict
    topology: dict
    manifest: dict
    issues: dict
    decision: str
    provenance: dict


@dataclass(frozen=True)
class Review:
    problems: list[dict]
    delivery: Delivery | None = None


_RELATIONS = (("inverter", "inverter_id"), ("mppt", "mppt"), ("terminal", "terminal"))
_CANDIDATE_FIELDS = ("candidate_mppts", "candidate_terminals", "candidate_inverter_ids", "candidate_counts")


def _issue_problem(issue, detail):
    return {
        **{key: issue.get(key) for key in ("type", "issue_id", "string_id", "source_ref", "status")},
        "detail": detail,
    }


def _check_candidates(issue, problems):
    kind = issue.get("type")
    present = [field for field in _CANDIDATE_FIELDS if field in issue]
    for field in present:
        value = issue.get(field)
        if not isinstance(value, list) or not value or any(item in (None, "") for item in value):
            problems.append(_issue_problem(issue, f"{field} must keep supported candidate values"))
    if kind == "access_table_conflict":
        if not present or not any(isinstance(issue.get(field), list) and issue[field] for field in present):
            problems.append(_issue_problem(issue, "access_table_conflict must preserve candidate values"))
        if not issue.get("source_ref") and not issue.get("source_refs"):
            problems.append(_issue_problem(issue, "access_table_conflict must preserve source locations"))
    elif kind == "shared_access_row":
        candidates = issue.get("candidate_string_ids")
        if not isinstance(candidates, list) or not candidates:
            problems.append(_issue_problem(issue, "shared_access_row must preserve candidate string ids"))
        if not issue.get("source_ref") and not issue.get("source_refs"):
            problems.append(_issue_problem(issue, "shared_access_row must preserve source locations"))
    elif kind == "access_table_count_conflict":
        if not issue.get("candidate_counts") or (not issue.get("source_ref") and not issue.get("source_refs")):
            problems.append(_issue_problem(issue, "access_table_count_conflict must preserve counts and sources"))
    elif kind == "duplicate_view_conflict":
        if not issue.get("candidates") or not issue.get("source_refs"):
            problems.append(_issue_problem(issue, "duplicate_view_conflict must preserve candidates and sources"))


def _check_corrections(plan, issues_doc, problems):
    issue_by_id = {item.get("issue_id"): item for item in
                   (issues_doc.get("issues") if isinstance(issues_doc, dict) else []) or []
                   if isinstance(item, dict)}
    for index, change in enumerate(plan.changes):
        if not isinstance(change, dict):
            problems.append({"type": "invalid_correction", "index": index})
            continue
        kind = change.get("type")
        target = {"type": "invalid_correction", "index": index, "correction_type": kind,
                  "issue_id": change.get("issue_id"), "route_id": change.get("route_id")}
        if kind == "unresolved":
            issue = issue_by_id.get(change.get("issue_id"))
            if issue is None:
                try:
                    _validate_evidence(plan.ledger, change, {})
                except (TypeError, KeyError, ValueError) as error:
                    problems.append({**target, "detail": f"invalid checked_refs: {error}"})
            continue
        try:
            _validate_evidence(plan.ledger, change, None)
        except (TypeError, KeyError, ValueError) as error:
            problems.append({**target, "detail": f"invalid source_ref: {error}"})
            continue
        basis = change.get("basis")
        if kind == "electrical":
            fields = [name for name in ("inverter_id", "mppt", "terminal") if name in change]
            status = change.get("status", "confirmed")
            if (not fields or "inverter" in change or not isinstance(basis, str) or not basis.strip()
                    or status not in {"confirmed", "inferred", "unresolved"}
                    or (status == "confirmed" and not change.get("source_ref"))):
                problems.append({**target, "detail": "invalid graded electrical correction"})
        elif kind == "route":
            members = bool(change.get("ordered_module_ids")) != bool(change.get("member_ids"))
            direction = change.get("direction_basis")
            if (not members or not isinstance(basis, str) or not basis.strip()
                    or (direction is not None and direction not in {"canonical", "inferred_polarity", "verified_polarity"})
                    or (direction == "verified_polarity" and not change.get("source_ref"))):
                problems.append({**target, "detail": "invalid route correction"})
        elif kind == "access_row":
            if (not isinstance(basis, str) or not basis.strip()
                    or not set(("string_id", "count", "inverter_id", "mppt", "terminal")) & set(change)
                    or change.get("status") not in (None, "confirmed", "inferred")):
                problems.append({**target, "detail": "invalid access_row correction"})
        elif kind == "label":
            bbox = change.get("bbox")
            if (not change.get("string_id") or not isinstance(bbox, list) or len(bbox) != 4
                    or bbox[0] >= bbox[2] or bbox[1] >= bbox[3] or change.get("status") not in (None, "inferred")
                    or (change.get("status") == "inferred" and not str(change.get("basis") or "").strip())):
                problems.append({**target, "detail": "invalid label correction"})


def _check_issues(plan, issues_doc, result, topology, problems):
    if not isinstance(issues_doc, dict) or not isinstance(issues_doc.get("issues"), list):
        problems.append({"type": "invalid_issues", "detail": "issues artifact must contain an issues list"})
        return {}
    rows = issues_doc["issues"]
    if any(not isinstance(item, dict) for item in rows):
        problems.append({"type": "invalid_issues", "detail": "every issue must be an object"})
        return {}
    open_count = sum(1 for item in rows if item.get("status") == "open")
    unresolved_count = sum(1 for item in rows if item.get("status") == "unresolved")
    if any(item.get("status") not in {"open", "unresolved"} for item in rows):
        problems.append({"type": "issue_status", "detail": "issues must be open or unresolved"})
    if issues_doc.get("open") != open_count or issues_doc.get("unresolved") != unresolved_count:
        problems.append({"type": "issue_counts", "open": issues_doc.get("open"), "actual_open": open_count,
                         "unresolved": issues_doc.get("unresolved"), "actual_unresolved": unresolved_count})
    if result.get("open_issues") != open_count or result.get("unresolved_issues") != unresolved_count:
        problems.append({"type": "issue_counts", "result_open": result.get("open_issues"),
                         "result_unresolved": result.get("unresolved_issues"),
                         "actual_open": open_count, "actual_unresolved": unresolved_count})
    if topology.get("unresolved") != rows:
        problems.append({"type": "issue_inconsistency", "detail": "topology.unresolved differs from issues.json"})

    decisions = {item.get("issue_id"): item for item in plan.changes
                 if isinstance(item, dict) and item.get("type") == "unresolved"}
    resolved = {}
    for issue in rows:
        kind = issue.get("type")
        issue_id = issue.get("issue_id")
        if issue.get("status") == "open":
            problems.append(_issue_problem(issue, "open issue blocks delivery"))
            continue
        if issue.get("status") != "unresolved":
            continue
        if not isinstance(kind, str) or not issue_can_defer(kind):
            problems.append(_issue_problem(issue, "non-deferrable issue cannot be closed as unresolved"))
            continue
        decision = decisions.get(issue_id)
        if not decision:
            problems.append(_issue_problem(issue, "unresolved issue has no submitted decision"))
            continue
        reason = decision.get("reason")
        refs = decision.get("checked_refs")
        if (not isinstance(reason, str) or not reason.strip()
                or not isinstance(refs, list) or not refs or not issue.get("source_ref")):
            problems.append(_issue_problem(issue, "unresolved decision needs reason and checked_refs"))
            continue
        resolution_matches = issue.get("resolution") == reason and issue.get("checked_refs") == refs
        if not resolution_matches:
            problems.append(_issue_problem(issue, "saved resolution does not match the submitted decision"))
        try:
            _validate_evidence(plan.ledger, decision, issue)
        except (TypeError, KeyError, ValueError) as error:
            problems.append(_issue_problem(issue, f"invalid checked_refs: {error}"))
            continue
        before = len(problems)
        _check_candidates(issue, problems)
        if resolution_matches and len(problems) == before:
            resolved[issue_id] = issue
    return resolved


def _check_strings(topology, expected, result, problems):
    if not isinstance(topology, dict):
        problems.append({"type": "invalid_topology", "detail": "topology must be an object"})
        return
    strings = topology.get("strings")
    modules = topology.get("modules")
    electrical = topology.get("electrical_topology")
    summary = topology.get("summary")
    if (not isinstance(strings, list) or any(not isinstance(item, dict) for item in strings)
            or not isinstance(modules, dict) or not isinstance(electrical, dict)
            or not isinstance(summary, dict)):
        problems.append({"type": "invalid_topology", "detail": "invalid topology containers"})
        return
    if (not isinstance(expected, (int, type(None))) or isinstance(expected, bool)
            or (expected is not None and expected < 0)):
        problems.append({"type": "string_coverage", "detail": "expected must be a nonnegative integer"})
        return

    string_ids = [item.get("string_id") for item in strings]
    unique_ids = {sid for sid in string_ids if isinstance(sid, str) and sid}
    if (not strings or len(unique_ids) != len(strings) or len(string_ids) != len(strings)
            or (expected is not None and len(unique_ids) != expected)):
        problems.append({"type": "string_coverage", "expected": expected, "unique": len(unique_ids),
                         "rows": len(strings)})

    assigned, route_ids, paths = set(), {}, {}
    for string in strings:
        sid = string.get("string_id")
        members = string.get("member_ids")
        ordered = string.get("ordered_module_ids")
        edges = string.get("edges")
        source_refs = string.get("source_refs")
        status = string.get("status")
        reason = None
        if not isinstance(sid, str) or not sid:
            reason = "missing_string_id"
        elif not isinstance(members, list) or not members or not isinstance(source_refs, list) or not source_refs:
            reason = "missing_route_evidence"
        elif not isinstance(edges, list) or any(not isinstance(edge, list) or len(edge) != 2 for edge in edges):
            reason = "edge_inconsistency"
        elif status not in {"traced", "inferred", "membership_only"}:
            reason = "invalid_status"
        elif string.get("missing_module_ids") or string.get("conflict_module_ids"):
            reason = "missing_route_evidence"
        elif len(set(members)) != len(members) or any(mid not in modules for mid in members):
            reason = "duplicate_membership"
        elif assigned.intersection(members):
            reason = "duplicate_membership"
        elif string.get("module_count") != len(members):
            reason = "membership_inconsistency"
        elif status == "membership_only":
            if ordered not in (None, []) or edges:
                reason = "order_inconsistency"
        else:
            ordered = ordered if isinstance(ordered, list) else []
            if (not ordered or len(ordered) != len(members) or len(set(ordered)) != len(ordered)
                    or set(ordered) != set(members)):
                reason = "order_inconsistency"
            elif (len(edges) != len(ordered) - 1
                  or {frozenset(edge) for edge in edges}
                  != {frozenset(pair) for pair in zip(ordered, ordered[1:])}):
                reason = "edge_inconsistency"
        if reason:
            problems.append({"type": reason, "string_id": sid, "source_ref": string.get("source_ref")})
        if not isinstance(sid, str) or not sid:
            continue
        route_id = string.get("route_id")
        if not isinstance(route_id, str) or not route_id:
            problems.append({"type": "missing_route_evidence", "string_id": sid})
        elif route_id in route_ids:
            problems.append({"type": "duplicate_route", "string_id": sid, "other": route_ids[route_id],
                             "route_id": route_id})
        else:
            route_ids[route_id] = sid
        if isinstance(members, list) and members:
            signature = tuple(sorted(str(mid) for mid in members))
            if signature in paths:
                problems.append({"type": "duplicate_route", "string_id": sid, "other": paths[signature]})
            else:
                paths[signature] = sid
        if isinstance(members, list):
            assigned.update(mid for mid in members if isinstance(mid, str))
        label_status = string.get("label_status")
        label_text = string.get("label_text")
        if label_status not in (None, "inferred"):
            problems.append({"type": "invalid_label_evidence", "string_id": sid, "label_status": label_status})
        elif label_status == "inferred" and (not label_text or not str(string.get("label_evidence") or "").strip()
                                               or not isinstance(string.get("source_ref"), dict)):
            problems.append({"type": "invalid_label_evidence", "string_id": sid})
        if label_text and not str(string.get("label_evidence") or "").strip():
            problems.append({"type": "invalid_label_evidence", "string_id": sid})

    missing_modules = set(modules) - assigned
    if missing_modules:
        problems.append({"type": "unassigned_modules", "count": len(missing_modules),
                         "examples": sorted(missing_modules)[:10]})
    for mid, module in modules.items():
        if not isinstance(module, dict):
            problems.append({"type": "invalid_module", "module_id": mid})
            continue
        owner = module.get("string_id")
        if owner is not None:
            owner_row = next((row for row in strings if row.get("string_id") == owner), None)
            if owner_row is None or mid not in (owner_row.get("member_ids") or []):
                problems.append({"type": "module_string_mismatch", "module_id": mid, "string_id": owner})
            elif owner_row.get("ordered_module_ids"):
                order = owner_row["ordered_module_ids"]
                expected_index = order.index(mid) + 1 if mid in order else None
                if module.get("series_index") != expected_index:
                    problems.append({"type": "series_index_mismatch", "module_id": mid,
                                     "string_id": owner, "series_index": module.get("series_index")})
            elif module.get("series_index") is not None:
                problems.append({"type": "series_index_mismatch", "module_id": mid,
                                 "string_id": owner, "series_index": module.get("series_index")})

    connections = electrical.get("string_connections")
    if not isinstance(connections, list) or any(not isinstance(row, dict) for row in connections):
        problems.append({"type": "connection_coverage"})
        connections = []
    else:
        conn_ids = [row.get("string_id") for row in connections]
        if (len(conn_ids) != len(unique_ids) or len(set(conn_ids)) != len(conn_ids)
                or set(conn_ids) != unique_ids):
            problems.append({"type": "connection_coverage"})

    counts = {state: 0 for state in ("confirmed", "inferred", "unresolved")}
    relation_counts = {name: {state: 0 for state in counts} for name, _ in _RELATIONS}
    for row in connections:
        sid = row.get("string_id")
        refs = row.get("source_refs")
        for name, key in _RELATIONS:
            state = row.get(name + "_status")
            value = row.get(key)
            basis = row.get(name + "_basis")
            valid = state in counts and isinstance(basis, str) and bool(basis.strip())
            if state == "confirmed":
                valid = valid and value not in (None, "") and isinstance(refs, list) and bool(refs) and all(
                    isinstance(ref, dict) and ref for ref in refs)
            elif state == "inferred":
                valid = valid and value not in (None, "")
            elif state == "unresolved":
                valid = valid and value is None
            if not valid:
                problems.append({"type": "invalid_relation", "field": name, "string_id": sid,
                                 "status": state, "value": value, "basis": basis})
            if state in counts:
                counts[state] += 1
                relation_counts[name][state] += 1
        if row.get("terminal_status") == "unresolved" and row.get("terminal_basis") == "terminal_conflict":
            if row.get("terminal_candidate") in (None, ""):
                problems.append({"type": "candidate_missing", "field": "terminal", "string_id": sid})

    actual_summary = {
        "module_count": len(modules),
        "assigned_module_count": sum(1 for module in modules.values()
                                     if isinstance(module, dict) and module.get("string_id") is not None),
        "string_count": len(strings),
        "series_edge_count": sum(len(row.get("edges") or []) for row in strings),
        "strings_with_inverter": sum(1 for row in connections if row.get("inverter_id") is not None),
        "strings_with_mppt": sum(1 for row in connections if row.get("mppt") is not None),
    }
    for field, value in actual_summary.items():
        if summary.get(field) != value:
            problems.append({"type": "summary_inconsistency", "field": field,
                             "recorded": summary.get(field), "actual": value})
    if result.get("topology_summary") != summary:
        problems.append({"type": "summary_inconsistency", "field": "result.topology_summary"})
    recorded = result.get("relations") if isinstance(result.get("relations"), dict) else {}
    for name, values in relation_counts.items():
        if recorded.get(name) != {key: count for key, count in values.items() if count}:
            problems.append({"type": "summary_inconsistency", "field": f"relations.{name}"})


def _check_relation_issues(topology, issues_doc, problems):
    if not isinstance(topology, dict) or not isinstance(issues_doc, dict):
        return
    connections = (topology.get("electrical_topology") or {}).get("string_connections") or []
    by_string = {row.get("string_id"): row for row in connections if isinstance(row, dict)}
    rows = issues_doc.get("issues") or []
    unresolved_types = {"missing_inverter", "missing_mppt", "missing_terminal",
                        "inferred_inverter", "inferred_mppt", "inferred_terminal", "terminal_conflict"}
    for issue in rows:
        kind = issue.get("type")
        if issue.get("status") != "unresolved" or kind not in unresolved_types:
            continue
        if kind == "terminal_conflict":
            for sid in issue.get("string_ids") or []:
                row = by_string.get(sid)
                if not row or row.get("terminal_status") != "unresolved" or row.get("terminal") is not None:
                    problems.append({"type": "invalid_relation", "field": "terminal", "string_id": sid,
                                     "issue_id": issue.get("issue_id")})
            continue
        prefix, field = kind.split("_", 1)
        sid = issue.get("string_id")
        row = by_string.get(sid)
        expected_status, expected_value = (("unresolved", None) if prefix == "missing"
                                           else ("inferred", "present"))
        if not row or row.get(field + "_status") != expected_status:
            problems.append({"type": "invalid_relation", "field": field, "string_id": sid,
                             "issue_id": issue.get("issue_id")})
            continue
        value = row.get(field if field != "inverter" else "inverter_id")
        if (expected_value is None and value is not None) or (expected_value == "present" and value in (None, "")):
            problems.append({"type": "invalid_relation", "field": field, "string_id": sid,
                             "issue_id": issue.get("issue_id")})

    for row in connections:
        if not isinstance(row, dict):
            continue
        sid = row.get("string_id")
        owned = [issue for issue in rows if issue.get("status") == "unresolved"
                 and (issue.get("string_id") == sid or sid in (issue.get("string_ids") or []))]
        for name, _ in _RELATIONS:
            if row.get(name + "_status") != "unresolved":
                continue
            if name == "terminal" and row.get("terminal_basis") == "terminal_conflict":
                matched = any(issue.get("type") == "terminal_conflict" and sid in (issue.get("string_ids") or [])
                              for issue in owned)
            else:
                matched = any(issue.get("type") == f"missing_{name}" and issue.get("string_id") == sid
                              for issue in owned)
                if not matched:
                    candidate = {"mppt": "candidate_mppts", "terminal": "candidate_terminals",
                                 "inverter": "candidate_inverter_ids"}[name]
                    matched = any(issue.get(candidate) for issue in owned)
            if not matched:
                problems.append({"type": "invalid_relation", "field": name, "string_id": sid,
                                 "detail": "unresolved field has no reviewed issue"})


def _normalized(role, document):
    value = dict(document)
    value.pop("schema_version", None)
    if role == "result" and isinstance(value.get("region_results"), dict):
        value["region_results"] = {key: {**item, "reused": False} if isinstance(item, dict) else item
                                   for key, item in value["region_results"].items()}
    return value


def _inside_workspace(store, value):
    if not isinstance(value, str) or not value:
        return False
    try:
        Path(value).resolve().relative_to(store.root.resolve())
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def inspect_delivery(store: tools.TaskStore, task_id: str, expected: int | None, decision: str,
                     provenance: dict) -> Review:
    """Check both extract and commit_candidate without changing their working artifacts."""
    with store.lock(task_id):
        try:
            task = store.read_task(task_id)
        except Exception as error:
            return Review([{"type": "missing_task", "detail": str(error)[:500]}])
        problems = []
        if not isinstance(decision, str) or not decision.strip():
            problems.append({"type": "decision", "detail": "A non-empty selection decision is required."})
        if not isinstance(provenance, dict):
            problems.append({"type": "provenance", "detail": "Provenance must be an object."})

        sources = task.get("sources")
        if not isinstance(sources, dict) or "main" not in sources:
            problems.append({"type": "source_changed", "source_id": "main", "detail": "main source is missing"})
            return Review(problems)
        for name, info in sources.items():
            if not isinstance(info, dict):
                problems.append({"type": "source_changed", "source_id": name, "detail": "invalid source record"})
                continue
            for field in ("source", "drawing"):
                if not _inside_workspace(store, info.get(field)):
                    problems.append({"type": "source_outside_workspace", "source_id": name, "field": field})
        try:
            for name, message in source_errors(task).items():
                problems.append({"type": "source_changed", "source_id": name, "detail": message})
        except Exception as error:
            problems.append({"type": "source_changed", "source_id": "main", "detail": str(error)[:500]})

        try:
            plan = tools.prepare_plan(store, task_id)
        except Exception as error:
            problems.append({"type": "stale_version", "detail": str(error)[:500]})
            return Review(problems)
        if plan.mode == "manual_pdf":
            problems.append({"type": "scope", "mode": plan.mode, "pending": list(plan.pending),
                             "detail": "manual_pdf cannot be released by the service"})
        if plan.pending:
            problems.append({"type": "scope", "mode": plan.mode, "pending": list(plan.pending)})
        if problems:
            return Review(problems)

        saved = {}
        for role in ("result", "topology", "issues", "manifest", "labels", "corrections"):
            try:
                saved[role] = store.read_artifact(task_id, role)
            except Exception as error:
                problems.append({"type": "missing_artifact", "artifact": role, "detail": str(error)[:300]})
        if problems:
            return Review(problems)

        result, topology, issues_doc = saved["result"], saved["topology"], saved["issues"]
        if not isinstance(result, dict):
            return Review([{"type": "invalid_result", "detail": "result must be an object"}])
        if result.get("task_id") != task_id or result.get("source") != task.get("source"):
            problems.append({"type": "stale_version", "detail": "result task or source does not match task.json"})
        if result.get("mode") != plan.mode:
            problems.append({"type": "stale_version", "detail": "result mode does not match effective settings"})

        planned = {region["region_id"]: region for region in plan.regions}
        regions = result.get("region_results")
        if not isinstance(regions, dict):
            problems.append({"type": "region_coverage", "detail": "region_results must be an object"})
        else:
            if set(regions) != set(planned):
                problems.append({"type": "region_coverage", "expected": sorted(planned), "actual": sorted(regions)})
            for name, region in regions.items():
                expected_region = planned.get(name)
                if not isinstance(region, dict):
                    problems.append({"type": "region_coverage", "region_id": name})
                    continue
                if expected_region and (region.get("unit_id") != expected_region.get("unit_id")
                                        or region.get("role") != expected_region.get("role")):
                    problems.append({"type": "region_coverage", "region_id": name,
                                     "detail": "unit or role differs from effective plan"})
                if region.get("status") != "done":
                    problems.append({"type": "region_failed", "region_id": name,
                                     "status": region.get("status"), "error": region.get("error")})
        if plan.pending or result.get("pending_units") not in ([], None):
            problems.append({"type": "scope", "pending": list(plan.pending),
                             "result_pending": result.get("pending_units")})
        if result.get("duplicates") != plan.duplicates:
            problems.append({"type": "scope", "detail": "duplicates differ from effective classification"})
        coverage = result.get("coverage")
        units = plan.ledger.get("units") or []
        expected_coverage = {"total": len(units), "classified": len(units) - len(plan.pending)}
        if coverage != expected_coverage:
            problems.append({"type": "scope", "coverage": coverage, "expected_coverage": expected_coverage})

        _check_corrections(plan, issues_doc, problems)
        _check_issues(plan, issues_doc, result, topology, problems)
        _check_strings(topology, expected, result, problems)
        _check_relation_issues(topology, issues_doc, problems)

        status = result.get("status")
        unresolved_count = issues_doc.get("unresolved") if isinstance(issues_doc, dict) else 0
        if status not in {"completed", "completed_with_unresolved"}:
            problems.append({"type": "working_status", "status": status})
        elif unresolved_count and status != "completed_with_unresolved":
            problems.append({"type": "working_status", "status": status, "unresolved": unresolved_count})
        elif not unresolved_count and status != "completed":
            problems.append({"type": "working_status", "status": status, "unresolved": 0})
        if problems:
            return Review(problems)

        # Recompute from the originals without the mutable region cache.
        try:
            observations = tools.measure_regions(plan)
            merged = tools.match_access(plan, tools.merge_wiring(plan, observations))
            verified = tools.validate_station(plan, merged, tools.compile_topology(merged["manifest"]))
        except Exception as error:
            problems.append({"type": "replay_error", "detail": str(error)[:500]})
            return Review(problems)
        for role in ("result", "topology", "issues", "manifest", "labels"):
            if fingerprint(_normalized(role, saved[role])) != fingerprint(_normalized(role, verified[role])):
                problems.append({"type": "replay_mismatch", "artifact": role})
        try:
            for name, message in source_errors(plan.task).items():
                problems.append({"type": "source_changed", "source_id": name, "detail": message})
        except Exception as error:
            problems.append({"type": "source_changed", "source_id": "main", "detail": str(error)[:500]})
        if problems:
            return Review(problems)

        data = dict(
            saved,
            status=status,
            decision=decision,
            provenance=provenance,
            input_hashes={key: source["sha256"] for key, source in plan.task["sources"].items()},
            scope=plan.ledger,
            settings=plan.config,
        )
        return Review([], Delivery(version=fingerprint(data), **data))
