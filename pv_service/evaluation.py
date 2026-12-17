"""Independent full-booklet evaluation through the running pv_service HTTP API.

Missing or invalid truth never produces accuracy metrics; parsed downloads
still report truth-free ``prediction_status`` counts. Formal downloads must
match the completed job and its published index (including optional digest and
size) before they can be scored or timed. ``preview.first_available_at`` and
``preview.first_version`` keep the service's preserved first-preview metadata
separate from ``preview.version``, the current version scored from the complete
download. Known disagreements among the job pointer, preview page, complete
preview download, and first version set ``version_mismatch``, score only the
complete download, and exclude the sample from first-preview aggregates. Older
services that omit the first-version field stay compatible unless known
versions conflict.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import math
import os
from pathlib import Path
import re
import sys
import time
from typing import Annotated, Any, Literal, TypeVar
from urllib.parse import quote

import httpx
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from pv_topology.evaluation.benchmark import aggregate_metrics
from pv_topology.evaluation.topology_eval import evaluate_topology, prediction_status


GROUP_MAIN = "main_acceptance"
GROUP_REGRESSION = "multi_book_regression"
GROUP_BLIND = "independent_blind"
GROUPS = (GROUP_MAIN, GROUP_REGRESSION, GROUP_BLIND)
GroupName = Literal["main_acceptance", "multi_book_regression", "independent_blind"]
JobStatus = Literal[
    "queued", "running", "recovering", "validating", "correcting",
    "completed", "completed_with_unresolved", "incomplete", "failed", "cancelled",
]

TARGET_SECONDS = 30.0 * 60.0
SUCCESS_STATUSES = frozenset({"completed", "completed_with_unresolved"})
TERMINAL_STATUSES = SUCCESS_STATUSES | {"incomplete", "failed", "cancelled"}
_ModelT = TypeVar("_ModelT", bound=BaseModel)
NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class EvaluationError(ValueError):
    """Raised when a service document falls outside the API contract."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _Response(BaseModel):
    model_config = ConfigDict(extra="ignore")


class TokenPricing(_Strict):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    input_per_million: float = Field(ge=0)
    output_per_million: float = Field(ge=0)
    currency: str | None = None


class BookletSpec(_Strict):
    name: NonEmpty | None = None
    group: GroupName = GROUP_MAIN
    project: NonEmpty = "evaluation"
    source: NonEmpty
    references: list[NonEmpty] = Field(default_factory=list)
    expected: int | None = Field(default=None, ge=0)
    truth: NonEmpty | dict[str, Any] | None = None
    actions: NonEmpty | None = None


class EvaluationManifest(_Strict):
    booklets: list[BookletSpec] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_names(self) -> "EvaluationManifest":
        names = [item.name or Path(item.source).stem for item in self.booklets]
        duplicates = sorted(name for name, count in Counter(names).items() if count > 1)
        if duplicates:
            raise ValueError(f"booklet names must be unique: {duplicates}")
        return self


class JobView(_Response):
    id: str
    status: JobStatus
    created_at: str
    preview_available: bool
    preview_first_available_at: str | None
    preview_version: str | None
    preview_first_version: str | None = None
    progress: dict[str, Any]
    index: dict[str, Any] | None = None


class PreviewPage(_Response):
    page: int = Field(ge=1)
    page_size: int = Field(ge=1)
    total: int = Field(ge=0)
    pages: int = Field(ge=0)
    has_more: bool
    version: str
    topology: dict[str, Any]


class DownloadDocument(_Response):
    version: str
    status: str
    provisional: bool = False
    topology: dict[str, Any]


@dataclass(frozen=True)
class _Case:
    name: str
    group: GroupName
    project: str
    source: Path
    references: tuple[Path, ...]
    expected: int | None
    truth_status: str
    truth: dict[str, Any] | None
    truth_sha256: str | None
    truth_error: str | None
    actions: Path | None
    actions_explicit: bool


def _resolve(base: Path, value: str) -> Path:
    path = Path(value)
    return path if path.is_absolute() else (base / path).resolve()


def _safe_text(value: str, token: str = "", limit: int = 500) -> str:
    if token:
        value = value.replace(token, "***")
    value = re.sub(r"(https?://)[^/@\s]+@", r"\1***@", value)
    return " ".join(value.split())[:limit]


def _safe_error(error: BaseException, token: str = "") -> str:
    return _safe_text(f"{type(error).__name__}: {error}", token)


def _number(value: Any, integer: bool = False) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if integer and not isinstance(value, int):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


def _elapsed_between(start: str | None, end: str | None) -> float | None:
    if not start or not end:
        return None
    try:
        first = datetime.fromisoformat(start.replace("Z", "+00:00"))
        last = datetime.fromisoformat(end.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    seconds = (last - first).total_seconds()
    return round(seconds, 6) if seconds >= 0 else None


def _nonempty_text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _numbers(value: Any, length: int) -> bool:
    return (
        isinstance(value, list)
        and len(value) == length
        and all(isinstance(item, (int, float)) and not isinstance(item, bool) for item in value)
    )


def _validate_truth(document: Any) -> None:
    if not isinstance(document, dict) or not isinstance(document.get("modules"), list) or not isinstance(document.get("strings"), list):
        raise ValueError("truth must contain modules and strings lists")
    for module in document["modules"]:
        polygon = module.get("polygon") if isinstance(module, dict) else None
        if not isinstance(module, dict) or not isinstance(module.get("id"), str):
            raise ValueError("each truth module needs an id")
        if not (
            _numbers(module.get("center"), 2)
            or _numbers(module.get("bbox"), 4)
            or (isinstance(polygon, list) and polygon and all(_numbers(point, 2) for point in polygon))
        ):
            raise ValueError(f"truth module {module['id']!r} needs center, bbox or polygon")
    for item in document["strings"]:
        edges = item.get("edges") if isinstance(item, dict) else None
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("id"), str)
            or not isinstance(item.get("module_ids"), list)
            or not all(isinstance(member, str) for member in item["module_ids"])
            or (edges is not None and (not isinstance(edges, list) or any(not isinstance(edge, list) or len(edge) != 2 for edge in edges)))
        ):
            raise ValueError("each truth string needs id, module_ids and optional edge pairs")


