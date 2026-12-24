"""Reproduce the working station and freeze exactly the evidence accepted for release."""
from pv_topology.contracts.boundary import boundary_adapter

from collections.abc import Mapping
from dataclasses import dataclass
import json
from math import isfinite
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from pv_topology import tools
from pv_topology.contracts.boundary import DELIVERY_BOUNDARY_ERRORS
from pv_topology.contracts import (
    ISSUE_CANDIDATE_FIELDS, issue_can_defer, validate_unresolved_candidates,
)
from pv_topology.contracts.bundle import build_bundle
from pv_topology.contracts.snapshot import StationSnapshot, relation_metrics
from pv_topology.contracts.station import compile_station
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.workflow.evidence import _reference_unit, _source_matches, _validate_evidence
from pv_topology.tools.planning import reconcile_revisions, revision_state
from pv_topology.tools.regions import region_dependency, source_errors
from pv_topology.topology.corrections import _validate_module_updates
from pv_topology.topology.revisions import (
    apply_revisions, semantic_state,
)
from pv_topology.workflow.units import view_matches_unit
from pv_topology.workspace.store import station_inputs

from . import confirmations
from . import coverage as string_count_coverage
from .settings import AgentSettings
from .verified_delivery import VerifiedRegionCache



class DeliveryReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid")
    inputs_digest: str
    version: str
    status: Literal["completed", "completed_with_unresolved"]
    input_hashes: dict[str, str]
    result: dict
    decision: str
    provenance: dict


class AcceptedStation(DeliveryReceipt):
    snapshot: StationSnapshot = Field(exclude=True)

    @property
    def facts_delivery(self) -> bool:
        return False

    def acceptance(self):
        return None

    def bundle(self, job_id, inputs):
        if fingerprint(station_inputs(job_id, inputs)) != self.inputs_digest:
            raise ValueError("Delivery inputs differ from the accepted job")
        bundle = build_bundle(job_id, self.snapshot, inputs["created_at"])
        if bundle["manifest.json"]["version"] != self.version:
            raise ValueError("Station changed after acceptance")
        return bundle


class AcceptedFacts(AcceptedStation):
    archive: dict[str, bytes] = Field(exclude=True)

    @property
    def facts_delivery(self) -> bool:
        return True

    def acceptance(self):
        from pv_topology.contracts.fact_snapshot import relation_statuses

        counts = relation_statuses(self.snapshot.topology)
        total = sum(counts.values())
        return dict(required_fields=total, reviewed_fields=total,
                    confirmed_fields=counts["confirmed"], unresolved_fields=counts["unresolved"],
                    inferred_fields=0, missing_fields=0, review_complete=True, affected_strings=0,
                    open_issues=0, missing=[], missing_group_count=0)


@dataclass(frozen=True)
class Review:
    problems: list[dict]
    delivery: AcceptedStation | None = None


_RELATIONS = (("inverter", "inverter_id"), ("mppt", "mppt"), ("terminal", "terminal"))
_LOCATOR_FIELDS = ("source_id", "unit_id", "region_id", "page", "layout", "coordinate_frame", "bbox")
_ACCESS_ROW_REF_FIELDS = ("label_source_ref", "mppt_source_ref", "terminal_source_ref",
                          "count_source_ref", "row_source_ref")
DELIVERY_RULES_VERSION = 15
_VERIFIED_REGIONS = VerifiedRegionCache()


def clear_verified_regions() -> None:
    """Drop process-local verified region proofs after a task run completes."""
    _VERIFIED_REGIONS.clear()


def _issue_problem(issue, detail):
    return {
        **{key: issue.get(key) for key in ("type", "issue_id", "string_id", "source_ref", "status")},
        "detail": detail,
    }


def _check_candidates(issue, problems, decision=None):
    kind = issue.get("type")
    present = [field for field in (*ISSUE_CANDIDATE_FIELDS.values(), "candidate_counts") if field in issue]
    for field in present:
        value = issue.get(field)
        if not isinstance(value, list) or not value or any(item in (None, "") for item in value):
            problems.append(_issue_problem(issue, f"{field} must keep supported candidate values"))
    if decision is not None:
        try:
            submitted = validate_unresolved_candidates(kind, decision)
        except ValueError as error:
            problems.append(_issue_problem(issue, str(error)))
        else:
            if submitted:
                field, values = submitted
                if field not in issue:
                    problems.append(_issue_problem(
                        issue, f"unresolved issue is missing {field} from the submitted decision"))
                elif issue.get(field) != values:
                    problems.append(_issue_problem(
                        issue, f"saved {field} does not match the submitted unresolved decision"))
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


