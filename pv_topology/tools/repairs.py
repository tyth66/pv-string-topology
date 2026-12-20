"""Apply deterministic repair candidates to one task working station."""

from __future__ import annotations

from copy import deepcopy
import time

from pv_topology.workflow import repair as repair_workflow
from pv_topology.workspace import TaskStore

from .station import compile_topology, match_access, merge_wiring
from .validation import comparison_topology, validate_station


def evaluate_corrections(plan, observations, corrections, cache=None):
    """Recompute the station with extra corrections without writing workspace files."""
    candidate = deepcopy(plan)
    candidate.changes = [*plan.changes, *deepcopy(corrections)]
    candidate.station = None
    merged = merge_wiring(candidate, observations, cache=cache)
    connected = match_access(candidate, merged, cache=cache)
    topology = compile_topology(connected["manifest"], cache=cache)
    artifacts = validate_station(candidate, connected, topology, cache=cache)
    return candidate, artifacts


def empty_summary(reason=None):
    summary = {"generated": 0, "skipped": 0, "eligible": 0, "evaluated": 0,
               "combined_evaluations": 0, "combined_ms": 0, "budget_limited": 0,
               "blocked": 0, "attempted": 0, "accepted": 0, "rejected": 0,
               "needs_review": 0, "elapsed_ms": 0, "records": []}
    if reason:
        summary["reason"] = reason
    return summary


def _comparison_topology(plan, artifacts):
    topology = artifacts.get("topology") or {}
    if repair_workflow.station_topology_complete(topology):
        return topology
    baseline_plan = deepcopy(plan)
    baseline_plan.station = None
    try:
        completed = comparison_topology(
            baseline_plan, deepcopy(artifacts.get("manifest") or {}),
            deepcopy(topology), deepcopy(artifacts.get("issues") or {"issues": []}))
    except (KeyError, TypeError, ValueError):
        return None
    return completed if repair_workflow.station_topology_complete(completed) else None


def _comparison_candidate(plan, base, candidate, spec):
    """Preview both sides of a local transfer without publishing a partial station."""
    if repair_workflow.station_topology_complete(candidate["topology"]):
        return candidate
    if not repair_workflow.can_preview_membership(base, candidate, spec):
        return candidate
    topology = _comparison_topology(plan, candidate)
    return {**candidate, "topology": topology} if topology else candidate


def _finish(summary, started):
    summary["attempted"] = summary["evaluated"] + summary["combined_evaluations"]
    summary["elapsed_ms"] = int(round((time.monotonic() - started) * 1000))
    return summary


def _record_summary(record):
    return {key: record[key] for key in ("repair_id", "rule", "status", "reason", "component_repair_ids")
            if key in record}


def _independent(specs):
    seen_keys, seen_strings = set(), set()
    for spec in specs:
        keys = repair_workflow.protected_targets(spec.get("corrections") or [])
        strings = {target.get("string_uid") or target.get("string_id")
                   for target in spec.get("targets") or [] if isinstance(target, dict)}
        strings.discard(None)
        if (keys & seen_keys) or (strings & seen_strings):
            return False
        seen_keys.update(keys)
        seen_strings.update(strings)
    return True


def _combined_spec(specs):
    return {
        "rule": "combined_deterministic_repair", "rule_version": 1,
        "components": [{"rule": spec.get("rule"),
                        "targets": [deepcopy(target) for target in spec.get("targets") or []]}
                       for spec in specs],
        "targets": [deepcopy(target) for spec in specs for target in spec.get("targets") or []],
        "issue_ids": [issue for spec in specs for issue in spec.get("issue_ids") or []],
        "corrections": [deepcopy(correction) for spec in specs for correction in spec.get("corrections") or []],
        "basis": "联合采用互不影响的确定性修复。",
        "evidence_refs": [deepcopy(ref) for spec in specs for ref in spec.get("evidence_refs") or []],
    }


MAX_REPAIR_CANDIDATES = 8