def _freeze_truth(value: str | dict[str, Any] | None, base: Path) -> tuple[str, dict[str, Any] | None, str | None, str | None]:
    if value is None:
        return "missing", None, None, None
    try:
        if isinstance(value, str):
            path = _resolve(base, value)
            if not path.is_file():
                return "missing", None, None, "truth file not found"
            raw = json.loads(path.read_text(encoding="utf-8"))
        else:
            raw = value
        encoded = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        frozen = json.loads(encoded)
        _validate_truth(frozen)
    except (OSError, ValueError, TypeError) as exc:
        return "error", None, None, _safe_error(exc)
    return "frozen", frozen, hashlib.sha256(encoded.encode("utf-8")).hexdigest(), None


def load_manifest(path: str | Path) -> EvaluationManifest:
    """Load and validate an evaluation manifest before any HTTP call."""
    return EvaluationManifest.model_validate_json(Path(path).read_text(encoding="utf-8"))


def _prepare_cases(manifest: EvaluationManifest, base: Path, groups: Sequence[str] | None) -> list[_Case]:
    selected = set(groups) if groups else None
    if selected is not None and selected - set(GROUPS):
        raise ValueError(f"unknown group(s): {sorted(selected - set(GROUPS))}")
    cases = []
    for spec in manifest.booklets:
        if selected is not None and spec.group not in selected:
            continue
        truth_status, truth, digest, truth_error = _freeze_truth(spec.truth, base)
        cases.append(_Case(
            name=spec.name or Path(spec.source).stem, group=spec.group, project=spec.project,
            source=_resolve(base, spec.source), references=tuple(_resolve(base, item) for item in spec.references),
            expected=spec.expected, truth_status=truth_status, truth=truth, truth_sha256=digest,
            truth_error=truth_error, actions=_resolve(base, spec.actions) if spec.actions else None,
            actions_explicit=spec.actions is not None,
        ))
    if not cases:
        raise ValueError("no booklets selected")
    return cases


def _decode(model: type[_ModelT], response: httpx.Response, label: str) -> _ModelT:
    try:
        return model.model_validate(response.json())
    except ValueError as exc:
        raise EvaluationError(f"{label} returned invalid JSON or an invalid document") from exc


def _get_response(
    client: httpx.Client, path: str, headers: Mapping[str, str],
    *, token: str = "", params: Mapping[str, Any] | None = None,
) -> tuple[httpx.Response | None, int | None, str | None]:
    try:
        response = client.get(path, params=params, headers=headers)
    except Exception as exc:
        return None, None, _safe_error(exc, token)
    if response.status_code != 200:
        return None, response.status_code, f"GET {path} returned HTTP {response.status_code}"
    return response, 200, None


def _get_document(
    client: httpx.Client, path: str, model: type[_ModelT], headers: Mapping[str, str],
    *, token: str = "", params: Mapping[str, Any] | None = None,
) -> tuple[_ModelT | None, int | None, str | None]:
    response, status, error = _get_response(client, path, headers, token=token, params=params)
    if response is None:
        return None, status, error
    try:
        return _decode(model, response, f"GET {path}"), 200, None
    except EvaluationError as exc:
        return None, 200, str(exc)


def _validate_page(page: PreviewPage) -> None:
    if (page.page, page.page_size, page.pages, page.has_more) != (1, 1, page.total, page.total > 1):
        raise EvaluationError("GET /preview returned inconsistent pagination")
    electrical = page.topology.get("electrical_topology")
    if (
        not isinstance(page.topology.get("modules"), dict)
        or not isinstance(page.topology.get("strings"), list)
        or not isinstance(electrical, dict)
        or not isinstance(electrical.get("string_connections"), list)
    ):
        raise EvaluationError("GET /preview page topology is invalid")


def _prediction_topology(document: DownloadDocument, label: str) -> dict[str, Any]:
    topology = document.topology
    modules = topology.get("modules")
    strings = topology.get("strings")
    electrical = topology.get("electrical_topology")
    if not isinstance(modules, dict) or any(not isinstance(item, dict) for item in modules.values()):
        raise EvaluationError(f"{label} topology.modules must be an object of module records")
    if not isinstance(strings, list) or any(
        not isinstance(item, dict)
        or not isinstance(item.get("string_id"), str)
        or not isinstance(item.get("member_ids"), list)
        or not all(isinstance(member, str) for member in item["member_ids"])
        for item in strings
    ):
        raise EvaluationError(f"{label} topology.strings entries need string_id and member_ids")
    if not isinstance(electrical, dict) or not isinstance(electrical.get("string_connections"), list):
        raise EvaluationError(f"{label} topology.electrical_topology.string_connections must be a list")
    if any(not isinstance(row, dict) or not isinstance(row.get("string_id"), str) for row in electrical["string_connections"]):
        raise EvaluationError(f"{label} string_connections entries need string_id")
    return topology