def _correction_problem(plan, change, issue_by_id, *, strict=False):
    kind = change.get("type")
    if kind == "unresolved":
        issue = issue_by_id.get(change.get("issue_id"))
        if issue is None or strict:
            try:
                _validate_evidence(plan.ledger, change, issue or {})
            except (TypeError, KeyError, ValueError) as error:
                return f"invalid checked_refs: {error}"
            if strict and (not isinstance(change.get("reason"), str)
                           or not change["reason"].strip()):
                return "unresolved correction needs a non-empty reason"
        return None
    try:
        _validate_evidence(plan.ledger, change, None)
    except (TypeError, KeyError, ValueError) as error:
        return f"invalid source_ref: {error}"
    if kind in ("label", "continuation") and change.get("source_ref") is not None:
        reference = change.get("source_ref")
        if not isinstance(reference, dict):
            return "invalid source_ref: source_ref must be an object"
        try:
            _validate_evidence(plan.ledger, {"type": "electrical", "source_ref": reference}, None)
        except (TypeError, KeyError, ValueError) as error:
            return f"invalid source_ref: {error}"
    basis = change.get("basis")
    if kind == "electrical":
        fields = [name for name in ("inverter_id", "mppt", "terminal") if name in change]
        status = change.get("status", "confirmed")
        if (not fields or "inverter" in change or not isinstance(basis, str) or not basis.strip()
                or status not in {"confirmed", "inferred", "unresolved"}
                or (status == "confirmed" and not change.get("source_ref") and not change.get("source_refs"))):
            return "invalid graded electrical correction"
    elif kind == "route":
        ordered, members = change.get("ordered_module_ids"), change.get("member_ids")
        updates = change.get("module_updates")
        lists_valid = all(value is None or isinstance(value, list) for value in (ordered, members))
        ordered = ordered if isinstance(ordered, list) else []
        members = members if isinstance(members, list) else []
        selected = ordered or members
        one_list = bool(ordered) != bool(members)
        status = change.get("status")
        status_valid = ((bool(ordered) and status in (None, "traced", "inferred"))
                        or (bool(members) and status in (None, "membership_only")))
        geometry_only = not selected and updates is not None
        if updates is not None:
            if not isinstance(updates, list) or not updates or (geometry_only and status is not None):
                return "invalid route correction"
            try:
                _validate_module_updates(change)
            except (KeyError, TypeError, ValueError):
                return "invalid route correction"
        if not geometry_only and (not lists_valid or not one_list or not status_valid):
            return "invalid route correction"
        direction = change.get("direction_basis")
        if (not all(isinstance(module_id, str) and module_id for module_id in selected)
                or not isinstance(basis, str) or not basis.strip()
                or (direction is not None and direction not in {"canonical", "inferred_polarity", "verified_polarity"})
                or (direction == "verified_polarity" and not change.get("source_ref"))):
            return "invalid route correction"
    elif kind == "access_row":
        if (not isinstance(basis, str) or not basis.strip()
                or not set(("string_id", "count", "inverter_id", "mppt", "terminal")) & set(change)
                or change.get("status") not in (None, "confirmed", "inferred")):
            return "invalid access_row correction"
    elif kind == "label":
        bbox = change.get("bbox")
        bbox_valid = (isinstance(bbox, list) and len(bbox) == 4
                      and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in bbox)
                      and bbox[0] < bbox[2] and bbox[1] < bbox[3])
        if (not change.get("string_id") or not bbox_valid
                or change.get("status") not in (None, "inferred")
                or (change.get("status") == "inferred" and not str(change.get("basis") or "").strip())):
            return "invalid label correction"
    elif kind == "continuation":
        if (not isinstance(change.get("from_route_id"), str) or not change["from_route_id"]
                or not isinstance(change.get("to_route_id"), str) or not change["to_route_id"]
                or change["from_route_id"] == change["to_route_id"]
                or not isinstance(change.get("from_module_id"), str) or not change["from_module_id"]
                or not isinstance(change.get("to_module_id"), str) or not change["to_module_id"]
                or not isinstance(change.get("marker"), str) or not change["marker"].strip()
                or not isinstance(basis, str) or not basis.strip()):
            return "invalid continuation correction"
    elif strict:
        return f"unknown correction type {kind!r}"
    return None


def _revision_evidence_problems(plan, history, issue_by_id, problems):
    for index, record in enumerate(history):
        if not isinstance(record, dict):
            continue
        revision_id = record.get("revision_id")
        location = f"revision_history[{index}]"

        def add(detail):
            problem = {"type": "invalid_revision", "location": location, "detail": detail}
            if isinstance(revision_id, str) and revision_id:
                problem["revision_id"] = revision_id
            problems.append(problem)

        action = record.get("action")
        change = record.get("change")
        if action in ("propose", "supersede"):
            if isinstance(change, dict) and not (
                    isinstance(record.get("target"), dict) and record["target"].get("kind") == "artifact"):
                detail = _correction_problem(plan, change, issue_by_id, strict=True)
                if detail:
                    add(f"invalid revision change: {detail}")
            change_basis = change.get("basis") if isinstance(change, dict) else None
            change_reason = change.get("reason") if isinstance(change, dict) else None
            if not any(isinstance(value, str) and value.strip()
                       for value in (record.get("basis"), change_basis, change_reason)):
                add("revision requires a non-empty basis")
        reference = record.get("source_ref")
        if reference is not None:
            if not isinstance(reference, dict):
                add("source_ref must be an object")
            else:
                try:
                    _validate_evidence(plan.ledger, {"type": "electrical", "source_ref": reference}, None)
                except (TypeError, KeyError, ValueError) as error:
                    add(f"invalid source_ref: {error}")
        applied = record.get("applied_changes")
        if isinstance(applied, list):
            for applied_index, item in enumerate(applied):
                if not isinstance(item, dict):
                    continue
                detail = _correction_problem(plan, item, issue_by_id, strict=True)
                if detail:
                    add(f"invalid applied_changes[{applied_index}]: {detail}")