def _evaluate_combined(plan, observations, artifacts, baseline_topology, cache, specs, summary):
    combined_spec = _combined_spec(specs)
    started = time.monotonic()
    summary["combined_evaluations"] += 1
    try:
        candidate_plan, candidate_artifacts = evaluate_corrections(
            plan, observations, combined_spec["corrections"], cache=cache)
        comparison = _comparison_candidate(candidate_plan, artifacts, candidate_artifacts, combined_spec)
        allowed, reason, _before, combined_after = repair_workflow.admissible(
            artifacts, comparison, combined_spec, base_topology=baseline_topology)
    except (KeyError, TypeError, ValueError) as error:
        allowed, reason, combined_after = False, f"repair evaluation failed: {error}", None
        candidate_plan = candidate_artifacts = None
    summary["combined_ms"] += int(round((time.monotonic() - started) * 1000))
    return combined_spec, candidate_plan, candidate_artifacts, combined_after, allowed, reason


def _adopt_combined(plan, artifacts, base_quality, base_digest, combined_spec, candidate_plan,
                    candidate_artifacts, combined_after, members, state, summary):
    combined_id = repair_workflow.repair_id(combined_spec)
    combined_key = repair_workflow.attempt_key(plan, combined_spec)
    auto_corrections = []
    for spec, _repair_id, _key, _component in members:
        for correction in repair_workflow.add_auto_metadata(spec["corrections"], spec):
            correction["auto_repair"]["combined_repair_id"] = combined_id
            auto_corrections.append(correction)
    candidate_plan.changes = [*plan.changes, *auto_corrections]
    component_ids = [member[1] for member in members]
    record = {
        "repair_id": combined_id, "attempt_key": combined_key, "rule": combined_spec["rule"],
        "rule_version": combined_spec.get("rule_version"), "targets": combined_spec["targets"],
        "issue_ids": combined_spec["issue_ids"], "corrections": deepcopy(auto_corrections),
        "basis": combined_spec["basis"], "evidence_refs": combined_spec["evidence_refs"],
        "base_digest": base_digest, "quality_before": base_quality, "quality_after": combined_after,
        "diff": repair_workflow.repair_diff(artifacts, candidate_artifacts),
        "component_repair_ids": component_ids,
        "status": "adopted", "reason": "unique combined evidence improvement adopted",
    }
    state["repairs"][combined_id] = record
    state["attempts"][combined_key] = {"repair_id": combined_id, "status": "adopted",
                                        "reason": record["reason"]}
    for spec, repair_id, key, component in members:
        component["status"] = "included"
        component["combined_repair_id"] = combined_id
        component["reason"] = "included in combined deterministic repair"
        state["repairs"][repair_id] = component
        state["attempts"][key] = {"repair_id": repair_id, "status": "included",
                                    "combined_repair_id": combined_id, "reason": component["reason"]}
    summary["accepted"] = 1
    summary["records"].append(_record_summary(record))
    return candidate_plan, candidate_artifacts