def _delivery_consistency_error(
    job: JobView, job_id: str, document: DownloadDocument, content: bytes,
) -> str | None:
    if job.id != job_id:
        return "completed job ID does not match the submitted job"
    if job.status not in SUCCESS_STATUSES:
        return "job is not a completed delivery"
    if document.provisional:
        return "download is a provisional preview"
    if document.status not in SUCCESS_STATUSES:
        return "download status is not a completed delivery"
    if document.status != job.status:
        return "download status does not match job status"
    index = job.index
    if not isinstance(index, Mapping) or not index:
        return "job has no published index"
    index_job_id = index.get("job_id")
    if index_job_id is not None and index_job_id != job_id:
        return "published index does not belong to the completed job"
    index_version = _nonempty_text(index.get("version"))
    if index_version is None:
        return "published index has no version"
    if _nonempty_text(document.version) != index_version:
        return "download version does not match the published index"
    expected_sha = index.get("delivery_sha256")
    if expected_sha is not None:
        if not isinstance(expected_sha, str) or not expected_sha:
            return "published index has an invalid delivery digest"
        if hashlib.sha256(content).hexdigest() != expected_sha.lower():
            return "download content digest does not match the published index"
    expected_size = index.get("result_size")
    if expected_size is not None:
        if isinstance(expected_size, bool) or not isinstance(expected_size, int) or expected_size < 0:
            return "published index has an invalid result size"
        if len(content) != expected_size:
            return "download content size does not match the published index"
    return None


def _score(topology: dict[str, Any], case: _Case, module_tolerance: float, token: str) -> tuple[str, dict[str, Any] | None, str | None]:
    if case.truth_status == "missing":
        return "no_truth", None, None
    if case.truth_status != "frozen" or case.truth is None:
        return "truth_error", None, None
    try:
        return "scored", evaluate_topology(topology, case.truth, module_tolerance=module_tolerance), None
    except (KeyError, IndexError, TypeError, ValueError, ZeroDivisionError) as exc:
        return "invalid_prediction", None, _safe_error(exc, token)


_MODEL_ROLES = frozenset({"lead", "reviewer", "analyst", "general-purpose"})
_MODEL_ROLE_COUNT_KEYS = (
    "successes", "errors", "recoveries", "unrecovered_errors",
    "calls_with_tool_requests", "truncated_calls",
)
_MODEL_ROLE_VALUE_KEYS = ("seconds", "input_tokens", "output_tokens", "total_tokens")
_DELEGATION_COUNT_KEYS = ("started", "graph_created", "graph_reused", "history_inherited")


def _action_role(event: Mapping[str, Any]) -> str:
    role = event.get("agent_role")
    if not isinstance(role, str) or not role.strip():
        return "unknown"
    role = role.strip()
    if role == "unknown":
        return "unknown"
    return role if role in _MODEL_ROLES else "other"