def _check_revision_history(plan, issues_doc, history, plan_revisions, saved_changes, artifacts, problems):
    issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issue_by_id = {item.get("issue_id"): item for item in issues or [] if isinstance(item, dict)}
    if history is not None and not isinstance(history, list):
        problems.append({"type": "invalid_revision_history", "location": "revision_history",
                         "detail": "revision_history must be a list"})
        return
    if plan_revisions is not None and not isinstance(plan_revisions, list):
        problems.append({"type": "invalid_revision_history", "location": "plan.revisions",
                         "detail": "plan.revisions must be a list"})
        return
    history_records = history or []
    plan_records = plan_revisions or []
    if plan_records and history is None:
        problems.append({"type": "invalid_revision_history", "location": "revision_history",
                         "detail": "saved settings must preserve revision_history for applied revisions"})
        return
    if not history_records and not plan_records:
        return
    if saved_changes is not None and not isinstance(saved_changes, list):
        problems.append({"type": "invalid_correction", "detail": "saved corrections must be a list"})
        return
    if plan_records != history_records:
        problems.append({"type": "revision_history_mismatch",
                         "detail": "Plan revisions do not match persisted revision history."})
    _revision_evidence_problems(plan, history_records, issue_by_id, problems)
    base_changes = saved_changes if isinstance(saved_changes, list) else list(getattr(plan, "changes", []) or [])
    try:
        if isinstance(artifacts, dict):
            state = revision_state(plan.cache_root, history_records, plan.ledger, plan.config, artifacts)
        else:
            state = semantic_state(getattr(plan, "manifest", None), getattr(plan, "topology", None), None)
        replay = apply_revisions(history_records, base_changes, [], issues or [], state=state)
    except (TypeError, KeyError, ValueError, AttributeError) as error:
        problems.append({"type": "invalid_revision_history",
                         "detail": f"revision history replay failed: {error}"[:500]})
        return
    invalidations = list(replay.get("invalidations") or [])
    invalidated_records = [
        record.get("invalidated") or {
            "revision_id": record.get("revision_id"), "reason": "invalidated",
            "requires_reanalysis": True, "target": record.get("target"),
        }
        for record in history_records
        if isinstance(record, dict) and record.get("status") == "invalidated"
    ]
    for item in invalidated_records:
        if item not in invalidations:
            invalidations.append(item)
    if invalidations:
        problems.append({"type": "revision_invalidations", "source": "history_replay",
                         "count": len(invalidations), "invalidations": invalidations[:10],
                         "detail": "Persisted revision history has invalidated revisions; "
                                   "re-analyze or supersede them before delivery."})
    replayed = replay.get("changes")
    if replayed != base_changes:
        problems.append({"type": "revision_replay_mismatch",
                         "detail": "Replaying revision history does not reproduce saved corrections."})
    plan_changes = getattr(plan, "changes", None)
    if isinstance(plan_changes, list) and replayed != plan_changes:
        problems.append({"type": "revision_replay_mismatch",
                         "detail": "Replaying revision history does not reproduce effective plan changes."})


def _check_corrections(plan, issues_doc, problems, *, revision_history=None,
                       saved_changes=None, artifacts=None):
    issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issue_by_id = {item.get("issue_id"): item for item in issues or [] if isinstance(item, dict)}
    for index, change in enumerate(plan.changes):
        if not isinstance(change, dict):
            problems.append({"type": "invalid_correction", "index": index})
            continue
        kind = change.get("type")
        target = {"type": "invalid_correction", "index": index, "correction_type": kind,
                  "issue_id": change.get("issue_id"), "route_id": change.get("route_id")}
        detail = _correction_problem(plan, change, issue_by_id)
        if detail:
            problems.append({**target, "detail": detail})
    invalidations = getattr(plan, "invalidations", None)
    if invalidations:
        values = invalidations if isinstance(invalidations, list) else [invalidations]
        problems.append({"type": "revision_invalidations", "count": len(values),
                         "invalidations": values[:10],
                         "detail": "Resolved revision invalidations are required before delivery."})
    history = revision_history
    if history is None and saved_changes is None and artifacts is None:
        config = getattr(plan, "config", None)
        if isinstance(config, dict):
            history = config.get("revision_history")
        if history is None:
            history = getattr(plan, "revision_history", None)
    _check_revision_history(
        plan, issues_doc, history, getattr(plan, "revisions", None),
        saved_changes, artifacts, problems,
    )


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
        if not isinstance(kind, str) or not issue_can_defer(kind, issue):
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
        _check_candidates(issue, problems, decision)
        if resolution_matches and len(problems) == before:
            resolved[issue_id] = issue
    return resolved


def _check_strings(topology, expected, result, problems, *, reviewed=()):
    if not isinstance(topology, dict):
        problems.append({"type": "invalid_topology", "detail": "topology must be an object"})
        return
    strings = topology.get("strings")
    modules = topology.get("modules")
    summary = topology.get("summary")
    if (not isinstance(strings, list) or any(not isinstance(item, dict) for item in strings)
            or not isinstance(modules, dict)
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
            or (expected is not None and len(unique_ids) != expected and not any(
                i["type"] == "declared_total_mismatch" and i.get("field") == "string_count"
                and i.get("expected") == expected and i.get("observed") == len(unique_ids) for i in reviewed))):
        problems.append({"type": "string_coverage", "expected": expected, "unique": len(unique_ids),
                         "rows": len(strings)})

    table_only = {i.get("string_id") for i in reviewed if i["type"] == "missing_route"}
    assigned: set[Any] = set()
    route_ids: dict[Any, Any] = {}
    paths: dict[Any, Any] = {}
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
        elif (sid in table_only and string.get("label_evidence") == "access_row" and source_refs
              and members == [] and not ordered and edges == [] and status is None):
            continue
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
    for issue in reviewed:
        if issue["type"] == "module_membership_unresolved":
            missing_modules.difference_update(issue["module_ids"])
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

    connections = topology.get("connection_observations")
    if not isinstance(connections, list) or any(not isinstance(row, dict) for row in connections):
        problems.append({"type": "connection_coverage"})
        connections = []
    else:
        conn_ids = [row.get("string_id") for row in connections]
        if (len(conn_ids) != len(unique_ids) or len(set(conn_ids)) != len(conn_ids)
                or set(conn_ids) != unique_ids):
            problems.append({"type": "connection_coverage"})

    states = ("confirmed", "inferred", "unresolved")
    for row in connections:
        sid = row.get("string_id")
        refs = row.get("source_refs")
        for name, key in _RELATIONS:
            state = row.get(name + "_status")
            value = row.get(key)
            basis = row.get(name + "_basis")
            valid = state in states and isinstance(basis, str) and bool(basis.strip())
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
        if row.get("terminal_status") == "unresolved" and row.get("terminal_basis") == "terminal_conflict":
            if row.get("terminal_candidate") in (None, ""):
                problems.append({"type": "candidate_missing", "field": "terminal", "string_id": sid})

    actual_summary = {
        "module_count": len(modules),
        "assigned_module_count": sum(1 for module in modules.values()
                                     if isinstance(module, dict) and module.get("string_id") is not None),
        "string_count": len(strings),
    }
    try:
        metrics, relation_counts = relation_metrics(topology["relations"])
    except (KeyError, TypeError) as exc:
        problems.append({"type": "invalid_topology", "detail": f"Invalid station relations: {exc}"})
        return
    actual_summary.update(metrics)
    for field, value in actual_summary.items():
        if summary.get(field) != value:
            problems.append({"type": "summary_inconsistency", "field": field,
                             "recorded": summary.get(field), "actual": value})
    if result.get("topology_summary") != summary:
        problems.append({"type": "summary_inconsistency", "field": "result.topology_summary"})
    recorded = result.get("relations") if isinstance(result.get("relations"), dict) else {}
    for name, values in relation_counts.items():
        if recorded.get(name) != dict(values):
            problems.append({"type": "summary_inconsistency", "field": f"relations.{name}"})