def run_auto_repairs(store: TaskStore, task_id: str, directory, plan, observations, artifacts, *,
                     state=None, cache=None):
    """Evaluate deterministic repair candidates and adopt a unique improvement."""
    started = time.monotonic()
    if plan.revisions or plan.invalidations:
        return plan, artifacts, _finish(empty_summary("active revisions require agent review"), started), state
    candidates = repair_workflow.repair_candidates(plan, artifacts)
    if not candidates:
        return plan, artifacts, _finish(empty_summary(), started), state
    generated = len(candidates)
    if state is None:
        state = repair_workflow.load_repair_state(directory, task_id)
    rejected = repair_workflow.rejected_repair_ids(state)
    summary = empty_summary()
    summary["generated"] = generated
    eligible = []
    for spec in candidates:
        repair_id = repair_workflow.repair_id(spec)
        key = repair_workflow.attempt_key(plan, spec)
        if repair_id in rejected or key in state["attempts"]:
            summary["skipped"] += 1
            continue
        eligible.append((spec, repair_id, key))
    summary["eligible"] = len(eligible)
    if len(eligible) > MAX_REPAIR_CANDIDATES:
        selected = eligible[:MAX_REPAIR_CANDIDATES]
        summary["budget_limited"] = len(eligible) - len(selected)
    else:
        selected = eligible
    base_quality = repair_workflow.repair_quality(artifacts)
    base_digest = repair_workflow.artifact_digest(artifacts)
    baseline_topology = _comparison_topology(plan, artifacts)
    combination = eligible if len(eligible) > 1 and _independent([item[0] for item in eligible]) else []
    if len(combination) > 1:
        combination_specs = [item[0] for item in combination]
        combined_preview = _combined_spec(combination_specs)
        combined_id_preview = repair_workflow.repair_id(combined_preview)
        combined_key_preview = repair_workflow.attempt_key(plan, combined_preview)
        if combined_id_preview not in rejected and combined_key_preview not in state["attempts"]:
            combined = _evaluate_combined(
                plan, observations, artifacts, baseline_topology, cache, combination_specs, summary)
            combined_spec, candidate_plan, candidate_artifacts, combined_after, allowed, reason = combined
            if allowed:
                members = []
                for spec, repair_id, key in combination:
                    component = {
                        "repair_id": repair_id, "attempt_key": key, "base_digest": base_digest,
                        "rule": spec["rule"], "rule_version": spec.get("rule_version"),
                        "targets": deepcopy(spec.get("targets") or []),
                        "issue_ids": deepcopy(spec.get("issue_ids") or []),
                        "corrections": deepcopy(spec.get("corrections") or []),
                        "basis": spec.get("basis"), "evidence_refs": deepcopy(spec.get("evidence_refs") or []),
                        "quality_before": base_quality, "quality_after": None,
                    }
                    members.append((spec, repair_id, key, component))
                candidate_plan, candidate_artifacts = _adopt_combined(
                    plan, artifacts, base_quality, base_digest, combined_spec, candidate_plan,
                    candidate_artifacts, combined_after, members, state, summary)
                return candidate_plan, candidate_artifacts, _finish(summary, started), state
            state["attempts"][combined_key_preview] = {
                "repair_id": combined_id_preview, "status": "not_admissible", "reason": reason}
    evaluated = []
    for spec, repair_id, key in selected:
        started_candidate = time.monotonic()
        summary["evaluated"] += 1
        record = {
            "repair_id": repair_id, "attempt_key": key, "base_digest": base_digest, "rule": spec["rule"],
            "rule_version": spec.get("rule_version"), "targets": deepcopy(spec.get("targets") or []),
            "issue_ids": deepcopy(spec.get("issue_ids") or []),
            "corrections": deepcopy(spec.get("corrections") or []),
            "basis": spec.get("basis"), "evidence_refs": deepcopy(spec.get("evidence_refs") or []),
            "quality_before": base_quality,
        }
        try:
            candidate_plan, candidate_artifacts = evaluate_corrections(
                plan, observations, spec["corrections"], cache=cache)
        except (KeyError, TypeError, ValueError) as error:
            candidate_plan = candidate_artifacts = None
            allowed, reason, after = False, f"repair evaluation failed: {error}", None
        else:
            record["diff"] = repair_workflow.repair_diff(artifacts, candidate_artifacts)
            record["evaluation_ms"] = int(round((time.monotonic() - started_candidate) * 1000))
            comparison = _comparison_candidate(candidate_plan, artifacts, candidate_artifacts, spec)
            if not repair_workflow.station_topology_complete(comparison["topology"]):
                record["status"] = "blocked"
                record["reason"] = "candidate blocked by remaining structural issues"
                record["quality_after"] = None
                summary["blocked"] += 1
                summary["records"].append(_record_summary(record))
                continue
            allowed, reason, _before, after = repair_workflow.admissible(
                artifacts, comparison, spec, base_topology=baseline_topology)
        record["quality_after"] = after
        record["diff"] = repair_workflow.repair_diff(artifacts, candidate_artifacts) if candidate_artifacts else None
        record["evaluation_ms"] = int(round((time.monotonic() - started_candidate) * 1000))
        record["status"] = "candidate" if allowed else "not_admissible"
        record["reason"] = reason
        if not allowed:
            record["status"] = "not_admissible"
            state["repairs"][repair_id] = record
            state["attempts"][key] = {"repair_id": repair_id, "status": "not_admissible", "reason": reason}
            summary["rejected"] += 1
            summary["records"].append(_record_summary(record))
            continue
        evaluated.append((spec, repair_id, key, record, candidate_plan, candidate_artifacts))
    if not evaluated:
        return plan, artifacts, _finish(summary, started), state

    distinct = {}
    for item in evaluated:
        spec, repair_id, key, record, candidate_plan, candidate_artifacts = item
        identity = repair_workflow.canonical_json({
            "topology": candidate_artifacts.get("topology"),
            "issues": candidate_artifacts.get("issues"),
            "manifest": candidate_artifacts.get("manifest"),
        })
        distinct.setdefault(identity, []).append(item)
    if len(distinct) > 1:
        unique_items = [items[0] for items in distinct.values()]
        specs = [item[0] for item in unique_items]
        combined = None
        if _independent(specs):
            combined_preview = _combined_spec(specs)
            combined_id_preview = repair_workflow.repair_id(combined_preview)
            combined_key_preview = repair_workflow.attempt_key(plan, combined_preview)
            if combined_id_preview not in rejected and combined_key_preview not in state["attempts"]:
                _cs, _cp, _ca, _after, combined_allowed, combined_reason = _evaluate_combined(
                    plan, observations, artifacts, baseline_topology, cache, specs, summary)
                if combined_allowed:
                    combined = (_cs, _cp, _ca, _after)
                else:
                    state["attempts"][combined_key_preview] = {
                        "repair_id": combined_id_preview, "status": "not_admissible",
                        "reason": combined_reason}
        if combined is None:
            for spec, repair_id, key, record, _candidate_plan, _candidate_artifacts in evaluated:
                record["status"] = "needs_review"
                record["reason"] = "multiple distinct repair improvements need agent comparison"
                state["repairs"][repair_id] = record
                state["attempts"][key] = {"repair_id": repair_id, "status": "needs_review",
                                            "reason": record["reason"]}
                summary["needs_review"] += 1
                summary["records"].append(_record_summary(record))
            return plan, artifacts, _finish(summary, started), state
        combined_spec, candidate_plan, candidate_artifacts, combined_after = combined
        members = [(spec, repair_id, key, component) for spec, repair_id, key, component, _cp, _ca in evaluated]
        candidate_plan, candidate_artifacts = _adopt_combined(
            plan, artifacts, base_quality, base_digest, combined_spec, candidate_plan,
            candidate_artifacts, combined_after, members, state, summary)
        return candidate_plan, candidate_artifacts, _finish(summary, started), state

    chosen = min(distinct.values(), key=lambda items: items[0][1])[0]
    spec, repair_id, key, record, candidate_plan, candidate_artifacts = chosen
    auto_corrections = repair_workflow.add_auto_metadata(spec["corrections"], spec)
    candidate_plan.changes = [*plan.changes, *auto_corrections]
    record["status"] = "adopted"
    record["reason"] = "unique evidence improvement adopted"
    record["corrections"] = deepcopy(auto_corrections)
    state["repairs"][repair_id] = record
    state["attempts"][key] = {"repair_id": repair_id, "status": "adopted", "reason": record["reason"]}
    for other in evaluated:
        if other[1] == repair_id:
            continue
        _spec, other_id, other_key, other_record, _cp, _ca = other
        other_record["status"] = "equivalent"
        other_record["reason"] = "equivalent to the adopted candidate"
        state["repairs"][other_id] = other_record
        state["attempts"][other_key] = {"repair_id": other_id, "status": "equivalent",
                                          "reason": other_record["reason"]}
        summary["records"].append(_record_summary(other_record))
    summary["accepted"] = 1
    summary["records"].append(_record_summary(record))
    return candidate_plan, candidate_artifacts, _finish(summary, started), state


