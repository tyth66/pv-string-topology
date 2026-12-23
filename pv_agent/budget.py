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

from pv_topology.workspace.io import read_json, write_json_atomic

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
                used = int(self._state["used"][key])
                self._state["limits"][key] = max(int(self._state["limits"][key]), used + base)
            self._save_locked()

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
                used = self._state["used"]
                base = self._state["initial_limits"]
                shared_limits = {
                    key: int(used[key]) + max(1, int(base[key]))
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
            self._save_locked()
            return self._snapshot_locked(now, agent_role), events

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
        return {
            "started_at": self._state["started_at"],
            "deadline_at": self._state["started_at"] + timeout,
            "elapsed_seconds": round(elapsed, 3),
            "timeout_seconds": timeout,
            "remaining_seconds": round(max(0.0, timeout - elapsed), 3),
            "soft_target_seconds": SOFT_TARGET_SECONDS,
            "soft_target_exceeded": elapsed >= SOFT_TARGET_SECONDS,
            "complexity": dict(self._state["complexity"]),
            "limits": dict(limits),
            "hard_limits": {
                "model_calls": self.settings.max_model_calls,
                "tool_calls": self.settings.max_tool_calls,
            },
            "used": dict(used),
            "remaining_calls": {
                "model_calls": max(0, limits["model_calls"] - used["model_calls"]),
                "tool_calls": max(0, limits["tool_calls"] - used["tool_calls"]),
            },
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
        }


def format_budget_note(snapshot: Mapping[str, Any]) -> str:
    """Render the compact budget and progress feedback shown to the lead agent."""
    used = snapshot["used"]
    limits = snapshot["limits"]
    remaining = snapshot["remaining_calls"]
    expected = snapshot.get("expected_string_count")
    if _nonnegative_int(expected):
        expected_text = f"已记录预期组串数 {expected}（修订 {snapshot['string_count_revision']}）"
    else:
        expected_text = "尚未记录预期组串数（应基于原图并可用 record_string_count 修订）"
    soft_status = "已超过" if snapshot["soft_target_exceeded"] else "未超过"
    note = (
        "【任务预算与进展】"
        f"模型调用 {used['model_calls']}/{limits['model_calls']}（余 {remaining['model_calls']}），"
        f"工具调用 {used['tool_calls']}/{limits['tool_calls']}（余 {remaining['tool_calls']}）；"
        f"已运行 {snapshot['elapsed_seconds']:.0f} 秒，硬截止余 {snapshot['remaining_seconds']:.0f} 秒，"
        f"30 分钟软目标{soft_status}；连续无进展回合 {snapshot['no_progress_turns']}，"
        f"距上次有效进展 {snapshot['seconds_since_progress']:.0f} 秒；{expected_text}。"
        "请结合余量、无进展反馈和当前预期数量，自主决定并行调查、调整策略或收敛交付；"
        "超过软目标后优先收敛，接近硬截止时完成关键核查并申请已具备条件的交付。"
    )
    if snapshot["no_progress_turns"] >= 4:
        note += "连续多轮无进展，请主动改换策略或收敛。"
    return note
