"""Derived recovery summaries and measured closing-time guidance for Pi investigations."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from hashlib import sha256
from io import BytesIO
import json
import math
import tarfile
from typing import Any, TypeGuard

from pv_topology.contracts.fact_snapshot import FACT_RULES

from .fact_progress import CELLS


MAX_TIMING_SAMPLES = 16
MAX_NOTE_CHARS = 720
MAX_BUDGET_NOTE_CHARS = 1800
MAX_SAFE_PATH = 160
RECOVERY_DIR = "pv-recovery"
VALIDATED_FACTS_PATH = f"{RECOVERY_DIR}/validated-facts.json"
REVIEWED_FACTS_PATH = f"{RECOVERY_DIR}/reviewed-facts.json"
RECOVERY_PATHS = frozenset((VALIDATED_FACTS_PATH, REVIEWED_FACTS_PATH))
TIMING_KINDS = (
    "model_call",
    "tool_call",
    "facts_replay",
    "facts_review",
    "facts_submit",
    "checkpoint",
    "restore",
)


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _nonnegative_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _finite_seconds(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    seconds = float(value)
    if not math.isfinite(seconds) or seconds < 0:
        return None
    return seconds


def _safe_path(value: Any) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_SAFE_PATH:
        return None
    if any(ord(char) < 32 for char in value) or value.startswith(("/", "\\")) or "\\" in value:
        return None
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    return value


def normalize_timings(value: Any) -> dict[str, list[float]]:
    raw = value if isinstance(value, Mapping) else {}
    result: dict[str, list[float]] = {}
    for kind in TIMING_KINDS:
        samples = raw.get(kind)
        clean: list[float] = []
        if isinstance(samples, Sequence) and not isinstance(samples, (str, bytes, bytearray)):
            for item in samples:
                seconds = _finite_seconds(item)
                if seconds is not None:
                    clean.append(round(seconds, 4))
        result[kind] = clean[-MAX_TIMING_SAMPLES:]
    return result


def add_timing_sample(value: Any, kind: str, seconds: float) -> dict[str, list[float]]:
    if kind not in TIMING_KINDS:
        raise ValueError(f"Unknown timing kind: {kind}")
    measured = _finite_seconds(seconds)
    if measured is None:
        raise ValueError("Timing samples must be finite nonnegative seconds")
    samples = normalize_timings(value)
    samples[kind].append(round(measured, 4))
    samples[kind] = samples[kind][-MAX_TIMING_SAMPLES:]
    return samples


def summarize_timings(value: Any) -> dict[str, dict[str, int | float | None]]:
    samples = normalize_timings(value)
    result: dict[str, dict[str, int | float | None]] = {}
    for kind in TIMING_KINDS:
        rows = samples[kind]
        result[kind] = {
            "samples": len(rows),
            "average_seconds": round(sum(rows) / len(rows), 3) if rows else None,
            "last_seconds": round(rows[-1], 3) if rows else None,
        }
    return result


def workspace_recovery_paths(archive: bytes) -> list[str]:
    if not archive:
        return []
    found: set[str] = set()
    with tarfile.open(fileobj=BytesIO(archive), mode="r:*") as bundle:
        for member in bundle.getmembers():
            name = member.name.removeprefix("./")
            if member.isfile() and name in RECOVERY_PATHS:
                found.add(name)
    return sorted(found)


def estimate_closing(deliverable: Any, timings: Any) -> dict[str, Any]:
    if not isinstance(deliverable, Mapping):
        return {
            "steps": [],
            "reserve": {"model_calls": 0, "tool_calls": 0},
            "seconds": None,
            "basis": "no_closing_work",
            "missing": [],
            "known_steps": [],
            "known_seconds": None,
            "review_submit": {
                "steps": [],
                "reserve": {"model_calls": 0, "tool_calls": 0},
                "seconds": None,
                "basis": "no_closing_work",
                "missing": [],
                "known_steps": [],
                "known_seconds": None,
            },
        }
    raw_steps = deliverable.get("steps")
    steps = [item for item in raw_steps if isinstance(item, str)] if isinstance(raw_steps, list) else []
    raw_reserve = deliverable.get("reserve")
    reserve = {
        key: int(raw_reserve.get(key, 0)) if isinstance(raw_reserve, Mapping)
        and _nonnegative_int(raw_reserve.get(key)) else 0
        for key in ("model_calls", "tool_calls")
    }
    if not steps:
        complete = deliverable.get("accepted") is True
        return {
            "steps": [],
            "reserve": reserve,
            "seconds": 0.0 if complete else None,
            "basis": "complete" if complete else "no_steps",
            "missing": [],
            "known_steps": [],
            "known_seconds": 0.0 if complete else None,
            "review_submit": {
                "steps": [],
                "reserve": {"model_calls": 0, "tool_calls": 0},
                "seconds": 0.0 if complete else None,
                "basis": "complete" if complete else "no_steps",
                "missing": [],
                "known_steps": [],
                "known_seconds": 0.0 if complete else None,
            },
        }

    measured = summarize_timings(timings)

    def average(kind: str) -> float | None:
        value = measured[kind]["average_seconds"]
        return float(value) if isinstance(value, (int, float)) else None

    model_seconds = average("model_call")
    generic_tool = average("tool_call")
    specialized = {
        step: average(f"facts_{step}") for step in ("replay", "review", "submit")
    }
    def estimate(substeps: list[str]) -> dict[str, Any]:
        if not substeps:
            return {
                "steps": [],
                "reserve": {"model_calls": 0, "tool_calls": 0},
                "seconds": 0.0,
                "basis": "complete",
                "missing": [],
                "known_steps": [],
                "known_seconds": 0.0,
            }
        step_missing: list[str] = []
        if model_seconds is None:
            step_missing.append("model_call")
        known: list[str] = []
        known_seconds = 0.0
        any_tool_sample = False
        for step in substeps:
            kind = f"facts_{step}" if step in specialized else "tool_call"
            tool_seconds = specialized[step] if step in specialized else generic_tool
            any_tool_sample = any_tool_sample or tool_seconds is not None
            if tool_seconds is None:
                step_missing.append(kind)
            if model_seconds is None or tool_seconds is None:
                continue
            known.append(step)
            known_seconds += model_seconds + tool_seconds
        step_reserve = {
            "model_calls": min(6, max(1, len(substeps))),
            "tool_calls": sum(1 for step in substeps if step in {"review", "submit"}),
        }
        if step_missing:
            return {
                "steps": substeps,
                "reserve": step_reserve,
                "seconds": None,
                "basis": "unmeasured" if model_seconds is None and not any_tool_sample else "partial_samples",
                "missing": sorted(set(step_missing)),
                "known_steps": known,
                "known_seconds": round(known_seconds, 3) if known else None,
            }
        return {
            "steps": substeps,
            "reserve": step_reserve,
            "seconds": round(known_seconds, 3),
            "basis": "recent_average",
            "missing": [],
            "known_steps": known,
            "known_seconds": round(known_seconds, 3),
        }

    total_estimate = estimate(steps)
    review_steps = [step for step in steps if step in {"review", "submit"}]
    review_submit = estimate(review_steps)
    if total_estimate["missing"]:
        return {
            "steps": steps,
            "reserve": reserve,
            "seconds": None,
            "basis": total_estimate["basis"],
            "missing": total_estimate["missing"],
            "known_steps": total_estimate["known_steps"],
            "known_seconds": total_estimate["known_seconds"],
            "review_submit": review_submit,
        }
    return {
        "steps": steps,
        "reserve": reserve,
        "seconds": total_estimate["seconds"],
        "basis": "recent_average",
        "missing": [],
        "known_steps": total_estimate["known_steps"],
        "known_seconds": total_estimate["known_seconds"],
        "review_submit": review_submit,
    }


def change_delta(current: Mapping[str, Any], presented: Any) -> dict[str, Any]:
    previous = presented if isinstance(presented, Mapping) else {}
    if not previous:
        return {
            "has_baseline": False,
            "progress_events": 0,
            "supported_claims": 0,
            "workspace_revision": 0,
            "draft_changed": False,
            "scripts_changed": False,
        }

    def integer_delta(key: str) -> int:
        now_value = current.get(key)
        old_value = previous.get(key)
        if not _nonnegative_int(now_value):
            return 0
        if not _nonnegative_int(old_value):
            return int(now_value)
        return max(0, int(now_value) - int(old_value))

    return {
        "has_baseline": True,
        "progress_events": integer_delta("progress_events"),
        "supported_claims": integer_delta("supported_claims"),
        "workspace_revision": integer_delta("workspace_revision"),
        "draft_changed": bool(current.get("draft_digest")
                              and current.get("draft_digest") != previous.get("draft_digest")),
        "scripts_changed": bool(current.get("scripts_sha256")
                                and current.get("scripts_sha256") != previous.get("scripts_sha256")),
    }


def canonical_script_digests(archive: bytes, selected: Sequence[str] | None = None) -> dict[str, str]:
    """Hash selected Python members directly from a checkpoint-style tar archive."""
    wanted = None
    if selected is not None:
        wanted = {
            path for item in selected
            if (path := _safe_path(item)) is not None and path.endswith(".py")
        }
    result: dict[str, str] = {}
    with tarfile.open(fileobj=BytesIO(archive), mode="r:*") as tar:
        for member in sorted(tar.getmembers(), key=lambda item: item.name):
            if not member.isfile():
                continue
            name = member.name.removeprefix("./")
            path = _safe_path(name)
            if path is None or not path.endswith(".py") or (wanted is not None and path not in wanted):
                continue
            stream = tar.extractfile(member)
            if stream is None:
                continue
            result[path] = sha256(stream.read()).hexdigest()
    return result


def binding_identity(binding: Any) -> dict[str, str]:
    raw = binding if isinstance(binding, Mapping) else {}
    references = {
        key: value for key, value in raw.items()
        if isinstance(key, str) and key.startswith("reference:")
    }
    return {
        "task": _digest(raw.get("task_id")),
        "original": _digest({
            "drawing_sha256": raw.get("drawing_sha256"),
            "source": raw.get("source"),
            "references": references,
        }),
        "environment": _digest({
            "image": raw.get("image"),
            "engine_sha256": raw.get("engine_sha256"),
        }),
        "rules": _digest(FACT_RULES),
    }


def facts_metrics(facts: Any) -> dict[str, Any]:
    state: Mapping[str, Any] = facts if isinstance(facts, Mapping) else {}
    raw_draft = state.get("draft")
    raw_scripts = state.get("scripts")
    raw_claims = state.get("claims")
    draft: Mapping[str, Any] = raw_draft if isinstance(raw_draft, Mapping) else {}
    scripts: Mapping[str, Any] = raw_scripts if isinstance(raw_scripts, Mapping) else {}
    claims: Mapping[str, Any] = raw_claims if isinstance(raw_claims, Mapping) else {}
    supported = 0
    for entry in claims.values():
        if isinstance(entry, Mapping) and isinstance(entry.get("values"), Mapping):
            supported += len(entry["values"])
    receipts = state.get("receipts")
    return {
        "draft_digest": draft.get("facts_digest") if isinstance(draft.get("facts_digest"), str) else None,
        "scripts_sha256": scripts.get("sha256") if isinstance(scripts.get("sha256"), str) else None,
        "supported_claims": supported,
        "receipts": len(receipts) if isinstance(receipts, list) else 0,
    }


def clean_checkpoint_metadata(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {"identity": binding_identity(value)}
    for key in ("workspace_sha256", "session_sha256"):
        raw = value.get(key)
        if isinstance(raw, str) and 1 <= len(raw) <= 128:
            result[key] = raw
    progress = value.get("progress")
    if isinstance(progress, Mapping):
        result["progress"] = {
            key: progress.get(key) for key in ("facts_digest", "scripts_sha256", "supported_claims", "receipts")
            if isinstance(progress.get(key), str) or _nonnegative_int(progress.get(key))
        }
    return result


def restore_assessment(
    previous_checkpoint: Any,
    restored: Mapping[str, Any],
    current_binding: Mapping[str, Any],
    facts: Mapping[str, Any],
) -> dict[str, Any]:
    previous = previous_checkpoint if isinstance(previous_checkpoint, Mapping) else {}
    old_identity = previous.get("identity") if isinstance(previous.get("identity"), Mapping) else {}
    identity = binding_identity(current_binding)
    mismatches = sorted(
        f"{key}_changed" for key in ("task", "original", "environment", "rules")
        if old_identity and old_identity.get(key) != identity.get(key)
    )
    lost: list[str] = []
    for key in ("workspace_sha256", "session_sha256"):
        previous_value = previous.get(key)
        restored_value = restored.get(key)
        if isinstance(previous_value, str) and isinstance(restored_value, str) and previous_value != restored_value:
            lost.append(key.removesuffix("_sha256"))
    metrics = facts_metrics(facts)
    previous_progress = previous.get("progress") if isinstance(previous.get("progress"), Mapping) else {}
    if previous_progress:
        if (previous_progress.get("facts_digest") and previous_progress.get("facts_digest") != metrics["draft_digest"]):
            lost.append("draft")
        if (previous_progress.get("scripts_sha256")
                and previous_progress.get("scripts_sha256") != metrics["scripts_sha256"]):
            lost.append("scripts")
    return {
        "compared": bool(previous),
        "identity_matches": not mismatches,
        "mismatches": mismatches,
        "lost": sorted(set(lost)),
    }


def _covered_cells(unit: Any) -> int:
    rows = unit.get("rows") if isinstance(unit, Mapping) else None
    if not isinstance(rows, Mapping):
        return 0
    covered = 0
    for intervals in rows.values():
        if not isinstance(intervals, list):
            continue
        for interval in intervals:
            if (isinstance(interval, list) and len(interval) == 2
                    and _nonnegative_int(interval[0]) and _nonnegative_int(interval[1])):
                covered += max(0, int(interval[1]) - int(interval[0]))
    return min(CELLS, covered)


def _valid_receipts(facts: Mapping[str, Any], draft: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    if draft is None or not isinstance(draft.get("facts_digest"), str):
        return []
    digest = draft["facts_digest"]
    raw_scripts = facts.get("scripts")
    scripts: Mapping[str, Any] = raw_scripts if isinstance(raw_scripts, Mapping) else {}
    scripts_sha = scripts.get("sha256") if isinstance(scripts.get("sha256"), str) else None
    script_draft = scripts.get("draft_digest") if isinstance(scripts.get("draft_digest"), str) else None
    raw_receipts = facts.get("receipts")
    rows = [
        dict(row) for row in (raw_receipts if isinstance(raw_receipts, list) else [])
        if isinstance(row, Mapping) and row.get("facts_digest") == digest
        and row.get("rules") == FACT_RULES
    ]
    valid_replays: dict[str, dict[str, Any]] = {}
    for row in rows:
        if row.get("kind") != "replay" or not isinstance(row.get("id"), str):
            continue
        bound = row.get("scripts_sha256")
        if scripts_sha is None or script_draft != digest or bound != scripts_sha:
            continue
        valid_replays[row["id"]] = row
    valid = list(valid_replays.values())
    valid_ids = set(valid_replays)
    raw_program_jobs = draft.get("program_jobs")
    program_jobs = int(raw_program_jobs) if _nonnegative_int(raw_program_jobs) else 0
    for row in rows:
        if row.get("kind") == "review" and isinstance(row.get("id"), str):
            replay_id = row.get("replay_id")
            if program_jobs > 0:
                if not isinstance(replay_id, str) or replay_id not in valid_ids:
                    continue
            elif replay_id is not None and replay_id not in valid_ids:
                continue
            valid.append(row)
        elif row.get("kind") == "accepted" and isinstance(row.get("id"), str):
            valid.append(row)
    return valid


def build_continuity_summary(
    facts: Mapping[str, Any],
    snapshot: Mapping[str, Any],
    timings: Mapping[str, Any],
    closing_estimate: Mapping[str, Any],
) -> dict[str, Any]:
    raw_draft = facts.get("draft")
    draft = dict(raw_draft) if isinstance(raw_draft, Mapping) else None
    valid_receipts = _valid_receipts(facts, draft)
    valid_review_ids = {row["id"] for row in valid_receipts if row.get("kind") == "review"}
    valid_replay_ids = {row["id"] for row in valid_receipts if row.get("kind") == "replay"}

    latest_raw = facts.get("latest_reviewed") if isinstance(facts.get("latest_reviewed"), Mapping) else None
    latest_reviewed: dict[str, Any] | None = None
    if latest_raw is not None:
        latest_reviewed = dict(latest_raw)
        if draft is None or latest_raw.get("facts_digest") != draft.get("facts_digest"):
            latest_reviewed.update(matches_current=False, reason="facts_changed")
        elif latest_raw.get("rules") != FACT_RULES:
            latest_reviewed.update(matches_current=False, reason="rules_changed")
        elif latest_raw.get("review_id") not in valid_review_ids:
            reason = "receipt_invalidated"
            invalidated = facts.get("invalidated_receipts")
            if isinstance(invalidated, list):
                for row in reversed(invalidated):
                    if isinstance(row, Mapping) and row.get("id") == latest_raw.get("review_id") \
                            and isinstance(row.get("reason"), str):
                        reason = str(row["reason"])
                        break
                if reason == "replay_invalidated" and isinstance(latest_raw.get("replay_id"), str):
                    for row in reversed(invalidated):
                        if isinstance(row, Mapping) and row.get("id") == latest_raw.get("replay_id") \
                                and isinstance(row.get("reason"), str):
                            reason = str(row["reason"])
                            break
            latest_reviewed.update(matches_current=False, reason=reason)
        else:
            latest_reviewed.update(matches_current=True, reason=None)

    raw_coverage = facts.get("coverage")
    coverage: Mapping[str, Any] = raw_coverage if isinstance(raw_coverage, Mapping) else {}
    covered_cells = sum((_covered_cells(unit) for unit in coverage.values()), 0)
    coverage_fraction = round(covered_cells / (len(coverage) * CELLS), 4) if coverage else 0.0
    raw_milestones = facts.get("milestones")
    milestones_raw: Mapping[str, Any] = raw_milestones if isinstance(raw_milestones, Mapping) else {}
    milestones = {
        name: len(raw) if isinstance(raw := milestones_raw.get(name), list) else 0
        for name in ("parse", "electrical", "replay")
    }
    raw_coverage_report = facts.get("coverage_report")
    coverage_report = raw_coverage_report if isinstance(raw_coverage_report, Mapping) else None

    invalidated_raw = facts.get("invalidated_receipts")
    invalidated = [
        {
            "kind": row.get("kind"),
            "id": row.get("id"),
            "facts_digest": row.get("facts_digest"),
            "reason": row.get("reason"),
        }
        for row in (invalidated_raw if isinstance(invalidated_raw, list) else [])[-6:]
        if isinstance(row, Mapping)
    ]

    remaining_computations: list[str] = []
    if draft and int(draft.get("program_jobs") or 0) > 0:
        accepted_submit = any(row.get("kind") == "accepted" for row in valid_receipts)
        if not valid_replay_ids and not accepted_submit:
            raw_jobs = draft.get("computations")
            remaining_computations = [item for item in (raw_jobs if isinstance(raw_jobs, list) else [])
                                     if isinstance(item, str)][:8]

    raw_scripts = facts.get("scripts")
    scripts: Mapping[str, Any] = raw_scripts if isinstance(raw_scripts, Mapping) else {}
    return {
        "draft": draft,
        "scripts_sha256": scripts.get("sha256") if isinstance(scripts.get("sha256"), str) else None,
        "checked": {
            "units": len(coverage),
            "covered_fraction": coverage_fraction,
            "milestones": milestones,
            "coverage_report": dict(coverage_report) if coverage_report is not None else None,
        },
        "changes": change_delta(snapshot, snapshot.get("presented")),
        "receipts": valid_receipts,
        "latest_reviewed": latest_reviewed,
        "invalidated": invalidated,
        "remaining_computations": remaining_computations,
        "deliverable": dict(facts["deliverable"]) if isinstance(facts.get("deliverable"), Mapping) else None,
        "remaining": {
            "model_calls": int(snapshot.get("remaining_calls", {}).get("model_calls", 0)),
            "tool_calls": int(snapshot.get("remaining_calls", {}).get("tool_calls", 0)),
            "seconds": float(snapshot.get("remaining_seconds", 0.0)),
        },
        "timings": dict(timings),
        "closing": dict(closing_estimate),
        "checkpoint": snapshot.get("checkpoint") if isinstance(snapshot.get("checkpoint"), Mapping) else None,
        "restore": snapshot.get("restore") if isinstance(snapshot.get("restore"), Mapping) else None,
        "last_experiment": dict(facts["last_experiment"])
        if isinstance(facts.get("last_experiment"), Mapping) else None,
        "last_check": dict(facts["last_check"])
        if isinstance(facts.get("last_check"), Mapping) else None,
    }


def _short(value: Any, length: int = 12) -> str:
    if not isinstance(value, str):
        return "-"
    return value[:length]


def _safe_labels(values: Any, limit: int = 3, max_length: int = 64) -> list[str]:
    if not isinstance(values, list):
        return []
    result = []
    for value in values:
        if isinstance(value, str) and _safe_path(value) is not None:
            result.append(value if len(value) <= max_length else "..." + value[-(max_length - 3):])
    return result[:limit]


def format_continuity_note(continuity: Any, *, max_chars: int = MAX_NOTE_CHARS) -> str:
    """Render a bounded, content-free recovery summary from derived state."""
    if not isinstance(continuity, Mapping):
        return ""
    parts: list[str] = ["【恢复摘要】"]
    draft = continuity.get("draft")
    if isinstance(draft, Mapping):
        scripts = _safe_labels(draft.get("scripts"))
        outputs = _safe_labels(draft.get("outputs"))
        script_text = f"，脚本 {', '.join(scripts)}" if scripts else ""
        output_text = f"，输出 {', '.join(outputs)}" if outputs else ""
        parts.append(f"可用稿 facts.json#{_short(draft.get('facts_digest'))}{script_text}{output_text}。")
    else:
        parts.append("尚无可用事实稿。")

    remaining = continuity.get("remaining")
    if isinstance(remaining, Mapping):
        parts.append(
            f"余时 {float(remaining.get('seconds', 0.0)):.0f} 秒"
            f"（模型 {int(remaining.get('model_calls', 0))}、工具 {int(remaining.get('tool_calls', 0))}）。"
        )

    experiment = continuity.get("last_experiment")
    if isinstance(experiment, Mapping):
        changed_fields = experiment.get("changed_fields")
        labels = [
            f"{row.get('field')}x{int(row.get('count', 0))}"
            for row in (changed_fields if isinstance(changed_fields, list) else [])[:3]
            if isinstance(row, Mapping) and isinstance(row.get("field"), str)
        ]
        if labels:
            parts.append(f"最近试验字段变化 {', '.join(labels)}。")
        eliminated = int(experiment.get("eliminated_candidates", 0) or 0)
        if eliminated:
            parts.append(f"排除候选 {eliminated} 个。")
        dropped = int(experiment.get("dropped_supported", 0) or 0)
        if dropped:
            parts.append(f"减少已支持项 {dropped} 个（不计进展）。")
        experiment_remaining = experiment.get("remaining")
        if isinstance(experiment_remaining, Mapping):
            blocking = int(experiment_remaining.get("blocking", 0) or 0)
            unresolved = int(experiment_remaining.get("unresolved", 0) or 0)
            raw_code_counts = experiment_remaining.get("by_code")
            code_counts = raw_code_counts if isinstance(raw_code_counts, list) else []
            top_codes = [
                f"{row.get('code')}x{int(row.get('count', 0))}"
                for row in code_counts[:2]
                if isinstance(row, Mapping) and isinstance(row.get("code"), str)
            ]
            if blocking or unresolved or top_codes:
                codes_text = f"（{', '.join(top_codes)}）" if top_codes else ""
                parts.append(f"仍有阻断 {blocking}/未决 {unresolved}{codes_text}。")
        if experiment.get("duplicate"):
            parts.append("同稿同失败指纹重复，无新增信息；请主动复查或换用可区分证据。")
        elif experiment.get("new_competing_evidence"):
            parts.append("同稿新增竞争证据，尚未形成有效进展。")
        elif experiment.get("meaningful"):
            parts.append("本次形成有效进展。")

    checked = continuity.get("checked")
    if isinstance(checked, Mapping):
        raw_milestones = checked.get("milestones")
        milestones: Mapping[str, Any] = raw_milestones if isinstance(raw_milestones, Mapping) else {}
        report = checked.get("coverage_report")
        coverage = f"覆盖 {float(checked.get('covered_fraction', 0.0)) * 100:.0f}%"
        if isinstance(report, Mapping):
            coverage += f"，缺 {int(report.get('missing_units', 0))}"
        parts.append(
            f"已查 {int(checked.get('units', 0))} 单元/{coverage}，里程碑 "
            f"{int(milestones.get('parse', 0))}/{int(milestones.get('electrical', 0))}/"
            f"{int(milestones.get('replay', 0))}。"
        )

    receipts = continuity.get("receipts") if isinstance(continuity.get("receipts"), list) else []
    if receipts:
        labels = []
        for row in receipts[:3]:
            if isinstance(row, Mapping):
                labels.append(f"{row.get('kind')}#{_short(row.get('id'))}")
        if labels:
            parts.append(f"有效收据 {', '.join(labels)}。")
    else:
        parts.append("有效收据：无。")

    latest = continuity.get("latest_reviewed")
    if isinstance(latest, Mapping) and latest.get("matches_current") is False:
        parts.append(
            f"最近全站复核 #{_short(latest.get('review_id'))} 不可复用（{latest.get('reason')}）。"
        )
    conflicts = draft.get("blocking_codes") if isinstance(draft, Mapping) else None
    if isinstance(conflicts, list) and conflicts:
        labels = [f"{row.get('code')}x{row.get('count')}" for row in conflicts[:2]
                  if isinstance(row, Mapping) and isinstance(row.get("code"), str)]
        if labels:
            parts.append(f"未解决冲突 {', '.join(labels)}。")
    remaining_jobs = continuity.get("remaining_computations")
    if isinstance(remaining_jobs, list) and remaining_jobs:
        parts.append(f"待复跑 {', '.join(str(item) for item in remaining_jobs[:3])}。")

    restore = continuity.get("restore")
    if isinstance(restore, Mapping):
        if restore.get("identity_matches") is False:
            parts.append(f"恢复比对不一致：{', '.join(restore.get('mismatches') or ['identity'])}。")
        elif restore.get("compared"):
            parts.append("恢复比对：任务/原件/规则/环境一致。")
        lost = restore.get("lost")
        if isinstance(lost, list) and lost:
            parts.append(f"恢复点丢失范围：{', '.join(str(item) for item in lost[:4])}。")

    changes = continuity.get("changes")
    if isinstance(changes, Mapping):
        changed = any([
            changes.get("progress_events"), changes.get("supported_claims"),
            changes.get("draft_changed"), changes.get("scripts_changed"),
        ])
        if changed:
            parts.append(
                f"相对上次 +{int(changes.get('progress_events', 0))}进展/+{int(changes.get('supported_claims', 0))}支持"
                f"{'，稿件变更' if changes.get('draft_changed') else ''}"
                f"{'，脚本变更' if changes.get('scripts_changed') else ''}。"
            )
        elif changes.get("has_baseline"):
            parts.append("相对上次无新增进展。")

    invalidated = continuity.get("invalidated") if isinstance(continuity.get("invalidated"), list) else []
    if invalidated:
        labels = [
            f"{row.get('kind')}#{_short(row.get('id'))}({row.get('reason')})"
            for row in invalidated[-2:] if isinstance(row, Mapping)
        ]
        if labels:
            parts.append(f"已失效 {', '.join(labels)}。")

    text = "".join(parts)
    if len(text) <= max_chars:
        return text
    return text[:max_chars - 3] + "..."