def prepare_rejections(directory, task_id, rejections):
    """Validate rejections and apply them to in-memory repair state for publication."""
    if not isinstance(rejections, list):
        raise ValueError("auto_repair.reject must be a list")
    state = repair_workflow.load_repair_state(directory, task_id)
    requested = []
    seen = set()
    for item in rejections:
        if not isinstance(item, dict) or not isinstance(item.get("repair_id"), str) or not item["repair_id"]:
            raise ValueError("Each auto repair rejection needs repair_id and reason")
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("Each auto repair rejection needs a non-empty reason")
        repair_id = item["repair_id"]
        if not isinstance(state["repairs"].get(repair_id), dict):
            raise ValueError(f"Unknown repair_id {repair_id!r}")
        if repair_id in seen:
            continue
        seen.add(repair_id)
        requested.append((repair_id, reason.strip()))
    combined_requested = {}
    component_requested = {}
    for repair_id, reason in requested:
        record = state["repairs"][repair_id]
        if record.get("component_repair_ids"):
            combined_requested[repair_id] = reason
        else:
            component_requested[repair_id] = reason
    rejected_ids = set()
    for repair_id, reason in requested:
        record = state["repairs"][repair_id]
        record["status"] = "rejected"
        record["reason"] = reason
        record["rejection_reason"] = reason
        key = record.get("attempt_key")
        if key:
            state["attempts"][key] = {"repair_id": repair_id, "status": "rejected", "reason": reason}
        rejected_ids.add(repair_id)
    for combined_id, reason in combined_requested.items():
        combined = state["repairs"][combined_id]
        for component_id in combined.get("component_repair_ids") or []:
            component = state["repairs"].get(component_id)
            if isinstance(component, dict):
                component["status"] = "rejected"
                component["reason"] = reason
                component["rejection_reason"] = reason
                component["combined_repair_id"] = combined_id
                component_key = component.get("attempt_key")
                if component_key:
                    state["attempts"][component_key] = {
                        "repair_id": component_id, "status": "rejected",
                        "combined_repair_id": combined_id, "reason": reason}
            rejected_ids.add(component_id)
    affected_combined = set()
    for repair_id in component_requested:
        record = state["repairs"][repair_id]
        combined_id = record.get("combined_repair_id")
        if not combined_id:
            combined_id = next((cid for cid, item in state["repairs"].items()
                                if isinstance(item, dict) and repair_id in (item.get("component_repair_ids") or [])), None)
        if combined_id:
            affected_combined.add(combined_id)
    for combined_id in affected_combined:
        if combined_id in combined_requested:
            continue
        combined = state["repairs"].get(combined_id)
        if not isinstance(combined, dict):
            continue
        component_ids = list(combined.get("component_repair_ids") or [])
        rejected_components = [cid for cid in component_ids
                               if (state["repairs"].get(cid) or {}).get("status") == "rejected"]
        remaining = [cid for cid in component_ids if cid not in rejected_components]
        combined_key = combined.get("attempt_key")
        if remaining:
            combined["status"] = "blocked"
            combined["reason"] = (
                f"component repair(s) rejected: {', '.join(rejected_components)}; "
                "remaining combined repair is blocked")
            combined["rejection_reason"] = component_requested.get(rejected_components[-1], "")
            combined["blocked_by_rejection"] = (
                rejected_components[0] if len(rejected_components) == 1 else rejected_components)
            if combined_key:
                state["attempts"][combined_key] = {
                    "repair_id": combined_id, "status": "blocked", "reason": combined["reason"]}
        else:
            combined["status"] = "rejected"
            combined["reason"] = "all component repairs rejected"
            combined["rejection_reason"] = component_requested.get(
                rejected_components[-1] if rejected_components else "", combined.get("rejection_reason", ""))
            combined["blocked_by_rejection"] = rejected_components
            if combined_key:
                state["attempts"][combined_key] = {
                    "repair_id": combined_id, "status": "rejected", "reason": combined["reason"]}
            rejected_ids.add(combined_id)
    return rejected_ids, state

__all__ = ["evaluate_corrections", "empty_summary", "run_auto_repairs", "prepare_rejections"]