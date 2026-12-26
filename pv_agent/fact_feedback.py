"""Small projections of a worker report for Pi and the content-free action log."""
from collections import Counter, defaultdict
from collections.abc import Mapping
from hashlib import sha256
import json

from pv_topology.engineering.fact_problems import failure_fingerprint


def operation_code(message):
    code = str(message).split(":", 1)[0].split(",", 1)[0]
    if code in {
        "INVALID_SUBMISSION", "INVALID_DRAFT_PATH", "FACTS_CHANGED", "SOURCE_COVERAGE_CHANGED",
        "SOURCE_REVIEW_REQUIRED", "SOURCE_REVIEW_COUNT_MISMATCH", "SOURCE_REVIEW_COUNT_STORE_REQUIRED",
        "REPLAY_UNKNOWN", "REPLAY_REQUIRED", "INVALID_EVIDENCE_ID", "ENGINE_PROOF_STALE",
        "BASELINE_CONFLICT", "INCOMPLETE_SOURCE_SET", "SOURCE_VIEW_UNKNOWN", "INVALID_FACTS",
        "ENGINE_PROOF_BINDING", "ENGINE_PROOF_UNKNOWN", "ENGINE_PROOF_CORRUPTED", "ENGINE_PROOF_MISMATCH",
        "SOURCE_VIEW_MISMATCH", "SOURCE_REVIEW_IMAGE_MISMATCH", "ENGINE_PROOF_TARGET", "ENGINE_PROOF_FIELDS", "ENGINE_PROOF_REQUIRED",
        "COMPUTED_WITHOUT_PROOF", "BASELINE_CORRUPTED", "INVENTORY_MISMATCH", "SOURCE_CONFLICT",
        "SERIES_OWNER_CONFLICT", "SERIES_EDGE_CONFLICT", "ACCESS_COUNT_CONFLICT",
        "REPLAY_MISMATCH", "SOURCE_REVIEW_MISMATCH", "SOURCE_REVIEW_CHANGED", "REPLAY_BINDING",
    }:
        return code
    return "FACT_OPERATION_FAILED"


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _compact(value):
    if len(json.dumps(value, ensure_ascii=False)) <= 320:
        return value
    if isinstance(value, list):
        return {"count": len(value), "first": _compact(value[0])}
    if isinstance(value, dict):
        return {k: _compact(v) for k, v in list(value.items())[:3]}
    return str(value)[:280]


def draft_scope(doc):
    """Summarize the draft's primary references so the lead can compare it with the originals."""
    refs = {item["id"]: item for item in doc["evidence"]}
    totals: dict[str, Counter[str]] = defaultdict(Counter)
    inferred = []
    strings = {}
    for obj in doc["objects"]:
        if obj["kind"] not in ("module", "string", "terminal") or not obj["refs"]:
            continue
        unit = refs[obj["refs"][0]]["unit_id"]
        key = obj["kind"]
        if key == "terminal" and "usage_status" in obj:
            key += "_" + obj["usage_status"]
        if key == "string":
            strings[obj["id"]] = obj
        totals[unit][key] += 1
        if obj.get("label_status") == "inferred":
            inferred.append(dict(unit_id=unit, printed=obj.get("original_code"), inferred=obj["inferred_code"],
                                 basis=obj["label_basis"][:240]))
    reasoned: dict[str, list] = defaultdict(list)
    bases: dict[str, list[str]] = defaultdict(list)
    checks: Counter[str] = Counter()
    for relation in doc["relations"]:
        if relation["kind"] == "series" and relation["membership"]["status"] == "confirmed":
            obj = strings[relation["subject"]]
            members = relation["membership"]
            count = len(members["value"])
            declared = obj.get("declared_module_count")
            checks["members"] += count
            checks["undeclared" if declared is None else "matched" if declared == count else "different"] += 1
            bases[members["basis"]].append(obj["id"])
        for field, value in relation.items():
            if (isinstance(value, dict) and value.get("status") == "confirmed"
                    and value.get("method") == "reasoned"):
                reasoned[field].append(relation["subject"])
    observations = []
    for basis, group in list(bases.items())[:4]:
        sample = group[0]
        source = refs[strings[sample]["refs"][0]]
        observations.append(dict(strings=len(group), basis=basis[:240], example=sample,
                                 unit_id=source["unit_id"], bbox=source["bbox"]))
    return dict(by_primary_unit=totals, gaps_by_field=Counter(gap["field"] for gap in doc["gaps"]),
                access_diagram=Counter(c["value"] for c in doc["claims"] if c["field"] == "access_diagram"),
                inferred_labels=inferred, membership_counts=checks, membership_examples=observations,
                reasoned_fields={key: dict(count=len(ids), examples=ids[:8]) for key, ids in reasoned.items()})


