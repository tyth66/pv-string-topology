"""Task-level dynamic budget, progress feedback, and deadline tracking."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
import json
import math
import threading
from collections.abc import Awaitable, Callable, Mapping
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from time import time
from typing import Any, TypeGuard, TypeVar

from pv_topology.contracts.fact_snapshot import FACT_RULES
from pv_topology.contracts.facts import facts_digest, parse_facts
from pv_topology.workspace.io import read_json, write_json_atomic

from .fact_progress import (
    advance_fact_progress,
    ensure_fact_progress,
    invalidate_facts_evidence,
    observe_scripts as observe_fact_scripts,
)
from .investigation_continuity import (
    MAX_BUDGET_NOTE_CHARS,
    MAX_NOTE_CHARS,
    REVIEWED_FACTS_PATH,
    VALIDATED_FACTS_PATH,
    add_timing_sample,
    build_continuity_summary,
    clean_checkpoint_metadata,
    estimate_closing,
    facts_metrics,
    format_continuity_note,
    normalize_timings,
    restore_assessment,
    summarize_timings,
)
from .settings import AgentSettings


CALL_LEDGER = ContextVar("task_call_ledger", default=None)
STATION_SHARED_BUDGET = ContextVar("station_shared_budget", default=False)
STATION_BUDGET: ContextVar[dict[str, Any] | None] = ContextVar("station_budget_state", default=None)
BUDGET_FILE = "task_budget.json"
STATION_BUDGET_FILE = "station_budget.json"
WORKSPACE_REVISION_FILE = "workspace_revision.json"
SOFT_TARGET_SECONDS = 30 * 60.0
_T = TypeVar("_T")
_TIMEOUT_ERRORS = (
    (TimeoutError,)
    if asyncio.TimeoutError is TimeoutError
    else (TimeoutError, asyncio.TimeoutError)
)


def _utc_iso(timestamp: float | None) -> str | None:
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat()


@contextmanager
def station_shared_budget(root: str | Path | None = None):
    """Use station-wide hard call limits for TaskBudget instances created in this context."""
    state = _station_budget_state(root)
    token = STATION_SHARED_BUDGET.set(True)
    state_token = STATION_BUDGET.set(state)
    try:
        yield
    finally:
        STATION_BUDGET.reset(state_token)
        STATION_SHARED_BUDGET.reset(token)


def _station_budget_state(root: str | Path | None) -> dict[str, Any]:
    base = Path(root).resolve() if root is not None else None
    state: dict[str, Any] = {"root": base, "recovery_round": 0, "limits": None}
    if base is None:
        return state
    path = base / STATION_BUDGET_FILE
    if not path.is_file():
        return state
    data = read_json(path)
    if not isinstance(data, Mapping):
        raise ValueError("station_budget.json must be an object")
    round_no = data.get("recovery_round")
    if isinstance(round_no, bool) or not isinstance(round_no, int) or round_no < 0:
        raise ValueError("station_budget.json recovery_round must be a nonnegative integer")
    limits = data.get("limits")
    clean_limits = None
    if limits is not None:
        if not isinstance(limits, Mapping):
            raise ValueError("station_budget.json limits must be an object")
        clean_limits = {}
        for key in ("model_calls", "tool_calls"):
            value = limits.get(key)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"station_budget.json limits.{key} must be a nonnegative integer")
            clean_limits[key] = value
    state.update(recovery_round=round_no, limits=clean_limits)
    return state


def _save_station_budget_state(state: Mapping[str, Any]) -> None:
    base = state.get("root")
    if base is None:
        return
    write_json_atomic(Path(base) / STATION_BUDGET_FILE, {
        "recovery_round": int(state["recovery_round"]),
        "limits": dict(state["limits"]),
    })


class TaskBudgetExceeded(RuntimeError):
    """The shared task-level model, tool, or wall-clock budget was exhausted."""

    def __init__(
        self,
        reason: str,
        *,
        limit: float | int,
        used: float | int,
        detail: str,
        started_at: float | None = None,
        deadline_at: float | None = None,
    ) -> None:
        self.reason = reason
        self.limit = limit
        self.used = used
        self.detail = detail
        self.started_at = started_at
        self.deadline_at = deadline_at
        super().__init__(detail)

    def problem(self) -> dict[str, Any]:
        if self.reason == "task_timeout":
            return {
                "type": "task_timeout",
                "reason": "deadline_exceeded",
                "timeout_seconds": self.limit,
                "started_at": _utc_iso(self.started_at),
                "deadline_at": _utc_iso(self.deadline_at),
                "detail": self.detail,
            }
        return {
            "type": "budget_exceeded",
            "reason": self.reason,
            "limit": self.limit,
            "used": self.used,
            "detail": self.detail,
        }


def _timeout_exceeded(timeout: float, started_at: float, now: float) -> TaskBudgetExceeded:
    elapsed = max(0.0, now - started_at)
    return TaskBudgetExceeded(
        "task_timeout",
        limit=timeout,
        used=round(elapsed, 3),
        started_at=started_at,
        deadline_at=started_at + timeout,
        detail=f"task timeout reached after {elapsed:.3f}s (limit {timeout:.3f}s)",
    )


def task_timeout(
    settings: AgentSettings,
    *,
    started_at: float | None = None,
    now: float | None = None,
) -> TaskBudgetExceeded | None:
    """Return the shared task timeout error once the deadline has been reached."""
    started = settings.job_started_at if started_at is None else started_at
    if started is None:
        return None
    timeout = float(settings.task_timeout_seconds)
    current = time() if now is None else float(now)
    if timeout <= 0 or max(0.0, current - float(started)) >= timeout:
        return _timeout_exceeded(timeout, float(started), current)
    return None


def _nonnegative_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _finite_number(value: Any) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _bounded_int(value: Any, upper: int) -> int:
    if not _nonnegative_int(value):
        return 0
    return min(value, upper)


def booklet_complexity(booklet: Mapping[str, Any] | None) -> dict[str, int]:
    """Estimate booklet complexity only from discovery metadata already visible to the runtime."""
    if not isinstance(booklet, Mapping):
        return {"score": 1, "units": 0, "references": 0, "signals": 0}
    raw_units = booklet.get("units")
    units = raw_units if isinstance(raw_units, list) else []
    raw_inventory = booklet.get("inventory")
    inventory: Mapping[str, Any] = raw_inventory if isinstance(raw_inventory, Mapping) else {}
    raw_source_ids = inventory.get("source_ids")
    source_ids = raw_source_ids if isinstance(raw_source_ids, list) else []
    references = max(0, len(source_ids) - 1)
    signals = 0
    for unit in units:
        if not isinstance(unit, Mapping):
            continue
        raw_signals = unit.get("signals")
        raw: Mapping[str, Any] = raw_signals if isinstance(raw_signals, Mapping) else {}
        signals += _bounded_int(raw.get("label_count"), 50)
        signals += 2 * _bounded_int(raw.get("access_headings"), 20)
        signals += _bounded_int(raw.get("mppt_tokens"), 20)
        signals += min(10, _bounded_int(raw.get("word_count"), 2000) // 200)
        raster = raw.get("raster_fraction")
        if _finite_number(raster):
            signals += min(4, max(0, round(float(raster) * 4)))
    signal_units = math.ceil(signals / 50) if signals else 0
    score = max(1, len(units) + 2 * references + signal_units)
    return {"score": score, "units": len(units), "references": references, "signals": signals}


def _initial_limits(settings: AgentSettings, complexity: dict[str, int]) -> dict[str, int]:
    model_calls = max(24, 16 + 4 * int(complexity.get("score", 1)))
    tool_calls = max(60, model_calls * 3)
    return {
        "model_calls": max(1, min(settings.max_model_calls, model_calls)),
        "tool_calls": max(1, min(settings.max_tool_calls, tool_calls)),
    }


def _counter_pair(value: Any, label: str) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping")
    result: dict[str, int] = {}
    for key in ("model_calls", "tool_calls"):
        item = value.get(key)
        if not _nonnegative_int(item):
            raise ValueError(f"{label}.{key} must be a nonnegative integer")
        result[key] = item
    return result


def workspace_revisions(root: Path) -> tuple[int, int]:
    path = root / WORKSPACE_REVISION_FILE
    if not path.is_file():
        return 0, 0
    data = read_json(path)
    revision = data.get("revision") if isinstance(data, dict) else None
    if not _nonnegative_int(revision):
        raise ValueError("workspace_revision.json must contain a nonnegative integer revision")
    effective = data.get("effective_revision", revision)
    if not _nonnegative_int(effective) or effective > revision:
        raise ValueError(
            "workspace_revision.json effective_revision must be a nonnegative integer no greater than revision"
        )
    return revision, effective


def _tool_payload(result: Any) -> dict[str, Any] | None:
    if getattr(result, "status", None) == "error":
        return None
    content = getattr(result, "content", result)
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            if isinstance(item, Mapping) and item.get("type") == "text" and isinstance(item.get("text"), str):
                parts.append(item["text"])
            elif isinstance(item, str):
                parts.append(item)
        content = "\n".join(parts)
    if not isinstance(content, str):
        return None
    try:
        payload = json.loads(content)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict) or "error" in payload:
        return None
    return payload


def _is_digest(value: Any) -> TypeGuard[str]:
    return (
        isinstance(value, str) and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


class TaskBudget:
    """Persistent task-level budget shared by the lead and all subagents."""

    def __init__(
        self,
        root: Path,
        settings: AgentSettings,
        booklet: Mapping[str, Any] | None = None,
        *,
        clock: Callable[[], float] | None = None,
        shared_hard_limits: bool | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.path = self.root / BUDGET_FILE
        self.settings = settings
        self._clock = clock or time
        self._lock = threading.RLock()
        self._shared_hard_limits = (
            bool(STATION_SHARED_BUDGET.get()) if shared_hard_limits is None else bool(shared_hard_limits)
        )
        self._fresh = not self.path.is_file()
        self._state = self._load_or_create(booklet)
        self._state["facts"] = ensure_fact_progress(self._state.get("facts"))
        self._normalize_aux_state()
        self._pending_recovery: dict[str, bytes] = {}
        self._ledger = CALL_LEDGER.get()
        if self._ledger is not None:
            roles = self._ledger(self._state["role_calls"])
            self._state["role_calls"] = roles
            self._state["used"] = {k: sum(r[k] for r in roles.values()) for k in self._state["used"]}
        self._apply_recovery_budget()
        self._save_locked()

    def _now(self) -> float:
        return float(self._clock())

    def _load_or_create(self, booklet: Mapping[str, Any] | None) -> dict[str, Any]:
        now = self._now()
        if not self._fresh:
            state = self._load_state()
            job_started_at = self.settings.job_started_at
            if job_started_at is not None:
                state["started_at"] = min(state["started_at"], float(job_started_at))
            if self._shared_hard_limits or state.get("shared_hard_limits") is True:
                self._shared_hard_limits = True
                hard_limits = {
                    "model_calls": self.settings.max_model_calls,
                    "tool_calls": self.settings.max_tool_calls,
                }
                state["shared_hard_limits"] = True
                if int(state.get("recovery_round", 0)) <= 0:
                    state["initial_limits"] = dict(hard_limits)
                    state["limits"] = dict(hard_limits)
            else:
                for key, hard_limit in (
                    ("model_calls", self.settings.max_model_calls),
                    ("tool_calls", self.settings.max_tool_calls),
                ):
                    state["initial_limits"][key] = max(1, min(state["initial_limits"][key], hard_limit))
                    if int(state.get("recovery_round", 0)) <= 0:
                        state["limits"][key] = max(1, min(state["limits"][key], hard_limit))
            return state

        complexity = booklet_complexity(booklet)
        if self._shared_hard_limits:
            limits = {
                "model_calls": self.settings.max_model_calls,
                "tool_calls": self.settings.max_tool_calls,
            }
        else:
            limits = _initial_limits(self.settings, complexity)
        started_at = float(self.settings.job_started_at) if self.settings.job_started_at is not None else now
        workspace_revision, effective_revision = workspace_revisions(self.root)
        state = {
            "schema_version": 1,
            "started_at": started_at,
            "complexity": complexity,
            "initial_limits": dict(limits),
            "limits": dict(limits),
            "used": {"model_calls": 0, "tool_calls": 0},
            "role_calls": {
                "lead": {"model_calls": 0, "tool_calls": 0},
                "subagent": {"model_calls": 0, "tool_calls": 0},
            },
            "workspace_revision": workspace_revision,
            "effective_revision": effective_revision,
            "progress_events": 0,
            "no_progress_turns": 0,
            "turn_progress": False,
            "last_progress_at": started_at,
            "expected_string_count": None,
            "string_count_revision": 0,
            "string_count_changes": 0,
            "budget_adjustments": 0,
            "recovery_round": 0,
            "timings": normalize_timings({}),
            "presented": {},
            "checkpoint": None,
            "restore": None,
        }
        if self._shared_hard_limits:
            state["shared_hard_limits"] = True
        return state

    def _load_state(self) -> dict[str, Any]:
        data = read_json(self.path)
        if not isinstance(data, dict) or data.get("schema_version") != 1:
            raise ValueError("task_budget.json has an unsupported schema")
        started_at = data.get("started_at")
        if not _finite_number(started_at) or float(started_at) < 0:
            raise ValueError("task_budget.json started_at must be a nonnegative Unix timestamp")
        complexity = data.get("complexity")
        if not isinstance(complexity, Mapping) or not _nonnegative_int(complexity.get("score")):
            raise ValueError("task_budget.json complexity is invalid")
        clean_complexity = {
            "score": int(complexity["score"]),
            "units": int(complexity.get("units", 0)),
            "references": int(complexity.get("references", 0)),
            "signals": int(complexity.get("signals", 0)),
        }
        if any(not _nonnegative_int(clean_complexity[key]) for key in clean_complexity):
            raise ValueError("task_budget.json complexity counters are invalid")
        initial_limits = _counter_pair(data.get("initial_limits"), "initial_limits")
        limits = _counter_pair(data.get("limits"), "limits")
        used = _counter_pair(data.get("used"), "used")
        role_calls_raw = data.get("role_calls")
        if not isinstance(role_calls_raw, Mapping):
            raise ValueError("task_budget.json role_calls must be a mapping")
        role_calls = {
            role: _counter_pair(role_calls_raw.get(role, {}), f"role_calls.{role}")
            for role in ("lead", "subagent")
        }
        for key in (
            "workspace_revision",
            "progress_events",
            "no_progress_turns",
            "string_count_revision",
            "string_count_changes",
            "budget_adjustments",
            "recovery_round",
        ):
            if key == "recovery_round" and key not in data:
                data[key] = 0
            if not _nonnegative_int(data.get(key)):
                raise ValueError(f"task_budget.json {key} must be a nonnegative integer")
        effective_revision = data.get("effective_revision", data["workspace_revision"])
        if not _nonnegative_int(effective_revision):
            raise ValueError("task_budget.json effective_revision must be a nonnegative integer")
        last_progress_at = data.get("last_progress_at")
        if not _finite_number(last_progress_at) or float(last_progress_at) < 0:
            raise ValueError("task_budget.json last_progress_at must be a Unix timestamp")
        if not isinstance(data.get("turn_progress"), bool):
            raise ValueError("task_budget.json turn_progress must be a boolean")
        shared_hard_limits = data.get("shared_hard_limits", False)
        if not isinstance(shared_hard_limits, bool):
            raise ValueError("task_budget.json shared_hard_limits must be a boolean")
        expected_count = data.get("expected_string_count")
        if expected_count is not None and not _nonnegative_int(expected_count):
            raise ValueError("task_budget.json expected_string_count is invalid")

        clean = dict(data)
        clean.update({
            "started_at": float(started_at),
            "complexity": clean_complexity,
            "initial_limits": initial_limits,
            "limits": limits,
            "used": used,
            "role_calls": role_calls,
            "effective_revision": effective_revision,
            "last_progress_at": float(last_progress_at),
        })
        return clean

    def _normalize_aux_state(self) -> None:
        self._state["timings"] = normalize_timings(self._state.get("timings"))
        checkpoint = self._state.get("checkpoint")
        if isinstance(checkpoint, Mapping):
            clean_checkpoint: dict[str, Any] = {}
            identity = checkpoint.get("identity")
            if isinstance(identity, Mapping):
                clean_checkpoint["identity"] = {
                    str(key): str(value) for key, value in identity.items()
                    if isinstance(key, str) and isinstance(value, str)
                }
            for key in ("workspace_sha256", "session_sha256"):
                value = checkpoint.get(key)
                if isinstance(value, str) and 1 <= len(value) <= 128:
                    clean_checkpoint[key] = value
            progress = checkpoint.get("progress")
            if isinstance(progress, Mapping):
                clean_progress = {
                    key: progress[key] for key in ("facts_digest", "scripts_sha256")
                    if isinstance(progress.get(key), str)
                }
                for key in ("supported_claims", "receipts"):
                    if _nonnegative_int(progress.get(key)):
                        clean_progress[key] = int(progress[key])
                clean_checkpoint["progress"] = clean_progress
            self._state["checkpoint"] = clean_checkpoint or None
        else:
            self._state["checkpoint"] = None
        restore = self._state.get("restore")
        if isinstance(restore, Mapping):
            mismatches = restore.get("mismatches")
            lost = restore.get("lost")
            self._state["restore"] = {
                "compared": restore.get("compared") is True,
                "identity_matches": restore.get("identity_matches") is not False,
                "mismatches": [item for item in mismatches if isinstance(item, str)][:8]
                if isinstance(mismatches, list) else [],
                "lost": [item for item in lost if isinstance(item, str)][:8]
                if isinstance(lost, list) else [],
            }
        else:
            self._state["restore"] = None
        presented = self._state.get("presented")
        clean_presented: dict[str, Any] = {}
        if isinstance(presented, Mapping):
            for key in ("progress_events", "supported_claims", "workspace_revision"):
                if _nonnegative_int(presented.get(key)):
                    clean_presented[key] = int(presented[key])
            for key in ("draft_digest", "scripts_sha256"):
                if isinstance(presented.get(key), str):
                    clean_presented[key] = presented[key]
        self._state["presented"] = clean_presented

    def _save_locked(self) -> None:
        write_json_atomic(self.path, self._state)

    def _apply_recovery_budget(self) -> None:
        """Grant one bounded budget window when a new recovery round starts."""
        round_no = int(getattr(self.settings, "recovery_round", 0) or 0)
        if round_no <= 0:
            return
        if self._shared_hard_limits:
            self._apply_shared_recovery_budget(round_no)
            return
        previous = int(self._state.get("recovery_round", 0))
        if round_no <= previous:
            return
        with self._lock:
            self._state["recovery_round"] = round_no
            started_at = self.settings.job_started_at
            self._state["started_at"] = float(started_at) if started_at is not None else self._now()
            self._state["last_progress_at"] = self._state["started_at"]
            for key in ("model_calls", "tool_calls"):
                base = max(1, int(self._state["initial_limits"][key]))
                used = (self.settings._recovery_start_calls or self._state["used"])[key]
                ceiling = self._round_ceiling(key, round_no)
                self._state["limits"][key] = min(ceiling, max(int(self._state["limits"][key]), used + base))
            self._save_locked()

    def _round_ceiling(self, key: str, round_no: int) -> int:
        maximum = self.settings.max_model_calls if key == "model_calls" else self.settings.max_tool_calls
        return maximum + round_no * self._state["initial_limits"][key]

    def _apply_shared_recovery_budget(self, round_no: int) -> None:
        state: dict[str, Any] = STATION_BUDGET.get() or {
            "root": None, "recovery_round": 0, "limits": None,
        }
        shared_round = int(state.get("recovery_round") or 0)
        raw_limits = state.get("limits")
        shared_limits: dict[str, int] | None = (
            {key: int(raw_limits[key]) for key in ("model_calls", "tool_calls")}
            if isinstance(raw_limits, Mapping) else None
        )
        if round_no < shared_round:
            return
        if round_no > shared_round or shared_limits is None:
            with self._lock:
                used = self.settings._recovery_start_calls or self._state["used"]
                base = self._state["initial_limits"]
                shared_limits = {
                    key: min(self._round_ceiling(key, round_no), int(used[key]) + max(1, int(base[key])))
                    for key in ("model_calls", "tool_calls")
                }
            state["recovery_round"] = round_no
            state["limits"] = dict(shared_limits)
            _save_station_budget_state(state)
        with self._lock:
            self._state["recovery_round"] = max(int(self._state.get("recovery_round", 0)), round_no)
            started_at = self.settings.job_started_at
            self._state["started_at"] = float(started_at) if started_at is not None else self._now()
            self._state["last_progress_at"] = self._state["started_at"]
            for key in ("model_calls", "tool_calls"):
                self._state["limits"][key] = max(
                    int(self._state["limits"][key]), int(shared_limits[key])
                )
            self._save_locked()

    def configure_booklet(self, booklet: Mapping[str, Any] | None) -> None:
        """Apply the discovery-based initial allocation before any calls are consumed."""
        with self._lock:
            if not self._fresh or any(self._state["used"].values()):
                return
            complexity = booklet_complexity(booklet)
            self._state["complexity"] = complexity
            if not self._shared_hard_limits:
                limits = _initial_limits(self.settings, complexity)
                self._state["initial_limits"] = dict(limits)
                self._state["limits"] = dict(limits)
            self._save_locked()

    def _current_markers(self) -> dict[str, Any]:
        metrics = facts_metrics(self._state["facts"])
        return {
            "progress_events": self._state["progress_events"],
            "supported_claims": metrics["supported_claims"],
            "workspace_revision": self._state["workspace_revision"],
            "draft_digest": metrics["draft_digest"],
            "scripts_sha256": metrics["scripts_sha256"],
        }

    def record_timing(self, kind: str, seconds: float) -> None:
        with self._lock:
            self._state["timings"] = add_timing_sample(self._state.get("timings"), kind, seconds)
            self._save_locked()

    def recovery_updates(self) -> dict[str, bytes]:
        with self._lock:
            return dict(self._pending_recovery)

    def acknowledge_recovery(self, saved: Mapping[str, bytes]) -> None:
        with self._lock:
            for path, content in saved.items():
                if self._pending_recovery.get(path) == content:
                    del self._pending_recovery[path]

    def observe_scripts(self, files: Mapping[str, str]) -> dict[str, Any]:
        with self._lock:
            outcome = observe_fact_scripts(self._state["facts"], files)
            if outcome["changed"]:
                self._save_locked()
            return outcome

    def record_checkpoint(
        self,
        metadata: Mapping[str, Any],
        *,
        binding: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        combined = {**(binding or {}), **metadata}
        clean = clean_checkpoint_metadata(combined)
        if clean is None:
            raise ValueError("Checkpoint metadata must be a mapping")
        with self._lock:
            progress = facts_metrics(self._state["facts"])
            clean["progress"] = {
                "facts_digest": progress["draft_digest"],
                "scripts_sha256": progress["scripts_sha256"],
                "supported_claims": progress["supported_claims"],
                "receipts": progress["receipts"],
            }
            self._state["checkpoint"] = clean
            self._save_locked()
            return clean

    def observe_restore(
        self,
        restored: Mapping[str, Any],
        binding: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self._lock:
            assessment = restore_assessment(
                self._state.get("checkpoint"), restored, binding, self._state["facts"]
            )
            if not assessment["identity_matches"]:
                reason = assessment["mismatches"][0] if assessment["mismatches"] else "identity_mismatch"
                clear_draft = any(item in assessment["mismatches"] for item in ("task_changed", "original_changed"))
                invalidate_facts_evidence(self._state["facts"], reason, clear_draft=clear_draft)
            elif "workspace" in assessment["lost"]:
                invalidate_facts_evidence(self._state["facts"], "workspace_changed")
            self._state["restore"] = assessment
            self._save_locked()
            return assessment

    def remaining_seconds(self) -> float:
        with self._lock:
            timeout = float(self.settings.task_timeout_seconds)
            return max(0.0, timeout - max(0.0, self._now() - self._state["started_at"]))

    def ensure_open(self) -> None:
        with self._lock:
            self._ensure_open_locked(self._now())

    async def run_until_deadline(self, operation: Callable[[], Awaitable[_T]]) -> _T:
        """Wait for one async operation while enforcing the shared wall-clock deadline."""
        remaining = self.remaining_seconds()
        if remaining <= 0:
            with self._lock:
                raise self._timeout_exceeded_locked(self._now())
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            result = await asyncio.wait_for(operation(), timeout=remaining)
        except _TIMEOUT_ERRORS as exc:
            if loop.time() - started >= remaining - 1e-6:
                with self._lock:
                    raise self._timeout_exceeded_locked(self._now()) from exc
            raise
        with self._lock:
            self._ensure_open_locked(self._now())
        return result

    def snapshot(self, agent_role: str = "lead") -> dict[str, Any]:
        with self._lock:
            return self._snapshot_locked(self._now(), agent_role)

    def begin_model_call(self, agent_role: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        with self._lock:
            now = self._now()
            self._ensure_open_locked(now)
            events = self._observe_progress_locked(now)
            self._count_turn_locked()
            self._reserve_locked("model_calls", agent_role)
            state = self._snapshot_locked(now, agent_role)
            self._state["presented"] = self._current_markers()
            self._save_locked()
            return state, events

    def reserve_tool_call(self, agent_role: str) -> list[dict[str, Any]]:
        with self._lock:
            now = self._now()
            self._ensure_open_locked(now)
            events = self._observe_progress_locked(now)
            self._reserve_locked("tool_calls", agent_role)
            self._save_locked()
            return events

    def after_tool_call(
        self,
        agent_role: str,
        tool_name: str,
        result: Any,
    ) -> list[dict[str, Any]]:
        with self._lock:
            now = self._now()
            progress_before = self._state["progress_events"]
            events = self._observe_progress_locked(now)
            payload = _tool_payload(result) if tool_name == "record_string_count" else None
            changed = bool(events) or self._state["progress_events"] != progress_before
            if agent_role == "lead" and tool_name == "drawing_facts" and isinstance(result, Mapping):
                outcome = advance_fact_progress(self._state["facts"], result)
                changed |= outcome["changed"]
                for event in outcome["events"]:
                    events.append(event)
                    if event["event"] == "verified_progress":
                        adjustment = self._note_progress_locked(now)
                        if adjustment:
                            events.append(adjustment)
                self._stage_recovery_locked(result)
            if payload is not None:
                count = payload.get("count")
                revision = payload.get("revision")
                if _nonnegative_int(count) and _nonnegative_int(revision) and revision > 0:
                    previous_revision = self._state["string_count_revision"]
                    self._state["expected_string_count"] = count
                    self._state["string_count_revision"] = revision
                    changed_flag = payload.get("changed") is True
                    if changed_flag:
                        self._state["string_count_changes"] += 1
                    if revision > previous_revision:
                        if self._state["progress_events"] == progress_before:
                            adjustment = self._note_progress_locked(now)
                            if adjustment is not None:
                                events.append(adjustment)
                        events.append({
                            "event": "expected_string_count_revision",
                            "count": count,
                            "revision": revision,
                            "changed": changed_flag,
                        })
                        changed = True
            if changed:
                self._save_locked()
            return events

    def _stage_recovery_locked(self, payload: Mapping[str, Any]) -> None:
        action = payload.get("action")
        if action not in {"validate", "review"}:
            return
        if payload.get("error") or payload.get("fragment"):
            return
        if payload.get("scope") not in (None, "station") or payload.get("rules") != FACT_RULES:
            return
        checked = payload.get("checked")
        if not isinstance(checked, list) or "contract" not in checked:
            return
        declared = payload.get("facts_digest")
        if not _is_digest(declared):
            return
        raw = payload.get("raw")
        if isinstance(raw, str):
            content = raw.encode("utf-8")
        elif isinstance(raw, (bytes, bytearray)):
            content = bytes(raw)
        else:
            return
        if not content:
            return
        try:
            parsed = parse_facts(content)
        except (TypeError, ValueError):
            return
        if facts_digest(parsed) != declared:
            return
        if action == "review":
            review_id = payload.get("review_id")
            issues = payload.get("issues")
            if (
                not _is_digest(review_id)
                or "source_review" not in checked
                or not isinstance(issues, list)
                or any(isinstance(issue, Mapping) and issue.get("severity") == "blocking" for issue in issues)
            ):
                return
            self._pending_recovery[VALIDATED_FACTS_PATH] = content
            self._pending_recovery[REVIEWED_FACTS_PATH] = content
            return
        self._pending_recovery[VALIDATED_FACTS_PATH] = content

    def request_resources(self, *, model_calls: int, tool_calls: int, progress: str, remaining: str,
                          purpose: str, artifacts=()) -> dict[str, Any]:
        """One bounded exploration window, then at most one window per new verified state."""
        if (not all(_nonnegative_int(n) for n in (model_calls, tool_calls)) or not (model_calls or tool_calls)
                or not all(isinstance(t, str) and t.strip() for t in (progress, remaining, purpose))
                or not isinstance(artifacts, (list, tuple))
                or any(not isinstance(t, str) or not t.strip() for t in artifacts)):
            raise ValueError("Expected a positive request, progress, remaining work and purpose")
        with self._lock:
            now = self._now()
            snapshot = self._snapshot_locked(now, "lead")
            marker = snapshot["progress_events"]
            requested = dict(model_calls=model_calls, tool_calls=tool_calls)
            granted = dict(model_calls=0, tool_calls=0)
            if not snapshot["remaining_seconds"]:
                reason = "deadline"
            elif self._state.get("last_request_progress") == marker:
                reason = "no_new_progress"
            else:
                reason = "verified_progress" if marker else "exploration"
                for key, count in requested.items():
                    headroom = max(0, snapshot["hard_limits"][key] - snapshot["limits"][key])
                    window = math.ceil(self._state["initial_limits"][key] / 4)
                    granted[key] = min(count, window, headroom)
                if any(granted.values()):
                    self._state["last_request_progress"] = marker
                    self._state["budget_adjustments"] += 1
                    for key, amount in granted.items():
                        self._state["limits"][key] += amount
                    self._save_locked()
                else:
                    reason = "hard_limit"
            current = self._snapshot_locked(now, "lead")
            return dict(reason=reason, granted=granted, remaining=current["remaining_calls"],
                        sequence=current["budget_adjustments"], hard_limits=current["hard_limits"],
                        remaining_seconds=current["remaining_seconds"], closing=current["closing"],
                        timings=current["timings"], closing_estimate=current["closing_estimate"])

    def _observe_progress_locked(self, now: float) -> list[dict[str, Any]]:
        revision, effective = workspace_revisions(self.root)
        if revision > self._state["workspace_revision"]:
            self._state["workspace_revision"] = revision
        if effective <= self._state["effective_revision"]:
            return []
        self._state["effective_revision"] = effective
        event = self._note_progress_locked(now)
        return [event] if event is not None else []

    def _count_turn_locked(self) -> None:
        if self._state["used"]["model_calls"] > 0:
            if self._state["turn_progress"]:
                self._state["no_progress_turns"] = 0
            else:
                self._state["no_progress_turns"] += 1
        self._state["turn_progress"] = False

    def _note_progress_locked(self, now: float) -> dict[str, Any] | None:
        self._state["progress_events"] += 1
        self._state["no_progress_turns"] = 0
        self._state["last_progress_at"] = now
        self._state["turn_progress"] = True
        if self._state["progress_events"] % 3:
            return None
        initial = self._state["initial_limits"]
        old_limits = self._state["limits"]
        new_model = min(
            max(self.settings.max_model_calls, old_limits["model_calls"]),
            old_limits["model_calls"] + max(4, math.ceil(initial["model_calls"] * 0.25)),
        )
        new_tool = min(
            max(self.settings.max_tool_calls, old_limits["tool_calls"]),
            old_limits["tool_calls"] + max(12, math.ceil(initial["tool_calls"] * 0.25)),
        )
        if new_model == old_limits["model_calls"] and new_tool == old_limits["tool_calls"]:
            return None
        self._state["limits"] = {"model_calls": new_model, "tool_calls": new_tool}
        self._state["budget_adjustments"] += 1
        return {
            "event": "budget_adjusted",
            "model_calls_limit": new_model,
            "tool_calls_limit": new_tool,
        }

    def _ensure_open_locked(self, now: float) -> None:
        timeout = float(self.settings.task_timeout_seconds)
        elapsed = max(0.0, now - self._state["started_at"])
        if timeout <= 0 or elapsed >= timeout:
            raise self._timeout_exceeded_locked(now)

    def _timeout_exceeded_locked(self, now: float) -> TaskBudgetExceeded:
        timeout = float(self.settings.task_timeout_seconds)
        started_at = float(self._state["started_at"])
        return _timeout_exceeded(timeout, started_at, now)

    def _reserve_locked(self, counter: str, agent_role: str) -> None:
        used = self._state["used"][counter]
        limit = self._state["limits"][counter]
        if used + 1 > limit:
            reason = "model_call_limit" if counter == "model_calls" else "tool_call_limit"
            label = "model" if counter == "model_calls" else "tool"
            raise TaskBudgetExceeded(
                reason,
                limit=limit,
                used=used,
                detail=f"shared task {label} call budget exhausted ({used}/{limit})",
            )
        bucket = "lead" if agent_role == "lead" else "subagent"
        if self._ledger is not None:
            roles = self._ledger(self._state["role_calls"], role=bucket, counter=counter)
            self._state["role_calls"] = roles
            self._state["used"] = {
                key: sum(row[key] for row in roles.values())
                for key in self._state["used"]
            }
        else:
            self._state["used"][counter] = used + 1
            self._state["role_calls"][bucket][counter] += 1

    def _snapshot_locked(self, now: float, agent_role: str) -> dict[str, Any]:
        timeout = float(self.settings.task_timeout_seconds)
        elapsed = max(0.0, now - self._state["started_at"])
        limits = self._state["limits"]
        used = self._state["used"]
        remaining_seconds = round(max(0.0, timeout - elapsed), 3)
        remaining_calls = {
            "model_calls": max(0, limits["model_calls"] - used["model_calls"]),
            "tool_calls": max(0, limits["tool_calls"] - used["tool_calls"]),
        }
        timings = summarize_timings(self._state.get("timings"))
        closing = self._state["facts"]["deliverable"]
        closing_estimate = estimate_closing(closing, self._state.get("timings"))
        steps = closing_estimate.get("steps") if isinstance(closing_estimate.get("steps"), list) else []
        reserve = closing_estimate["reserve"]
        closing_estimate["remaining_seconds"] = remaining_seconds
        closing_estimate["fits"] = (
            None if closing_estimate.get("seconds") is None or not steps
            else float(closing_estimate["seconds"]) <= remaining_seconds
        )
        closing_estimate["calls_fit"] = (
            None if not steps
            else all(remaining_calls[key] >= reserve[key] for key in remaining_calls)
        )
        review_submit = closing_estimate.get("review_submit")
        if isinstance(review_submit, dict):
            review_steps = review_submit.get("steps") if isinstance(review_submit.get("steps"), list) else []
            reserve_value = review_submit.get("reserve")
            review_reserve: Mapping[str, Any] = reserve_value if isinstance(reserve_value, Mapping) else {}
            review_submit["remaining_seconds"] = remaining_seconds
            review_submit["fits"] = (
                None if review_submit.get("seconds") is None or not review_steps
                else float(review_submit["seconds"]) <= remaining_seconds
            )
            review_submit["calls_fit"] = (
                None if not review_steps
                else all(remaining_calls[key] >= review_reserve.get(key, 0) for key in remaining_calls)
            )
        checkpoint = self._state.get("checkpoint")
        restore = self._state.get("restore")
        core = {
            "started_at": self._state["started_at"],
            "deadline_at": self._state["started_at"] + timeout,
            "elapsed_seconds": round(elapsed, 3),
            "timeout_seconds": timeout,
            "remaining_seconds": remaining_seconds,
            "soft_target_seconds": SOFT_TARGET_SECONDS,
            "soft_target_exceeded": elapsed >= SOFT_TARGET_SECONDS,
            "complexity": dict(self._state["complexity"]),
            "initial_limits": dict(self._state["initial_limits"]),
            "closing": dict(closing) if isinstance(closing, Mapping) else None,
            "closing_estimate": closing_estimate,
            "timings": timings,
            "limits": dict(limits),
            "hard_limits": {
                "model_calls": self.settings.max_model_calls,
                "tool_calls": self.settings.max_tool_calls,
            },
            "used": dict(used),
            "remaining_calls": remaining_calls,
            "role_calls": {
                "lead": dict(self._state["role_calls"]["lead"]),
                "subagent": dict(self._state["role_calls"]["subagent"]),
            },
            "agent_role": agent_role,
            "progress_events": self._state["progress_events"],
            "no_progress_turns": self._state["no_progress_turns"],
            "seconds_since_progress": round(max(0.0, now - self._state["last_progress_at"]), 3),
            "expected_string_count": self._state["expected_string_count"],
            "string_count_revision": self._state["string_count_revision"],
            "string_count_changes": self._state["string_count_changes"],
            "budget_adjustments": self._state["budget_adjustments"],
            "checkpoint": dict(checkpoint) if isinstance(checkpoint, Mapping) else None,
            "restore": dict(restore) if isinstance(restore, Mapping) else None,
            "presented": dict(self._state.get("presented") or {}),
        }
        core["continuity"] = build_continuity_summary(
            self._state["facts"], core, timings, closing_estimate
        )
        snapshot = dict(core)
        snapshot.pop("presented", None)
        return snapshot


def format_budget_note(snapshot: Mapping[str, Any]) -> str:
    """Render the compact budget and progress feedback shown to the lead agent."""
    used = snapshot["used"]
    limits = snapshot["limits"]
    remaining = snapshot["remaining_calls"]
    expected = snapshot.get("expected_string_count")
    if _nonnegative_int(expected):
        expected_text = f"已记录预期组串数 {expected}（修订 {snapshot['string_count_revision']}）"
    else:
        expected_text = "尚未记录预期组串数"
    soft_status = "已超过" if snapshot["soft_target_exceeded"] else "未超过"
    note = (
        "【任务预算与进展】"
        f"模型调用 {used['model_calls']}/{limits['model_calls']}（余 {remaining['model_calls']}），"
        f"工具调用 {used['tool_calls']}/{limits['tool_calls']}（余 {remaining['tool_calls']}）；"
        f"已运行 {snapshot['elapsed_seconds']:.0f} 秒，硬截止余时 {snapshot['remaining_seconds']:.0f} 秒，"
        f"30 分钟软目标{soft_status}；连续无进展回合 {snapshot['no_progress_turns']}，"
        f"距上次有效进展 {snapshot['seconds_since_progress']:.0f} 秒；{expected_text}。"
        "请结合余量、无进展反馈和当前预期数量，自主决定并行调查、调整策略或收敛交付；"
        "超过软目标后优先收敛，接近硬截止时完成关键核查并申请已具备条件的交付。"
    )
    raw_timings = snapshot.get("timings")
    timings: Mapping[str, Any] = raw_timings if isinstance(raw_timings, Mapping) else {}
    total_samples = sum(
        int(row.get("samples", 0)) for row in timings.values()
        if isinstance(row, Mapping) and _nonnegative_int(row.get("samples"))
    )
    labels = {
        "model_call": "模型调用",
        "tool_call": "工具调用",
        "facts_replay": "事实复跑",
        "facts_review": "原图复核",
        "facts_submit": "提交验收",
        "checkpoint": "检查点",
        "restore": "恢复",
    }
    measured: list[str] = []
    if total_samples:
        for kind, label in labels.items():
            row = timings.get(kind)
            if not isinstance(row, Mapping) or not row.get("samples"):
                continue
            average = row.get("average_seconds")
            if _finite_number(average):
                measured.append(f"{label}均{float(average):.1f}s/{int(row['samples'])}次")
        note += "近期实测耗时：" + "，".join(measured) + "。"
    else:
        note += "近期实测耗时未知。"
    raw_closing = snapshot.get("closing")
    if isinstance(raw_closing, Mapping):
        closing = raw_closing
        reserve = closing["reserve"]
        estimate = snapshot.get("closing_estimate")
        estimate = estimate if isinstance(estimate, Mapping) else {}
        steps = [item for item in closing.get("steps", []) if isinstance(item, str)]
        prefix = "当前稿收尾："
        note += (
            f"{prefix}{'→'.join(steps) if steps else '已完成'}；"
            f"预留模型 {reserve['model_calls']} 次、工具 {reserve['tool_calls']} 次。"
        )
        seconds = estimate.get("seconds")
        if _finite_number(seconds):
            note += f"按近期实测估算收尾约 {float(seconds):.1f} 秒。"
        elif total_samples:
            missing_label_map = {
                "model_call": "模型调用",
                "tool_call": "普通工具调用",
                "facts_replay": "事实复跑",
                "facts_review": "原图复核",
                "facts_submit": "提交验收",
            }
            missing = estimate.get("missing")
            missing_labels = [
                missing_label_map.get(str(item), str(item)) for item in missing
            ] if isinstance(missing, list) else []
            known = estimate.get("known_seconds")
            known_steps = estimate.get("known_steps")
            details: list[str] = []
            if missing_labels:
                details.append("缺" + "/".join(missing_labels) + "样本")
            if _finite_number(known) and isinstance(known_steps, list) and known_steps:
                details.append(f"已知 {'→'.join(str(item) for item in known_steps)} 约 {float(known):.1f} 秒")
            note += "收尾估算未知" + (f"（{'；'.join(details)}）" if details else "") + "。"
        else:
            note += "收尾估算未知。"
        if estimate.get("fits") is False or estimate.get("calls_fit") is False:
            note += (
                "余量不足：先保存检查点并保留最近可用稿、有效收据和脚本，停止扩面；"
                "按余时选择回滚/覆盖收尾，或仅申请硬上限内的调用预留。"
            )
        elif estimate.get("fits") is True and estimate.get("calls_fit") is True:
            note += "余量足够按序收尾。"
        elif any(remaining[k] <= n for k, n in reserve.items()):
            note += "已进入收尾预留，仍可修复或提交。"
        review_submit = estimate.get("review_submit")
        if isinstance(review_submit, Mapping):
            review_steps = [item for item in review_submit.get("steps", []) if isinstance(item, str)]
            if review_steps:
                if review_submit.get("fits") is False or review_submit.get("calls_fit") is False:
                    note += "复核+提交余量不足，优先保留可验收稿、收据和检查点。"
                elif review_submit.get("fits") is True and review_submit.get("calls_fit") is True:
                    review_seconds = review_submit.get("seconds")
                    seconds_text = (
                        f"（约 {float(review_seconds):.1f} 秒）"
                        if _finite_number(review_seconds) else ""
                    )
                    note += f"复核+提交余量足够{seconds_text}。"
                else:
                    review_seconds = review_submit.get("seconds")
                    if _finite_number(review_seconds):
                        note += f"复核+提交余量未知（按近期实测约 {float(review_seconds):.1f} 秒）。"
                    else:
                        missing = review_submit.get("missing")
                        missing_text = "/".join(str(item) for item in missing) if isinstance(missing, list) else ""
                        note += "复核+提交余量未知" + (f"（缺 {missing_text} 样本）" if missing_text else "") + "。"
            elif closing.get("accepted") is True:
                note += "复核+提交已完成。"
    if any(limits[k] < snapshot["hard_limits"][k] for k in limits):
        note += "可用 request_resources 在硬上限内申请调用增额，墙钟截止不变。"
    if snapshot["no_progress_turns"] >= 4:
        note += "连续多轮无进展，请主动改换策略或收敛。"
    continuity = snapshot.get("continuity")
    if isinstance(continuity, Mapping):
        experiment = continuity.get("last_experiment")
        if isinstance(experiment, Mapping) and experiment.get("duplicate"):
            note += (
                "同稿同失败指纹重复且无新增信息；无法消歧时保留已查范围、尝试、"
                "相互竞争的完整解释和缺失证据，按现有标准提交合格未决。"
            )
        available = MAX_BUDGET_NOTE_CHARS - len(note) - 1
        if available >= 64:
            note += "\n" + format_continuity_note(
                continuity, max_chars=min(MAX_NOTE_CHARS, available)
            )
    if len(note) > MAX_BUDGET_NOTE_CHARS:
        return note[:MAX_BUDGET_NOTE_CHARS - 3] + "..."
    return note