def _check_relation_issues(topology, issues_doc, problems):
    if not isinstance(topology, dict) or not isinstance(issues_doc, dict):
        return
    connections = topology.get("connection_observations")
    if not isinstance(connections, list):
        return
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
        if not row or row.get(field + "_status") != "unresolved":
            problems.append({"type": "invalid_relation", "field": field, "string_id": sid,
                             "issue_id": issue.get("issue_id")})
            continue
        value = row.get(field if field != "inverter" else "inverter_id")
        if value is not None or (prefix == "inferred" and row.get(field + "_candidate") in (None, "")):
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
            if name == "terminal" and row.get("terminal_unmarked"):
                continue
            if name == "terminal" and row.get("terminal_basis") == "terminal_conflict":
                matched = any(issue.get("type") == "terminal_conflict" and sid in (issue.get("string_ids") or [])
                              for issue in owned)
            else:
                matched = any(issue.get("type") in (f"missing_{name}", f"inferred_{name}")
                              and issue.get("string_id") == sid
                              for issue in owned)
                if not matched:
                    candidate = ISSUE_CANDIDATE_FIELDS[f"missing_{name}"]
                    matched = any(issue.get(candidate) for issue in owned)
            if not matched:
                problems.append({"type": "invalid_relation", "field": name, "string_id": sid,
                                 "detail": "unresolved field has no reviewed issue"})