def highlights(result, *, prepared=None):
    """Keep root causes and a few original locators visible even for exported reports."""
    issues = result.get("issues", [])
    counts = Counter(i["code"] for i in issues)
    examples = {}
    for issue in sorted(issues, key=lambda i: i["severity"] != "blocking"):
        code = issue["code"]
        if code in examples:
            continue
        example = {k: _compact(issue[k]) for k in (
            "issue_id", "targets", "fields", "expected", "observed", "reason", "competitors"
        ) if k in issue}
        if issue.get("next_views"):
            example["next_views"] = issue["next_views"][:2]
        examples[code] = example
        if len(examples) == 3:
            break
    compact = {k: result[k] for k in ("review_id", "replay_id", "submission", "facts_digest", "summary", "requirements",
                                        "checked", "scope", "rules", "coverage_id", "complete", "source_coverage", "feedback", "quality") if k in result}
    feedback = result.get("feedback")
    if isinstance(feedback, Mapping):
        compact_feedback = dict(feedback)
        problems = compact_feedback.pop("problems", None)
        if problems is not None:
            compact["problems"] = problems
        if compact_feedback:
            compact["feedback"] = compact_feedback
        else:
            compact.pop("feedback", None)
    if result.get("verification"):
        verified: dict[str, Counter[str]] = defaultdict(Counter)
        for fields in result["verification"].values():
            for field, state in fields.items():
                verified[field][state] += 1
        compact["verification_counts"] = verified
    for key in ("source_counts", "access_corrections", "count_discrepancies", "capacity_discrepancies"):
        if data := result.get("diagnostics", {}).get(key):
            compact[key] = data
    ownership = result.get("diagnostics", {}).get("ownership", {})
    if prepared and ownership:
        compact["ownership_evidence"] = dict(Counter(
            item["reason"] for item in ownership.values() if item["state"] == "supported"
        ))
    if prepared and set(prepared["access_diagram"]) == {"absent"}:
        total = prepared["summary"]["strings"]
        gaps = {"order": total, "terminal": total, "mppt": total}
        if (total and prepared["gaps_by_field"] == gaps and counts == {"UNRESOLVED": 3 * total}
                and all(i["severity"] == "unresolved" and i["targets"][-1] in gaps for i in issues)
                and all(compact["verification_counts"].get(key) == {"supported": total}
                        for key in ("membership", "inverter"))):
            compact.pop("problems", None)
            compact["scope_note"] = (
                "每串成员和逆变器归属均经原件支持。图纸未识别逐串接入表，保留 MPPT、端子和正负方向缺口。"
                "核对 observations 是否有遗漏的接入页。实际 MPPT 在图纸发布后从设备 JSON 获取。"
            )
    if paths := result.get("diagnostics", {}).get("undirected_paths"):
        compact["undirected_paths"] = dict(strings=len(paths), links=sum(len(p["modules"]) - 1 for p in paths.values()))
        if issues and all(i["code"] == "UNRESOLVED" and i["severity"] == "unresolved"
                          and len(i["targets"]) == 2 and i["targets"][1] == "order" and i["targets"][0] in paths
                          and i["reason"] == issues[0]["reason"] for i in issues):
            # Repeated direction gaps already share a count, cause and example.
            # The complete per-string problem groups remain in the exported report.
            compact.pop("problems", None)
            compact["undirected_paths"]["direction_gaps"] = len(issues)
    pending = {key: item for key, item in ownership.items() if item["state"] != "supported"}
    if pending:
        samples = {}
        for key, item in pending.items():
            reason = item["reason"]
            if reason in samples:
                continue
            proof = item.get("evidence", {})
            samples[reason] = dict(
                scope=key,
                locations=[dict(unit_id=loc["unit_id"], bbox=loc["bbox"])
                           for loc in (proof.get("locations") or proof.get("observed_locations", []))[:2]],
            )
            if len(samples) == 3:
                break
        compact["ownership"] = dict(counts=dict(Counter(i["reason"] for i in pending.values())), examples=samples)
    if "fragment" in result:
        compact["fragment"] = _compact(result["fragment"])
    if issues:
        compact.update(issue_counts=dict(counts), examples=examples)
    if "delta" in result:
        compact["delta"] = {k: len(v) if isinstance(v, (list, dict)) else v for k, v in result["delta"].items()}
        if "support" in result["delta"]:
            support = result["delta"]["support"]
            compact["delta"]["support"] = {k: len(v) if isinstance(v, list) else v for k, v in support.items()}
            compact["impact"] = dict(
                scope=result["scope_impact"], paths=len(result["affected_paths"]),
                affected_tasks=len(result["affected_tasks"]),
                tasks=[{k: task[k] for k in ("id", "action")} for task in result["affected_tasks"][:3]],
                lost=[{k: item[k] for k in ("subject", "field", "relation")} for item in support["lost"][:3]],
            )
    if "next_views" in result:
        compact["next_views"] = result["next_views"][:3]
    return compact