def summarize_actions(path: str | Path, *, pricing: TokenPricing | Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Summarize an existing actions.jsonl offline with pricing kept optional.

    Model activity is grouped by ``agent_role`` with missing roles as ``unknown``
    and unrecognized roles as ``other``. Each same-role ``model_call`` recovers
    at most one earlier same-role ``model_error``, so successes from another role
    or before an error never offset it. Tool requests, truncations, tokens and
    durations only reflect explicit audit fields; missing usage stays null.
    Delegation starts are counted from each event's own explicit ``agent_role``,
    ``graph_reused`` and ``history_inherited`` fields without adding to model or
    tool call totals; legacy continuation events without a role stay ``unknown``.
    """
    events: list[dict[str, Any]] = []
    invalid_lines = 0
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            invalid_lines += 1
        else:
            if isinstance(event, dict):
                events.append(event)
            else:
                invalid_lines += 1
    price = None if pricing is None else (
        pricing if isinstance(pricing, TokenPricing) else TokenPricing.model_validate(pricing)
    )
    counts: Counter[str] = Counter()
    names: Counter[str] = Counter()
    pending_tools: Counter[str] = Counter()
    pending_model: Counter[str] = Counter()
    times: dict[str, list[float]] = {"model": [], "tool": [], "run": []}
    tokens: dict[str, list[int]] = {"input": [], "output": [], "total": []}
    role_counts: dict[str, Counter[str]] = {}
    role_times: dict[str, list[float]] = {}
    role_tokens: dict[str, dict[str, list[int]]] = {}
    continuation_counts: Counter[str] = Counter()
    continuation_roles: dict[str, Counter[str]] = {}
    delegation_counts: Counter[str] = Counter()
    delegation_roles: dict[str, Counter[str]] = {}
    delivery_problems: list[int] = []
    run_status: str | None = None
    run_problems: int | None = None
    for event in events:
        tool = event.get("tool")
        if not isinstance(tool, str) or not tool:
            continue
        seconds = _number(event.get("seconds"))
        if event.get("role") == "runtime":
            if tool == "model_call":
                role = _action_role(event)
                counts["model_calls"] += 1
                role_counts.setdefault(role, Counter())["successes"] += 1
                role_tokens.setdefault(role, {"input": [], "output": [], "total": []})
                if pending_model[role]:
                    pending_model[role] -= 1
                    counts["model_error_recoveries"] += 1
                    role_counts[role]["recoveries"] += 1
                tool_requests = _number(event.get("tool_calls"), integer=True)
                if tool_requests is not None and tool_requests > 0:
                    role_counts[role]["calls_with_tool_requests"] += 1
                if event.get("finish_reason") == "length":
                    role_counts[role]["truncated_calls"] += 1
                if seconds is not None:
                    times["model"].append(seconds)
                    role_times.setdefault(role, []).append(seconds)
                for name, key in (("input", "input_tokens"), ("output", "output_tokens"), ("total", "total_tokens")):
                    value = _number(event.get(key), integer=True)
                    if value is not None:
                        tokens[name].append(int(value))
                        role_tokens[role][name].append(int(value))
            elif tool == "model_error":
                role = _action_role(event)
                counts["model_errors"] += 1
                pending_model[role] += 1
                role_counts.setdefault(role, Counter())["errors"] += 1
                role_tokens.setdefault(role, {"input": [], "output": [], "total": []})
                if seconds is not None:
                    times["model"].append(seconds)
                    role_times.setdefault(role, []).append(seconds)
            elif tool == "continuation_requested":
                role = _action_role(event)
                continuation_counts["requested"] += 1
                continuation_roles.setdefault(role, Counter())["requested"] += 1
            elif tool == "continuation_stopped":
                role = _action_role(event)
                continuation_counts["stopped"] += 1
                continuation_roles.setdefault(role, Counter())["stopped"] += 1
            elif tool == "delegation_started":
                role = _action_role(event)
                delegation_counts["started"] += 1
                role_delegations = delegation_roles.setdefault(role, Counter())
                role_delegations["started"] += 1
                graph_reused = event.get("graph_reused")
                if graph_reused is False:
                    delegation_counts["graph_created"] += 1
                    role_delegations["graph_created"] += 1
                elif graph_reused is True:
                    delegation_counts["graph_reused"] += 1
                    role_delegations["graph_reused"] += 1
                if event.get("history_inherited") is True:
                    delegation_counts["history_inherited"] += 1
                    role_delegations["history_inherited"] += 1
            elif tool == "run_end":
                if seconds is not None:
                    times["run"].append(seconds)
                if isinstance(event.get("status"), str):
                    run_status = event["status"]
                run_problems = _number(event.get("problems"), integer=True)
                run_problems = int(run_problems) if run_problems is not None else None
            continue
        counts["tool_calls"] += 1
        names[tool] += 1
        if event.get("error") is not None:
            counts["tool_errors"] += 1
            pending_tools[tool] += 1
            continue
        if seconds is not None:
            times["tool"].append(seconds)
        if pending_tools[tool]:
            pending_tools[tool] -= 1
            counts["tool_error_recoveries"] += 1
        args = event.get("args") if isinstance(event.get("args"), dict) else {}
        if tool == "view_unit" and isinstance(args.get("bbox"), list) and len(args["bbox"]) == 4:
            counts["crops"] += 1
        elif tool == "calibrate_region":
            counts["calibrations"] += 1
        elif tool == "extract":
            counts["extract_calls"] += 1
        elif tool == "request_delivery":
            problems = _number(event.get("problems"), integer=True)
            if problems is not None:
                delivery_problems.append(int(problems))
    sums = {key: sum(values) if values else None for key, values in times.items()}
    token_totals = {key: sum(values) if values else None for key, values in tokens.items()}
    if token_totals["total"] is None and token_totals["input"] is not None and token_totals["output"] is not None:
        token_totals["total"] = token_totals["input"] + token_totals["output"]
    model_by_role: dict[str, dict[str, Any]] = {}
    for role in sorted(role_counts):
        role_token_totals = {
            key: sum(values) if values else None
            for key, values in role_tokens[role].items()
        }
        if role_token_totals["total"] is None and role_token_totals["input"] is not None and role_token_totals["output"] is not None:
            role_token_totals["total"] = role_token_totals["input"] + role_token_totals["output"]
        model_by_role[role] = {
            "successes": role_counts[role]["successes"],
            "errors": role_counts[role]["errors"],
            "recoveries": role_counts[role]["recoveries"],
            "unrecovered_errors": pending_model[role],
            "seconds": sum(role_times[role]) if role_times.get(role) else None,
            "input_tokens": role_token_totals["input"],
            "output_tokens": role_token_totals["output"],
            "total_tokens": role_token_totals["total"],
            "calls_with_tool_requests": role_counts[role]["calls_with_tool_requests"],
            "truncated_calls": role_counts[role]["truncated_calls"],
        }
    continuations = {
        "requested": continuation_counts["requested"],
        "stopped": continuation_counts["stopped"],
        "by_role": {
            role: {
                "requested": continuation_roles[role]["requested"],
                "stopped": continuation_roles[role]["stopped"],
            }
            for role in sorted(continuation_roles)
        },
    }
    delegations = {
        "started": delegation_counts["started"],
        "graph_created": delegation_counts["graph_created"],
        "graph_reused": delegation_counts["graph_reused"],
        "history_inherited": delegation_counts["history_inherited"],
        "by_role": {
            role: {key: delegation_roles[role][key] for key in _DELEGATION_COUNT_KEYS}
            for role in sorted(delegation_roles)
        },
    }
    cost = None
    if price is not None and token_totals["input"] is not None and token_totals["output"] is not None:
        cost_in = token_totals["input"] / 1_000_000.0 * price.input_per_million
        cost_out = token_totals["output"] / 1_000_000.0 * price.output_per_million
        cost = {"input": cost_in, "output": cost_out, "total": cost_in + cost_out, "currency": price.currency}
    return {
        "events": len(events), "invalid_lines": invalid_lines,
        "model_calls": counts["model_calls"], "model_errors": counts["model_errors"],
        "model_attempts": counts["model_calls"] + counts["model_errors"],
        "model_seconds": sums["model"], "model_error_recoveries": counts["model_error_recoveries"],
        "model_errors_unrecovered": sum(pending_model.values()), "model_by_role": model_by_role,
        "continuations": continuations,
        "delegations": delegations,
        "input_tokens": token_totals["input"], "output_tokens": token_totals["output"], "total_tokens": token_totals["total"],
        "tool_calls": counts["tool_calls"], "tool_errors": counts["tool_errors"],
        "tool_calls_by_name": dict(sorted(names.items())), "tool_seconds": sums["tool"],
        "tool_error_recoveries": counts["tool_error_recoveries"], "run_seconds": sums["run"],
        "run_status": run_status, "run_problems": run_problems,
        "crops": counts["crops"], "calibrations": counts["calibrations"],
        "extract_calls": counts["extract_calls"], "reruns": max(0, counts["extract_calls"] - 1),
        "delivery_attempts": len(delivery_problems),
        "delivery_rejections": sum(1 for value in delivery_problems if value > 0),
        "delivery_acceptances": sum(1 for value in delivery_problems if value == 0),
        "delivery_problem_reduction": sum(
            max(0, current - following) for current, following in zip(delivery_problems, delivery_problems[1:])
        ),
        "final_delivery_problems": delivery_problems[-1] if delivery_problems else None,
        "cost": cost,
    }


_ACTION_SUM_KEYS = (
    "events", "invalid_lines", "model_calls", "model_errors", "model_attempts", "model_error_recoveries",
    "model_errors_unrecovered",
    "tool_calls", "tool_errors", "tool_error_recoveries", "crops", "calibrations", "extract_calls", "reruns",
    "delivery_attempts", "delivery_rejections", "delivery_acceptances", "delivery_problem_reduction",
)
_ACTION_OPTIONAL_KEYS = (
    "model_seconds", "tool_seconds", "run_seconds", "input_tokens", "output_tokens", "total_tokens",
)


def _aggregate_actions(summaries: Sequence[Mapping[str, Any] | None]) -> dict[str, Any] | None:
    items = [item for item in summaries if isinstance(item, Mapping)]
    if not items:
        return None
    result: dict[str, Any] = {"booklets": len(items)}
    result.update({key: sum(int(item.get(key) or 0) for item in items) for key in _ACTION_SUM_KEYS})
    names: Counter[str] = Counter()
    for item in items:
        names.update(item.get("tool_calls_by_name") or {})
    result["tool_calls_by_name"] = dict(sorted(names.items()))
    for key in _ACTION_OPTIONAL_KEYS:
        values = [item[key] for item in items if _number(item.get(key)) is not None]
        result[key] = sum(values) if values else None
    costs = [item["cost"] for item in items if isinstance(item.get("cost"), Mapping)]
    currencies = {cost.get("currency") for cost in costs}
    result["cost"] = None
    if len(costs) == len(items) and len(currencies) == 1:
        result["cost"] = {
            "input": sum(float(cost["input"]) for cost in costs),
            "output": sum(float(cost["output"]) for cost in costs),
            "total": sum(float(cost["total"]) for cost in costs),
            "currency": next(iter(currencies)),
        }
    model_roles: dict[str, dict[str, Any]] = {}
    for item in items:
        for role, values in (item.get("model_by_role") or {}).items():
            current = model_roles.setdefault(role, {
                **{key: 0 for key in _MODEL_ROLE_COUNT_KEYS},
                **{key: None for key in _MODEL_ROLE_VALUE_KEYS},
            })
            for key in _MODEL_ROLE_COUNT_KEYS:
                current[key] += int(values.get(key) or 0)
            for key in _MODEL_ROLE_VALUE_KEYS:
                value = values.get(key)
                if _number(value) is not None:
                    current[key] = value if current[key] is None else current[key] + value
    result["model_by_role"] = {role: model_roles[role] for role in sorted(model_roles)}
    requests = 0
    stopped = 0
    continuation_roles: dict[str, dict[str, int]] = {}
    for item in items:
        continuation = item.get("continuations") or {}
        requests += int(continuation.get("requested") or 0)
        stopped += int(continuation.get("stopped") or 0)
        for role, values in (continuation.get("by_role") or {}).items():
            current = continuation_roles.setdefault(role, {"requested": 0, "stopped": 0})
            current["requested"] += int(values.get("requested") or 0)
            current["stopped"] += int(values.get("stopped") or 0)
    result["continuations"] = {
        "requested": requests,
        "stopped": stopped,
        "by_role": {role: continuation_roles[role] for role in sorted(continuation_roles)},
    }
    delegation_totals = {key: 0 for key in _DELEGATION_COUNT_KEYS}
    delegation_roles: dict[str, dict[str, int]] = {}
    for item in items:
        delegations = item.get("delegations") or {}
        for key in _DELEGATION_COUNT_KEYS:
            delegation_totals[key] += int(delegations.get(key) or 0)
        for role, values in (delegations.get("by_role") or {}).items():
            current = delegation_roles.setdefault(role, {key: 0 for key in _DELEGATION_COUNT_KEYS})
            for key in _DELEGATION_COUNT_KEYS:
                current[key] += int(values.get(key) or 0)
    result["delegations"] = {
        **delegation_totals,
        "by_role": {role: delegation_roles[role] for role in sorted(delegation_roles)},
    }
    return result


def _attach_actions(result: dict[str, Any], case: _Case, job_id: str | None, actions_dir: Path | None, pricing: TokenPricing | None) -> None:
    path = case.actions
    if path is None and actions_dir is not None and job_id:
        path = actions_dir / job_id / "actions.jsonl"
    if path is None:
        return
    if not path.is_file():
        if case.actions_explicit:
            result["actions_error"] = "actions file not found"
        return
    try:
        result["actions"] = summarize_actions(path, pricing=pricing)
    except (OSError, ValueError) as exc:
        result["actions_error"] = _safe_error(exc)


def _base_result(case: _Case) -> dict[str, Any]:
    return {
        "name": case.name, "group": case.group, "project": case.project,
        "source": str(case.source), "expected": case.expected,
        "truth_status": case.truth_status, "truth_sha256": case.truth_sha256, "truth_error": case.truth_error,
        "job_id": None, "status": "not_started", "error": None, "poll_count": 0,
        "preview": {
            "available": False, "version": None, "first_version": None, "first_available_at": None,
            "seconds": None, "timing_source": None, "target_met": None,
            "page_status": None, "download_status": None, "version_mismatch": False, "error": None,
            "prediction_status": None,
            "metrics_status": "not_scored", "metrics": None, "metrics_error": None,
        },
        "delivery": {
            "seconds": None, "target_met": None, "version": None, "status": None, "download_status": None,
            "valid": False, "error": None, "prediction_status": None,
            "metrics_status": "not_scored", "metrics": None, "metrics_error": None,
        },
        "actions": None, "actions_error": None,
    }


def _preview_timing(
    job: JobView, started: float, clock: Callable[[], float], first_available_at: str | None = None,
) -> tuple[float, str]:
    server = _elapsed_between(job.created_at, first_available_at or job.preview_first_available_at)
    return (server, "server_timestamps") if server is not None else (round(clock() - started, 6), "http_clock")


def _observe_job_preview(preview: dict[str, Any], job: JobView, known_versions: set[str]) -> None:
    first_available_at = _nonempty_text(job.preview_first_available_at)
    if preview.get("first_available_at") is None and first_available_at is not None:
        preview["first_available_at"] = first_available_at
    first_version = _nonempty_text(job.preview_first_version)
    if first_version is not None:
        if preview.get("first_version") is None:
            preview["first_version"] = first_version
        known_versions.add(first_version)
    job_version = _nonempty_text(job.preview_version)
    if job_version is not None:
        known_versions.add(job_version)
        preview["version"] = job_version
    if len(known_versions) > 1:
        preview["version_mismatch"] = True


def _poll_preview(
    result: dict[str, Any], case: _Case, client: httpx.Client, headers: Mapping[str, str],
    job_path: str, job: JobView, started: float, *, target_seconds: float,
    module_tolerance: float, token: str, clock: Callable[[], float],
    known_versions: set[str],
) -> bool:
    preview = result["preview"]
    preview_path = f"{job_path}/preview"
    page, status, error = _get_document(
        client, preview_path, PreviewPage, headers, token=token, params={"page": 1, "page_size": 1},
    )
    if status is not None:
        preview["page_status"] = status
    if page is None:
        if status != 409:
            preview.update(metrics_status="download_error", error=error)
        return status != 409
    try:
        _validate_page(page)
    except EvaluationError as exc:
        preview["error"] = str(exc)
        return True
    page_version = _nonempty_text(page.version)
    if page_version is not None:
        known_versions.add(page_version)
    preview["version"] = page.version
    preview["version_mismatch"] = len(known_versions) > 1

    download_path = f"{preview_path}/download"
    document, status, error = _get_document(client, download_path, DownloadDocument, headers, token=token)
    if status is not None:
        preview["download_status"] = status
    if document is None:
        if status == 409:
            return False
        preview.update(metrics_status="download_error", error=error)
        return True
    try:
        topology = _prediction_topology(document, f"GET {download_path}")
    except EvaluationError as exc:
        preview.update(metrics_status="invalid_prediction", metrics_error=str(exc))
        return True
    document_version = _nonempty_text(document.version)
    if document_version is not None:
        known_versions.add(document_version)
    first_available_at = (
        _nonempty_text(preview.get("first_available_at"))
        or _nonempty_text(job.preview_first_available_at)
    )
    if first_available_at is not None:
        preview["first_available_at"] = first_available_at
    statuses = prediction_status(topology)
    seconds, source = _preview_timing(job, started, clock, first_available_at)
    score_status, metrics, score_error = _score(topology, case, module_tolerance, token)
    preview.update(
        available=True, version=document.version,
        version_mismatch=(len(known_versions) > 1 or page.version != document.version),
        prediction_status=statuses, seconds=seconds, timing_source=source,
        target_met=seconds <= target_seconds, metrics_status=score_status,
        metrics=metrics, metrics_error=score_error,
    )
    return True


def _download_delivery(
    result: dict[str, Any], case: _Case, client: httpx.Client, headers: Mapping[str, str],
    job_path: str, job: JobView, job_id: str, started: float, *, target_seconds: float,
    module_tolerance: float,
    token: str, clock: Callable[[], float],
) -> None:
    delivery = result["delivery"]
    download_path = f"{job_path}/download"
    response, status, error = _get_response(client, download_path, headers, token=token)
    if status is not None:
        delivery["download_status"] = status
    if response is None:
        delivery.update(metrics_status="download_error", error=error)
        return
    downloaded_at = clock()
    try:
        document = _decode(DownloadDocument, response, f"GET {download_path}")
    except EvaluationError as exc:
        delivery.update(metrics_status="download_error", error=str(exc))
        return
    consistency_error = _delivery_consistency_error(job, job_id, document, response.content)
    if consistency_error is not None:
        delivery.update(metrics_status="delivery_inconsistent", error=consistency_error)
        return
    try:
        topology = _prediction_topology(document, f"GET {download_path}")
    except EvaluationError as exc:
        delivery.update(metrics_status="invalid_prediction", metrics_error=str(exc))
        return
    statuses = prediction_status(topology)
    score_status, metrics, score_error = _score(topology, case, module_tolerance, token)
    delivery.update(
        version=document.version, status=document.status, prediction_status=statuses,
        metrics_status=score_status, metrics=metrics, metrics_error=score_error,
    )
    if score_status == "invalid_prediction":
        return
    seconds = round(downloaded_at - started, 6)
    delivery.update(valid=True, seconds=seconds, target_met=seconds <= target_seconds)


def _submit(client: httpx.Client, case: _Case, headers: Mapping[str, str], token: str) -> tuple[JobView | None, str, str | None]:
    try:
        files = [("source", (case.source.name, case.source.read_bytes(), "application/octet-stream"))]
        files.extend(("references", (ref.name, ref.read_bytes(), "application/octet-stream")) for ref in case.references)
        form = {"project": case.project}
        if case.expected is not None:
            form["expected"] = str(case.expected)
        response = client.post("/jobs", data=form, files=files, headers=headers)
    except Exception as exc:
        return None, "submission_failed", _safe_error(exc, token)
    if response.status_code != 202:
        return None, "submission_failed", f"POST /jobs returned HTTP {response.status_code}"
    try:
        return _decode(JobView, response, "POST /jobs"), "submitted", None
    except EvaluationError as exc:
        return None, "submission_failed", str(exc)


def _evaluate_case(
    case: _Case, client: httpx.Client, token: str, *, poll_interval: float, timeout_seconds: float,
    target_seconds: float, module_tolerance: float, actions_dir: Path | None,
    pricing: TokenPricing | None, clock: Callable[[], float], sleep: Callable[[float], None],
) -> dict[str, Any]:
    started = clock()
    result = _base_result(case)
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    created, failure_status, failure_error = _submit(client, case, headers, token)
    if created is None:
        result.update(status=failure_status, error=failure_error)
        _attach_actions(result, case, None, actions_dir, pricing)
        return result

    job_id = created.id
    job_path = f"/jobs/{quote(job_id, safe='')}"
    result.update(job_id=job_id, status=created.status)
    known_versions: set[str] = set()
    _observe_job_preview(result["preview"], created, known_versions)
    preview_closed = False
    timed_out = False
    while True:
        result["poll_count"] += 1
        job, status, error = _get_document(client, job_path, JobView, headers, token=token)
        if job is None:
            result.update(
                status="not_found" if status == 404 else "status_error",
                error=error,
            )
            break
        result["status"] = job.status
        if not preview_closed:
            _observe_job_preview(result["preview"], job, known_versions)
            preview_closed = _poll_preview(
                result, case, client, headers, job_path, job, started,
                target_seconds=target_seconds, module_tolerance=module_tolerance,
                token=token, clock=clock, known_versions=known_versions,
            )
        if job.status in TERMINAL_STATUSES:
            if job.status not in SUCCESS_STATUSES:
                detail = job.progress.get("error")
                result["error"] = (
                    _safe_text(detail, token) if isinstance(detail, str) and detail
                    else f"job ended with status {job.status}"
                )
                result["delivery"]["metrics_status"] = "unfinished"
            break
        elapsed = clock() - started
        if elapsed >= timeout_seconds:
            timed_out = True
            break
        if poll_interval > 0:
            sleep(min(poll_interval, max(0.0, timeout_seconds - elapsed)))
        if clock() - started >= timeout_seconds:
            timed_out = True
            break

    preview = result["preview"]
    if timed_out:
        result.update(status="timed_out", error="evaluation timed out before a terminal job status")
        result["delivery"]["metrics_status"] = "timed_out"
        if not preview["available"] and preview["error"] is None:
            preview.update(metrics_status="unavailable", error="evaluation timed out before a readable preview")
    elif not preview["available"]:
        if preview["metrics_status"] == "not_scored":
            preview["metrics_status"] = "unavailable"
        if preview["error"] is None and result["status"] not in {"submission_failed", "status_error", "not_found"}:
            preview["error"] = f"no readable preview before job status {result['status']}"
    if not timed_out and result["status"] in SUCCESS_STATUSES:
        _download_delivery(
            result, case, client, headers, job_path, job, job_id, started,
            target_seconds=target_seconds, module_tolerance=module_tolerance,
            token=token, clock=clock,
        )
    _attach_actions(result, case, job_id, actions_dir, pricing)
    return result


def _timing_stats(values: Sequence[float | None], target_seconds: float) -> dict[str, Any]:
    numbers = [value for value in values if isinstance(value, (int, float)) and not isinstance(value, bool)]
    if not numbers:
        return {"count": 0, "within_target": 0, "mean": None, "max": None}
    return {
        "count": len(numbers),
        "within_target": sum(1 for value in numbers if value <= target_seconds),
        "mean": round(sum(numbers) / len(numbers), 6),
        "max": round(max(numbers), 6),
    }


def _summary(results: Sequence[Mapping[str, Any]], target_seconds: float) -> dict[str, Any]:
    scored = [{"metrics": item["delivery"]["metrics"]} for item in results if isinstance(item["delivery"].get("metrics"), dict)]
    valid_deliveries = [item for item in results if item["delivery"].get("valid") is True]
    coherent_previews = [item for item in results if item["preview"].get("version_mismatch") is not True]
    preview_scored = [
        {"metrics": item["preview"]["metrics"]}
        for item in coherent_previews
        if isinstance(item["preview"].get("metrics"), dict)
    ]
    return {
        "booklets": len(results),
        "finished": sum(1 for item in results if item.get("status") in SUCCESS_STATUSES),
        "status_counts": dict(sorted(Counter(str(item.get("status")) for item in results).items())),
        "valid_deliveries": len(valid_deliveries),
        "delivery_consistency_failures": sum(
            1 for item in results if item["delivery"].get("metrics_status") == "delivery_inconsistent"
        ),
        "scored": len(scored),
        "unscored": len(results) - len(scored),
        "metrics": aggregate_metrics(scored),
        "preview_scored": len(preview_scored),
        "preview_unscored": len(results) - len(preview_scored),
        "preview_version_mismatches": sum(1 for item in results if item["preview"].get("version_mismatch") is True),
        "preview_metrics": aggregate_metrics(preview_scored),
        "timing": {
            "target_seconds": target_seconds,
            "first_preview_seconds": _timing_stats(
                [item["preview"]["seconds"] for item in coherent_previews], target_seconds
            ),
            "delivery_seconds": _timing_stats([item["delivery"]["seconds"] for item in valid_deliveries], target_seconds),
        },
        "actions": _aggregate_actions([item.get("actions") for item in results]),
    }


def run_evaluation(
    manifest: EvaluationManifest | Mapping[str, Any],
    *,
    client: httpx.Client | None = None,
    base_url: str | None = None,
    token: str = "",
    manifest_dir: str | Path = ".",
    group_filter: Sequence[str] | None = None,
    actions_dir: str | Path | None = None,
    pricing: TokenPricing | Mapping[str, Any] | None = None,
    poll_interval: float = 1.0,
    timeout_seconds: float = 3600.0,
    module_tolerance: float = 5.0,
    target_seconds: float = TARGET_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Run selected booklets through the HTTP service and return an independent report."""
    resolved_manifest = manifest if isinstance(manifest, EvaluationManifest) else EvaluationManifest.model_validate(manifest)
    resolved_pricing = None if pricing is None else (
        pricing if isinstance(pricing, TokenPricing) else TokenPricing.model_validate(pricing)
    )
    base = Path(manifest_dir).expanduser().resolve()
    actions_root = Path(actions_dir).expanduser().resolve() if actions_dir is not None else None
    # Freeze every selected truth before opening or calling the service.
    cases = _prepare_cases(resolved_manifest, base, group_filter)
    owned_client = client is None
    if owned_client:
        if not base_url:
            raise ValueError("base_url is required when client is not provided")
        client = httpx.Client(base_url=base_url, timeout=60.0)
    overall_started = clock()
    try:
        results = [
            _evaluate_case(
                case, client, token, poll_interval=poll_interval, timeout_seconds=timeout_seconds,
                target_seconds=target_seconds, module_tolerance=module_tolerance,
                actions_dir=actions_root, pricing=resolved_pricing, clock=clock, sleep=sleep,
            )
            for case in cases
        ]
    finally:
        if owned_client:
            client.close()
    report = _summary(results, target_seconds)
    report["groups"] = {
        group: _summary([item for item in results if item["group"] == group], target_seconds)
        for group in GROUPS
        if any(item["group"] == group for item in results)
    }
    report["results"] = results
    report["elapsed_seconds"] = round(clock() - overall_started, 6)
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate full booklets through the pv_service HTTP API")
    parser.add_argument("manifest", type=Path, help="Evaluation manifest JSON")
    parser.add_argument("--base-url", required=True, help="Running pv_service base URL")
    parser.add_argument("--token", default=os.environ.get("PV_SERVICE_TOKEN", ""), help="Bearer token")
    parser.add_argument("--output", type=Path, help="Write the JSON report to this file")
    parser.add_argument("--group", dest="groups", action="append", choices=GROUPS, help="Restrict to an evaluation group")
    parser.add_argument("--actions-dir", type=Path, help="Work root containing <job_id>/actions.jsonl")
    parser.add_argument("--pricing", type=Path, help="JSON with input_per_million, output_per_million and currency")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        manifest = load_manifest(args.manifest)
        pricing = None
        if args.pricing is not None:
            pricing = TokenPricing.model_validate(json.loads(args.pricing.read_text(encoding="utf-8")))
        report = run_evaluation(
            manifest, base_url=args.base_url, token=args.token or "", manifest_dir=args.manifest.parent,
            group_filter=args.groups, actions_dir=args.actions_dir, pricing=pricing,
        )
    except (OSError, ValueError) as exc:
        print(f"service_evaluation: {_safe_error(exc, args.token or '')}", file=sys.stderr)
        return 2
    payload = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(payload + "\n", encoding="utf-8")
    else:
        print(payload)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