def _bbox(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        box = [float(item) for item in value]
    except (TypeError, ValueError):
        return None
    if not all(isfinite(item) for item in box) or box[0] >= box[2] or box[1] >= box[3]:
        return None
    return box


def _locator(plan_region, reference=None):
    source = {}
    if isinstance(plan_region, dict):
        source.update({key: plan_region.get(key) for key in _LOCATOR_FIELDS
                       if key != "bbox" and plan_region.get(key) is not None})
    if isinstance(reference, dict):
        source.update({key: reference.get(key) for key in _LOCATOR_FIELDS
                       if reference.get(key) is not None})
    box = _bbox(source.get("bbox"))
    if box is None:
        source.pop("bbox", None)
    else:
        source["bbox"] = box
    if source.get("coordinate_frame") is None:
        source["coordinate_frame"] = "pdf_display_pt" if source.get("page") is not None else "drawing_xy"
    return {key: source[key] for key in _LOCATOR_FIELDS if source.get(key) is not None}


def _covers(outer, inner, tolerance=1e-6):
    return (outer[0] <= inner[0] + tolerance and outer[1] <= inner[1] + tolerance
            and outer[2] >= inner[2] - tolerance and outer[3] >= inner[3] - tolerance)


def _clip_box(box, bounds):
    clipped = [max(box[0], bounds[0]), max(box[1], bounds[1]),
               min(box[2], bounds[2]), min(box[3], bounds[3])]
    return clipped if clipped[0] < clipped[2] and clipped[1] < clipped[3] else None


def _unit_box(ledger, unit_id):
    if unit_id is None:
        return None
    unit = next((item for item in ledger.get("units") or []
                 if isinstance(item, dict) and item.get("unit_id") == unit_id), None)
    return _bbox(((unit or {}).get("signals") or {}).get("bounds"))


def _decision_view_covers(ledger, target_ref, decision):
    """Return whether a recorded view covers the target, or None when it cannot be located."""
    target_box = _bbox(target_ref.get("bbox"))
    unit_id = _reference_unit(ledger, target_ref)
    if target_box is None or unit_id is None:
        return None
    unit_box = _unit_box(ledger, unit_id)
    require_crop = unit_box is not None and not _covers(target_box, unit_box)
    scope = {key: value for key, value in target_ref.items() if key != "bbox"}
    references = decision.get("checked_refs") if isinstance(decision, dict) else None
    if not isinstance(references, list):
        return False
    views = [view for view in ledger.get("views") or [] if isinstance(view, dict)]
    for reference in references:
        if not isinstance(reference, dict):
            continue
        box = _bbox(reference.get("bbox"))
        if box is None or not _covers(box, target_box):
            continue
        for view in views:
            if view.get("overlay") is not False:
                continue
            if not view_matches_unit(ledger, view, unit_id):
                continue
            if _source_matches(view, scope) and _source_matches(view, reference):
                if require_crop:
                    view_box = _bbox((view.get("source_ref") or {}).get("bbox"))
                    effective = _clip_box(view_box, unit_box) if view_box is not None else None
                    if (effective is None or not _covers(effective, target_box)
                            or _covers(effective, unit_box)):
                        continue
                return True
    return False


def _access_row_for_issue(issue, rows):
    row_id = issue.get("row_id")
    if isinstance(row_id, str) and row_id:
        return next((row for row in rows if row.get("row_id") == row_id), None)
    string_id, group = issue.get("string_id"), issue.get("group_id")
    if isinstance(string_id, str) and string_id:
        matches = [row for row in rows if row.get("string_id") == string_id
                   and (group is None or row.get("group_id") == group)]
        if len(matches) == 1:
            return matches[0]
    return None


def _access_row_reference(row, unit_box, fallback=None):
    source = row.get("source_ref") if isinstance(row.get("source_ref"), dict) else None
    source_box = _bbox((source or {}).get("bbox"))
    if source_box is not None and (unit_box is None or not _covers(source_box, unit_box)):
        return source
    for field in _ACCESS_ROW_REF_FIELDS:
        candidate = row.get(field)
        box = _bbox((candidate or {}).get("bbox")) if isinstance(candidate, dict) else None
        if box is not None and (unit_box is None or not _covers(box, unit_box)):
            return candidate
    return source or fallback


def _append_evidence_problems(problems, records, glyph_reviews, row_counts, unmatched_counts):
    groups: dict[Any, list[dict[str, Any]]] = {}
    for record in records:
        groups.setdefault((record["cause"], record.get("region_id") or ""), []).append(record)
    for (cause, _), rows in sorted(groups.items()):
        rows.sort(key=lambda item: (str(item.get("issue_type")), str(item.get("issue_id"))))
        region_id = rows[0].get("region_id")
        issue_types: dict[Any, int] = {}
        for row in rows:
            issue_types[row["issue_type"]] = issue_types.get(row["issue_type"], 0) + 1
        if cause == "unmapped_glyphs":
            evidence = dict(glyph_reviews.get(region_id) or {})
            detail = ("Unresolved label matches in this region still have unread original glyphs. "
                      "Decode the glyphs and re-extract, or inspect the cited original label boxes "
                      "and record a covering non-overlay view plus a specific failure basis.")
        else:
            evidence = {"access_rows": row_counts.get(region_id, 0),
                        "unmatched_rows": unmatched_counts.get(region_id, 0)}
            detail = ("Access rows in this region remain unmatched. Reconcile the fresh access rows "
                      "and labels, or inspect the cited original row locations and record covering "
                      "non-overlay views plus specific failure bases.")
        problems.append({
            "type": "unresolved_evidence",
            "cause": cause,
            "region_id": region_id,
            "count": len(rows),
            "issue_types": issue_types,
            "evidence": evidence,
            "examples": [{"issue_id": row.get("issue_id"), "issue_type": row.get("issue_type"),
                          "target_ref": row.get("target_ref")} for row in rows[:3]],
            "detail": detail,
        })


def _check_unresolved_evidence(plan, verified, problems):
    issues_doc = verified.get("issues")
    issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else None
    unresolved = [issue for issue in issues or []
                  if isinstance(issue, dict) and issue.get("status") == "unresolved"]
    if not unresolved:
        return
    decisions = {item.get("issue_id"): item for item in plan.changes
                 if isinstance(item, dict) and item.get("type") == "unresolved"}
    regions = {region["region_id"]: region for region in plan.regions}
    result = verified.get("result") if isinstance(verified.get("result"), dict) else {}
    raw_glyph_summary = result.get("glyph_review")
    glyph_summary: dict[str, Any] = raw_glyph_summary if isinstance(raw_glyph_summary, dict) else {}
    raw_glyph_reviews = glyph_summary.get("regions")
    glyph_reviews: dict[str, Any] = raw_glyph_reviews if isinstance(raw_glyph_reviews, dict) else {}
    rows = [row for row in (verified.get("manifest") or {}).get("access_rows") or []
            if isinstance(row, dict) and not row.get("reserved") and not row.get("blank")]
    row_counts: dict[Any, int] = {}
    unmatched_counts: dict[Any, int] = {}
    for row in rows:
        region_id = row.get("region_id") or (row.get("source_ref") or {}).get("region_id")
        row_counts[region_id] = row_counts.get(region_id, 0) + 1
    for issue in unresolved:
        if issue.get("type") != "access_row_unmatched":
            continue
        row = _access_row_for_issue(issue, rows)
        if row is None:
            continue
        region_id = row.get("region_id") or (row.get("source_ref") or {}).get("region_id")
        unmatched_counts[region_id] = unmatched_counts.get(region_id, 0) + 1

    records = []
    for issue in unresolved:
        decision = decisions.get(issue.get("issue_id"))
        if not isinstance(decision, dict):
            continue
        kind = issue.get("type")
        raw_issue_ref = issue.get("source_ref")
        issue_ref: dict[str, Any] = raw_issue_ref if isinstance(raw_issue_ref, dict) else {}
        region_id = issue.get("region_id") or issue_ref.get("region_id")
        if kind == "pdf_label_route_match":
            if region_id not in glyph_reviews:
                continue
            target_ref = _locator(regions.get(region_id), issue_ref)
            if _decision_view_covers(plan.ledger, target_ref, decision) is False:
                records.append({"cause": "unmapped_glyphs", "region_id": region_id,
                                "issue_id": issue.get("issue_id"), "issue_type": kind,
                                "target_ref": target_ref})
        elif kind == "access_row_unmatched":
            row = _access_row_for_issue(issue, rows)
            if row is not None:
                region_id = row.get("region_id") or (row.get("source_ref") or {}).get("region_id") or region_id
            plan_region = regions.get(region_id)
            base_ref = _locator(plan_region, (row or {}).get("source_ref") or issue_ref)
            unit_box = _unit_box(plan.ledger, _reference_unit(plan.ledger, base_ref))
            row_ref = (_access_row_reference(row, unit_box, base_ref) if row is not None else base_ref)
            target_ref = _locator(plan_region, row_ref)
            if _decision_view_covers(plan.ledger, target_ref, decision) is False:
                records.append({"cause": "unmatched_access_rows", "region_id": region_id,
                                "issue_id": issue.get("issue_id"), "issue_type": kind,
                                "target_ref": target_ref})
    _append_evidence_problems(problems, records, glyph_reviews, row_counts, unmatched_counts)


def _normalized(role, document):
    value = dict(document)
    value.pop("schema_version", None)
    if role == "result":
        value.pop("glyph_review", None)
    if role == "result" and isinstance(value.get("region_results"), dict):
        value["region_results"] = {key: {**item, "reused": False} if isinstance(item, dict) else item
                                   for key, item in value["region_results"].items()}
    return value


def _remember_measured_regions(plan, dependencies, reused_records, collected_records):
    regions = {region["region_id"]: region for region in plan.regions}
    for region_id, record in collected_records.items():
        if region_id in reused_records:
            continue
        dependency = dependencies.get(region_id)
        region = regions.get(region_id)
        if dependency is None or region is None:
            continue
        try:
            current = region_dependency(plan, region, rules_version=DELIVERY_RULES_VERSION)
        except (OSError, KeyError, TypeError, ValueError):
            continue
        if current == dependency:
            _VERIFIED_REGIONS.put(dependency, record)


def verify_candidate_binding(store, task_id, artifacts=None, provenance=None):
    """Verify candidate selection/freeze state and its published artifacts."""
    from pv_topology.tools.candidate_versions import list_candidates, require_candidate_selection

    provenance = provenance if isinstance(provenance, Mapping) else {}
    provenance_id = provenance.get("candidate")
    if provenance_id is None:
        provenance_id = provenance.get("candidate_id")
    if provenance_id is not None:
        if not isinstance(provenance_id, str) or not provenance_id.strip():
            raise ValueError("Candidate id in provenance must be a non-empty string.")
        selection = require_candidate_selection(store, task_id, provenance_id, require_published=True)
        return provenance_id, selection

    listing = list_candidates(store, task_id)
    selection = listing.get("selection")
    frozen = listing.get("frozen")
    selected_id = selection.get("candidate_id") if isinstance(selection, dict) else None
    if selected_id is None and isinstance(frozen, dict):
        selected_id = frozen.get("candidate_id")
    if selected_id is not None:
        verified = require_candidate_selection(store, task_id, selected_id, require_published=True)
        return selected_id, verified

    valid_ids = listing.get("valid_candidate_ids")
    if not isinstance(valid_ids, list):
        valid_ids = [item.get("candidate_id") for item in listing.get("candidates") or []
                     if isinstance(item, dict) and item.get("valid") and item.get("candidate_id")]
    if len(valid_ids) > 1:
        raise ValueError("Multiple valid candidates require an evidence-backed selection.")
    if len(valid_ids) == 1 and provenance.get("tool") == "commit_candidate":
        require_candidate_selection(store, task_id, valid_ids[0], require_published=True)
        return valid_ids[0], None
    return None, None


def _check_candidate_selection(store, task_id, provenance, problems):
    candidate = None
    if isinstance(provenance, Mapping):
        candidate = provenance.get("candidate")
        if candidate is None:
            candidate = provenance.get("candidate_id")
    candidate = candidate if isinstance(candidate, str) else None
    try:
        return verify_candidate_binding(store, task_id, provenance=provenance)
    except (ImportError, OSError, ValueError, TypeError, KeyError) as error:
        problems.append({"type": "candidate_selection", "candidate": candidate,
                         "detail": str(error)[:500]})
    return candidate, None


def _inside_workspace(store, value):
    if not isinstance(value, str) or not value:
        return False
    try:
        Path(value).resolve().relative_to(store.root.resolve())
        return True
    except (OSError, RuntimeError, ValueError):
        return False


_PUBLIC_PATH_FIELDS = frozenset({"file", "drawing", "original_source"})
_PUBLIC_REF_FIELDS = frozenset({"ref", "refs"})


def _public_input_name(value: str, source_id: str, root: Path | None) -> str:
    path = Path(value)
    if not path.is_absolute():
        return path.as_posix()
    if root is None:
        return source_id
    resolved = path.resolve()
    if not resolved.is_relative_to(root):
        return source_id
    return resolved.relative_to(root).as_posix()


def _public_path(value: str, bindings: Mapping[str, str]) -> str:
    if value in bindings:
        return bindings[value]
    if not Path(value).is_absolute():
        return value
    raise ValueError("Unbound absolute path in delivery source field")


def public_delivery_data(
    data: Mapping[str, Any],
    *,
    task: Mapping[str, Any] | None = None,
    root: Path | str | None = None,
) -> dict[str, Any]:
    """Copy delivery data with known source locations bound to task inputs."""
    root_path = Path(root).resolve() if root is not None else None
    bindings: dict[str, str] = {}
    sources = task.get("sources") if isinstance(task, Mapping) else None
    if isinstance(sources, Mapping):
        for source_id, info in sources.items():
            if not isinstance(source_id, str) or not isinstance(info, Mapping):
                continue
            raw = info.get("source") or info.get("drawing")
            if not isinstance(raw, str) or not raw:
                continue
            public_name = _public_input_name(raw, source_id, root_path)
            for field in ("source", "drawing"):
                value = info.get(field)
                if isinstance(value, str) and value:
                    bindings[value] = public_name
                    if task is not None and "recorded_sources" in task:
                        bindings[task["recorded_sources"][source_id][field]] = public_name

    def walk(value: Any, context: str | None = None) -> Any:
        if isinstance(value, Mapping):
            result: dict[Any, Any] = {}
            for key, item in value.items():
                name = key if isinstance(key, str) else ""
                if name == "source":
                    if isinstance(item, str):
                        result[key] = _public_path(item, bindings)
                    else:
                        result[key] = walk(item, "source")
                elif name in _PUBLIC_REF_FIELDS or name.endswith(("_ref", "_refs")):
                    result[key] = walk(item, "ref")
                elif name in _PUBLIC_PATH_FIELDS and isinstance(item, str):
                    if context is not None:
                        result[key] = _public_path(item, bindings)
                    else:
                        result[key] = item
                else:
                    result[key] = walk(item, context)
            return result
        if isinstance(value, (list, tuple)):
            return [walk(item, context) for item in value]
        return value

    return walk(data)


@boundary_adapter
def inspect_delivery(store: tools.TaskStore, task_id: str, expected: int | None, decision: str,
                     provenance: dict, *, use_verified_cache: bool = True) -> Review:
    """Check both extract and commit_candidate without changing their working artifacts."""
    with store.lock(task_id):
        try:
            task = store.read_task(task_id)
        except DELIVERY_BOUNDARY_ERRORS as error:
            return Review([{"type": "missing_task", "detail": str(error)[:500]}])
        problems: list[dict[str, Any]] = []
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
        except DELIVERY_BOUNDARY_ERRORS as error:
            problems.append({"type": "source_changed", "source_id": "main", "detail": str(error)[:500]})

        try:
            plan = tools.prepare_plan(store, task_id)
        except DELIVERY_BOUNDARY_ERRORS as error:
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
            except DELIVERY_BOUNDARY_ERRORS as error:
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

        string_count_record = None
        effective_expected = expected
        try:
            string_count_record = string_count_coverage.load_record(store, task_id)
            if string_count_record is not None:
                effective_expected = string_count_coverage.validate_record(
                    plan.ledger, string_count_record, expected, store=store, task_id=task_id
                )
        except (ValueError, TypeError, KeyError, OSError) as error:
            problems.append({"type": "string_count_record", "detail": str(error)[:500]})

        saved_settings = {}
        settings_path = store.task_directory(task_id) / "settings.json"
        if settings_path.is_file():
            try:
                saved_settings = store.read_json(settings_path)
            except (OSError, ValueError, TypeError) as error:
                problems.append({"type": "invalid_settings", "detail": str(error)[:300]})
        revision_history = None
        if isinstance(saved_settings, dict) and "revision_history" in saved_settings:
            revision_history = saved_settings["revision_history"]
        saved_changes = (saved["corrections"].get("corrections")
                         if isinstance(saved["corrections"], dict) else None)
        _check_corrections(
            plan, issues_doc, problems,
            revision_history=revision_history, saved_changes=saved_changes, artifacts=saved,
        )
        _check_issues(plan, issues_doc, result, topology, problems)
        reviewed = [i for i in issues_doc["issues"] if i.get("status") == "unresolved"
                        and i.get("checked_refs") and i.get("resolution")]
        _check_strings(topology, effective_expected, result, problems, reviewed=reviewed)
        _check_relation_issues(topology, issues_doc, problems)

        _, candidate_selection = _check_candidate_selection(
            store, task_id, provenance, problems
        )

        status = result.get("status")
        unresolved_count = issues_doc.get("unresolved") if isinstance(issues_doc, dict) else 0
        unmarked = any(r.get("terminal_unmarked") for r in topology.get("connection_observations") or [])
        unknown_order = any(s["order"]["status"] == "unresolved"
                            for s in topology.get("relations", {}).get("series", []))
        if status not in {"completed", "completed_with_unresolved"}:
            problems.append({"type": "working_status", "status": status})
        elif (unresolved_count or unmarked or unknown_order) and status != "completed_with_unresolved":
            problems.append({"type": "working_status", "status": status, "unresolved": unresolved_count})
        elif not unresolved_count and not unmarked and not unknown_order and status != "completed":
            problems.append({"type": "working_status", "status": status, "unresolved": 0})
        if problems:
            return Review(problems)

        dependencies = {}
        reused_records = {}
        if use_verified_cache:
            try:
                dependencies = {
                    region["region_id"]: region_dependency(
                        plan, region, rules_version=DELIVERY_RULES_VERSION
                    )
                    for region in plan.regions
                }
            except OSError as error:
                problems.append({"type": "source_changed", "source_id": "main", "detail": str(error)[:500]})
                return Review(problems)
            except DELIVERY_BOUNDARY_ERRORS as error:
                problems.append({"type": "replay_error", "detail": str(error)[:500]})
                return Review(problems)
            for region_id, dependency in dependencies.items():
                record = _VERIFIED_REGIONS.get(dependency)
                if record is not None:
                    reused_records[region_id] = record

        collected_records: dict[Any, Any] = {}
        try:
            observations = tools.measure_regions(
                plan,
                use_cache=False,
                reuse_records=reused_records if use_verified_cache else None,
                collected_records=collected_records if use_verified_cache or plan.revisions else None,
            )
            merged = tools.match_access(plan, tools.merge_wiring(plan, observations))
            verified = tools.validate_station(plan, merged, tools.compile_topology(merged["manifest"]))
            reconcile_revisions(plan, verified, collected_records)
            if plan.invalidations:
                return Review([{"type": "revision_invalidations", "source": "verified_replay",
                                "count": len(plan.invalidations), "invalidations": plan.invalidations[:10]}])
        except DELIVERY_BOUNDARY_ERRORS as error:
            problems.append({"type": "replay_error", "detail": str(error)[:500]})
            return Review(problems)
        for role in ("result", "topology", "issues", "manifest", "labels"):
            if fingerprint(_normalized(role, saved[role])) != fingerprint(_normalized(role, verified[role])):
                problems.append({"type": "replay_mismatch", "artifact": role})
        try:
            for name, message in source_errors(plan.task).items():
                problems.append({"type": "source_changed", "source_id": name, "detail": message})
        except DELIVERY_BOUNDARY_ERRORS as error:
            problems.append({"type": "source_changed", "source_id": "main", "detail": str(error)[:500]})
        if problems:
            return Review(problems)
        _check_unresolved_evidence(plan, verified, problems)
        if problems:
            return Review(problems)
        if use_verified_cache:
            _remember_measured_regions(plan, dependencies, reused_records, collected_records)

        delivery_provenance = {**provenance, "effective_expected": effective_expected}
        delivery_provenance.pop("string_count", None)
        delivery_provenance.pop("candidate_selection", None)
        if string_count_record is not None:
            delivery_provenance["string_count"] = string_count_record
        if candidate_selection is not None:
            delivery_provenance["candidate_selection"] = candidate_selection
        public_data = public_delivery_data(
            {
                "status": status,
                "input_hashes": {
                    key: source["sha256"] for key, source in plan.task["sources"].items()
                },
                "scope": plan.ledger,
                "settings": plan.config,
                "corrections": saved["corrections"],
                "result": saved["result"],
                "topology": saved["topology"],
                "manifest": saved["manifest"],
                "issues": saved["issues"],
                "decision": decision,
                "provenance": delivery_provenance,
            },
            task=plan.task,
            root=store.root,
        )
        if plan.inputs["expected"] is not None and plan.inputs["expected"] != expected:
            return Review([{"type": "invalid_delivery_contract", "detail": "Job expected count changed"}])
        try:
            snapshot = compile_station(plan.station_id, public_data, plan.inputs, preview=False)
        except ValueError as error:
            return Review([{"type": "invalid_delivery_contract", "detail": str(error)}])
        return Review([], AcceptedStation(
            version=snapshot.version(plan.station_id, plan.inputs["created_at"]),
            status=snapshot.report["status"], input_hashes=public_data["input_hashes"],
            result={key: public_data["result"][key] for key in ("task_id", "source")},
            decision=decision, provenance=public_data["provenance"],
            inputs_digest=fingerprint(plan.inputs), snapshot=snapshot,
        ))


def recover_delivery(
    root: Path,
    task_id: str,
    expected: int | None,
    settings: AgentSettings,
    *,
    require_model_confirmation: bool = False,
) -> tuple[AcceptedStation | None, list[dict[str, Any]]]:
    path = root / "accepted.json"
    if not path.is_file():
        return None, []
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("accepted.json must contain an object")
        delivery = DeliveryReceipt.model_validate(raw)
    except (OSError, ValueError, TypeError) as exc:
        return None, [{"type": "invalid_accepted", "detail": str(exc)[:500]}]

    store = tools.TaskStore(root)
    try:
        if "baseline" in delivery.provenance:
            from .fact_baseline import fact_delivery

            baseline = json.loads((root / "facts" / "baseline.json").read_bytes())
            restored = fact_delivery(store, task_id, expected, json.dumps(baseline["facts"]),
                                     delivery.provenance["review_id"], delivery.provenance["replay_id"],
                                     settings=settings, recovering=True)
            if restored.model_dump() != delivery.model_dump():
                raise ValueError("Frozen drawing differs from the accepted version")
            return restored, []
        task = store.read_task(task_id)
        sources = task["sources"]
        if not isinstance(sources, dict):
            raise ValueError("task sources must be an object")
        source_hashes = {}
        for name, info in sources.items():
            if not isinstance(info, dict) or not isinstance(info.get("sha256"), str):
                raise ValueError(f"task source {name!r} has no sha256")
            source_hashes[name] = info["sha256"]
        public_source = public_delivery_data(
            {"source": task.get("source")}, task=task, root=root
        )["source"]
        selection = json.loads((root / "selection.json").read_text(encoding="utf-8"))
        if not isinstance(selection, dict):
            raise ValueError("selection.json must contain an object")
        selection_digest = string_count_coverage.selection_digest(store, task_id)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return None, [{
            "type": "stale_accepted",
            "detail": f"Persisted accepted delivery cannot bind to this task and selection: {exc}"[:500],
        }]

    issues: list[dict[str, Any]] = []
    if delivery.result.get("task_id") != task_id:
        issues.append({"type": "stale_accepted", "detail": "accepted delivery belongs to another task"})
    if delivery.result.get("source") != public_source:
        issues.append({"type": "stale_accepted", "detail": "accepted delivery source differs from the task"})
    if delivery.input_hashes != source_hashes:
        issues.append({
            "type": "stale_accepted",
            "detail": "accepted delivery input hashes differ from the current task sources",
        })
    fields = ("tool", "candidate", "string_count_digest")
    accepted_selection = {key: delivery.provenance.get(key) for key in fields if key in delivery.provenance}
    current_selection = {key: selection.get(key) for key in fields if key in selection}
    if accepted_selection != current_selection:
        issues.append({
            "type": "stale_selection",
            "detail": "accepted delivery does not match the current selection; run extract or commit_candidate first",
        })
    elif selection.get("string_count_digest") != selection_digest:
        issues.append({
            "type": "stale_selection",
            "detail": "string count changed after selection; run extract or commit_candidate before requesting delivery",
        })
    if issues:
        return None, issues

    provenance = {
        **selection,
        "model": None if delivery.provenance.get("model", settings.vlm_model) is None else settings.vlm_model,
        "rules": DELIVERY_RULES_VERSION,
    }
    try:
        if "model_confirmation_record" in delivery.provenance:
            provenance.update(confirmations.delivery_evidence(store, task_id))
        review = inspect_delivery(store, task_id, expected, delivery.decision, provenance)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        return None, [{"type": "validation_error", "detail": str(exc)[:1000]}]
    if review.delivery is not None:
        if (review.delivery.version != delivery.version
                or review.delivery.inputs_digest != delivery.inputs_digest
                or review.delivery.status != delivery.status):
            return None, [{"type": "stale_accepted", "detail": "Rebuilt station differs from the accepted version"}]
        if require_model_confirmation and "model_confirmation_record" not in review.delivery.provenance:
            return None, [{
                "type": "model_confirmation_required",
                "detail": "The accepted delivery lacks original drawing confirmations.",
            }]
        return review.delivery, []
    return None, review.problems or [{
        "type": "stale_accepted",
        "detail": "persisted accepted delivery did not pass current validation; request delivery again after correction",
    }]