def check_event(action, result, raw):
    """Log only opaque field identifiers. The worker's progress ledger handles physical identity."""
    states = {_digest([relation, key])[:24]: state for relation, fields in result["verification"].items()
              for key, state in fields.items()}
    issues = result["issues"]
    # An invalid document may contain arbitrary keys and subject names.
    first = next((i for i in issues if i["severity"] == "blocking"), None)
    location = _digest(first["fields"]) if first and first.get("fields") else None
    metrics = {"mode", "fallback_reason", "observation_ms", "verification_ms", "elapsed_ms", "current_ms",
               "previous_ms", "cache_enabled", "cache", "replays"}
    source = result.get("diagnostics") or {}
    diagnostics = {k: v for k, v in source.items() if k in metrics}
    if "previous_validation" in source:
        diagnostics["previous_validation"] = {k: v for k, v in source["previous_validation"].items() if k in metrics}
    return dict(first_field=location, first_issue=first["issue_id"] if first else None,
                action=action, fragment="fragment" in result, digest=result["facts_digest"] or sha256(raw).hexdigest(),
                scope=_digest(result["scope"]) if result["scope"] is not None else None,
                rules=result["rules"], checked=result["checked"], requirements=result["requirements"],
                blocking=dict(Counter(i["code"] for i in issues if i["severity"] == "blocking")),
                failure_fingerprint=failure_fingerprint(result),
                review=bool(result.get("review_id")), replay=bool(result.get("replay_id")), states=states,
                diagnostics=diagnostics)


def _durations(phases):
    spans = sorted((row["started"], row["stopped"]) for row in phases if row["tool"] == "compute_end")
    wall = work = end = 0.0
    for start, stop in spans:
        work += stop - start
        wall += max(0, stop - max(start, end))
        end = max(end, stop)
    return {"compute_work_seconds": round(work, 4), "compute_wall_seconds": round(wall, 4)} if spans else {}


def investigation(events):
    """Compare only like scopes and rules. These deltas describe checks, never grant credit."""
    first: dict = {}
    previous: dict = {}
    previous_failure: dict = {}
    checks, tools, checkpoints, budgets, decisions, startup = [], [], [], [], [], []
    latest_experiment = None
    latest_check = None
    latest_closing = None
    duplicate_failures = 0
    new_competing_evidence = 0
    stop = None
    phases = []
    for event in events:
        if event["role"] != "runtime":
            continue
        kind = event["tool"]
        if kind in ("compute_start", "compute_end", "compute_released", "fact_operation", "professional_operation"):
            phases.append(event)
        elif kind == "fact_check":
            current = dict(event)
            states = current.pop("states")
            key = (current["rules"], current["scope"], current.get("fragment", False))
            repeat_key = (current.get("action"), *key)
            repeat = previous_failure.get(repeat_key)
            repeated = bool(repeat and repeat.get("failure_fingerprint") == current.get("failure_fingerprint"))
            changed_evidence = bool(
                repeat and repeat.get("digest") == current.get("digest") and not repeated
            )
            current["duplicate_failure"] = repeated
            current["new_competing_evidence"] = changed_evidence
            duplicate_failures += int(repeated)
            new_competing_evidence += int(changed_evidence)
            previous_failure[repeat_key] = current
            latest_check = current
            for label, history in (("first", first), ("previous", previous)):
                if key not in history:
                    current[label] = None
                    continue
                ref = history[key]
                current[label] = dict(
                    improved=sorted(k for k, s in states.items() if s == "supported" and ref.get(k) != s),
                    lost=sorted(k for k, s in ref.items() if s == "supported" and states.get(k) != s),
                    removed=len(ref.keys() - states.keys()))
            first.setdefault(key, states)
            previous[key] = states
            checks.append(current)
        elif kind == "tool_result":
            tools.append(event)
        elif kind == "checkpoint":
            checkpoints.append(event["seconds"])
        elif kind == "budget_decision":
            decisions.append({k: event[k] for k in ("reason", "changes", "granted", "sequence") if k in event})
        elif kind == "investigation_end":
            startup.extend(event["startup_seconds"])
        elif kind == "run_end":
            stop = event.get("stop_reason", event.get("status"))
        if event.get("budget"):
            budgets.append({k: event["budget"][k] for k in (
                "elapsed_seconds", "used", "limits", "hard_limits", "progress_events", "role_calls", "remaining_calls",
                "initial_limits", "closing", "remaining_seconds", "closing_estimate"
            ) if k in event["budget"]})
            closing = event["budget"].get("closing_estimate")
            if isinstance(closing, Mapping):
                latest_closing = dict(closing)
            continuity = event["budget"].get("continuity")
            if isinstance(continuity, Mapping):
                experiment = continuity.get("last_experiment")
                if isinstance(experiment, Mapping):
                    latest_experiment = dict(experiment)
                recent_check = continuity.get("last_check")
                if isinstance(recent_check, Mapping):
                    latest_check = dict(recent_check)
    return dict(**_durations(phases), checks=checks, budgets=budgets, tools=tools, phases=phases, checkpoints=len(checkpoints),
                decisions=decisions, startup_seconds=startup, stop_reason=stop,
                latest_experiment=latest_experiment, latest_check=latest_check, latest_closing=latest_closing,
                duplicate_failures=duplicate_failures, new_competing_evidence=new_competing_evidence,
                checkpoint_seconds=round(sum(checkpoints), 4) if checkpoints else None,
                tool_work_seconds=round(sum(t["seconds"] for t in tools), 4)
                if tools and all("seconds" in t for t in tools) else None)
