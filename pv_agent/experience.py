"""Controlled accumulation of verified generic methods for PV topology agents.

The experience store separates candidate proposals (``candidates/``), independent
regression reports (``reports/``), and reviewed skills (``verified/``).  Candidate
inputs are projected onto a finite method vocabulary; skill bodies always come
from the static vocabulary below, never from task text or model output.

CLI::

    .venv/bin/python -B -m pv_agent.experience collect --store DIR --task-dir TASK
    .venv/bin/python -B -m pv_agent.experience import --store DIR --input FILE
    .venv/bin/python -B -m pv_agent.experience verify --store DIR --candidate-id ID --samples FILE
    .venv/bin/python -B -m pv_agent.experience promote --store DIR --candidate-id ID \
        --samples FILE --reviewed-by REVIEWER
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping, Sequence
from copy import deepcopy
import hashlib
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

from pv_topology.evaluation.topology_eval import evaluate_topology
from pv_topology.workspace.io import read_json, write_json_atomic


SCHEMA_VERSION = 1
# Bump when scoring rules change so old reports and verified records require review.
_RULE_VERSION = 1
SKILL_SOURCE = "/skills/"

_TASK_ID = re.compile(r"[0-9a-f]{32}")
_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_CANDIDATE_ID = re.compile(r"cand_[0-9a-f]{24}")
_MAX_LIST_ITEMS = 64
_MAX_SAMPLES = 128
_THRESHOLDS = {
    "modules_f1": 1.0,
    "strings_member_f1": 1.0,
    "strings_edge_f1_when_evaluated": 1.0,
    "evaluated_field_accuracy": 1.0,
    "declared_status_field_accuracy": 1.0,
}

METHOD_LIBRARY: dict[str, dict[str, str]] = {
    "figure_first_evidence": {
        "title": "图面实际拓扑优先",
        "body": """先核对本册原图中的实际绘线、组件边界和设备端子，再参考设计说明、设备表、汇总数量与示意图。

文字或表格与图面走线冲突时，以可定位的图面证据为准，同时保留原文、图面位置、差异和待核原因。图面证据的适用范围止于图面，现场接线需要现场证据。""",
    },
    "record_string_count": {
        "title": "自主确定并记录预期组串数",
        "body": """尽量先于提取，自主依据本册设计说明、设备表、图面路径和可见接线确定预期组串数，不以已提取数量反推预期。

使用 `record_string_count(count, unit_id, source_ref, basis, difference_basis=None, independent_review_id=None)` 记录数量、单元、来源和依据。`source_ref` 必须是本册已看过的非叠加 `view_unit` 返回的完整原值。没有外部或先前预期时的首份自主预期可直接记录。修订外部 `expected` 或先前记录值时，必须填写 `difference_basis`，并先用 `independent_review(unit_ids=[...])` 让独立复核者查看范围内每个单元的整幅非叠加原图，再附返回的数量一致的 `independent_review_id`。""",
    },
    "hierarchical_image_review": {
        "title": "分级读图",
        "body": """先整幅查看全部页面、布局和参考图，建立页面、图框与重复视图范围，再按证据缺口展开高分辨率局部和明细。

区分接线图、接入表、示意图和重复视图，混合页按原图范围划分。独立复核只提供页号或中立范围及授权原图，避免预判和草稿影响观察。""",
    },
    "summary_batch_calls": {
        "title": "摘要优先与批量调用",
        "body": """先批量获取页面、区域、问题组和候选的摘要、计数与定位信息，再只展开存在异常或证据缺口的条目。

同类读图或检查可合并为一次摘要调用，明细按范围和数量按需展开。优先使用确定性工具和任务内已有结果，减少重复调用。""",
    },
    "aggregate_exceptions_incremental_recompute": {
        "title": "异常归并与增量重算",
        "body": """先按根因归并同类异常，记录总量、代表位置和展开入口，再按需查看单条明细。

修正后先确定受影响的区域、路线、接入行或设备字段，只重算受影响产物；有效分类或其他输入变化会使旧结果失效。正式交付前执行独立全量复算，不以阶段缓存代替终验。""",
    },
    "change_strategy_on_no_progress": {
        "title": "无进展时更换策略",
        "body": """连续调用没有新增有效证据、结果不变或重复同一错误时，停止原样重试。

改换查看范围、图像尺度、参数、专业工具或独立调查路径，并记录原方法无进展的依据与下一次改变。失败后保留原因和已核查范围，从缺口继续。""",
    },
    "independent_final_check": {
        "title": "独立终验",
        "body": """正式交付前用独立全量复算与原图独立复核检查全册范围、逐串成员、无向相邻边、设备字段和证据闭合。

复核者从原图形成观察，不接收主智能体候选或共享草稿。模型自述、草稿数量和未调查缺口不能替代原图证据、确定性校验和独立复算。""",
    },
    "access_table_reconciliation": {
        "title": "接入表与图面对账",
        "body": """将接入表中的组串、逆变器、MPPT 和端子逐项对账到图面路径与设备位置。

冲突时保留原始值、候选值、来源位置和差异，不以表格覆盖明确的图面走线。只对已充分核查且无法唯一确定的字段保留未决，并记录原因与非叠加原图引用。""",
    },
    "cross_page_continuation": {
        "title": "跨页续接与重复视图",
        "body": """检查总图、分图、图框重叠区域和跨页续接端点，区分续接、重复视图和独立组串。

只有可追溯的续接证据才合并路径；无法确认时保留候选和缺证位置，避免漏串或重复计入。""",
    },
    "series_edge_order_check": {
        "title": "逐串顺序与相邻边",
        "body": """逐串核对成员集合、几何顺序和相邻串联边，相邻边按无向集合比较，整串反向等价。

成员已确认而顺序缺证时保留成员集合和顺序缺口，不凭空生成相邻边；设备接入字段分别标注 confirmed、inferred 或 unresolved。""",
    },
    "unresolved_field_closure": {
        "title": "未决字段闭合",
        "body": """对已穷尽调查仍无法唯一确定的字段，保留可支持候选、具体原因和覆盖问题位置的非叠加原图引用。

每个字段独立判定，不能由一个字段的确认推断同串其他字段。未核查、计算错误、工具失败或超时不属于可延后处理。""",
    },
    "task_scope_isolation": {
        "title": "任务范围隔离",
        "body": """每个任务只使用本册原图、指定参考图和可追溯到这些输入的本次分析结果。

站点历史答案、评测真值、其他站点数据和旧草稿不得带入当前册。可复用的经验仅限通用方法，图层、比例、字形、编号规则和具体答案由本册证据确定。""",
    },
}

PROBLEM_METHODS: dict[str, tuple[str, ...]] = {
    "ambiguous_calibration": ("hierarchical_image_review", "change_strategy_on_no_progress"),
    "budget_exceeded": ("summary_batch_calls", "change_strategy_on_no_progress"),
    "count_mismatch": ("record_string_count",),
    "declared_total_mismatch": ("record_string_count",),
    "string_coverage": ("record_string_count", "independent_final_check"),
    "missing_label": ("figure_first_evidence", "hierarchical_image_review"),
    "no_labels": ("hierarchical_image_review",),
    "missing_route": ("figure_first_evidence",),
    "missing_path": ("figure_first_evidence",),
    "path_gap": ("figure_first_evidence", "cross_page_continuation"),
    "duplicate_view_conflict": ("cross_page_continuation",),
    "invalid_continuation": ("cross_page_continuation",),
    "duplicate_route": ("cross_page_continuation",),
    "access_row_missing": ("access_table_reconciliation",),
    "access_row_unmatched": ("access_table_reconciliation",),
    "access_table_conflict": ("access_table_reconciliation",),
    "access_table_count_conflict": ("access_table_reconciliation", "record_string_count"),
    "shared_access_row": ("access_table_reconciliation",),
    "missing_inverter": ("access_table_reconciliation",),
    "inferred_inverter": ("access_table_reconciliation",),
    "missing_mppt": ("access_table_reconciliation",),
    "inferred_mppt": ("access_table_reconciliation",),
    "missing_terminal": ("access_table_reconciliation",),
    "inferred_terminal": ("access_table_reconciliation",),
    "terminal_conflict": ("access_table_reconciliation",),
    "membership_only": ("series_edge_order_check",),
    "missing_sequence": ("series_edge_order_check",),
    "membership_inconsistency": ("series_edge_order_check",),
    "order_inconsistency": ("series_edge_order_check",),
    "edge_inconsistency": ("series_edge_order_check",),
    "series_index_mismatch": ("series_edge_order_check",),
    "module_string_mismatch": ("series_edge_order_check",),
    "unassigned_module": ("figure_first_evidence", "series_edge_order_check"),
    "station_unassigned": ("task_scope_isolation",),
    "unit_failed": ("hierarchical_image_review", "change_strategy_on_no_progress"),
    "unclassified": ("hierarchical_image_review", "change_strategy_on_no_progress"),
    "no_calibration": ("hierarchical_image_review",),
    "source_changed": ("task_scope_isolation",),
    "source_outside_workspace": ("task_scope_isolation",),
    "stale_version": ("task_scope_isolation", "aggregate_exceptions_incremental_recompute"),
    "workspace_revision_mismatch": ("aggregate_exceptions_incremental_recompute",),
    "unresolved": ("unresolved_field_closure",),
}

_CANDIDATE_INPUT_FIELDS = frozenset({
    "schema_version", "method_id", "problem_types", "source_task_ids", "source_sample_ids",
})
_SAMPLE_FIELDS = frozenset({"sample_id", "task_id", "predicted", "truth", "module_map", "module_tolerance"})
_STATUS_FIELDS = {
    "inverter_id": "inverter_status",
    "mppt": "mppt_status",
    "terminal": "terminal_status",
}
_VERIFIED_FIELDS = frozenset({
    "schema_version", "kind", "method_id", "candidate_id", "report_sha256",
    "skill_sha256", "reviewed_by", "rule_version",
})
_LEGACY_VERIFIED_FIELDS = _VERIFIED_FIELDS - {"rule_version"}


def _canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _sha256_json(value: Any) -> str:
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _skill_name(method_id: str) -> str:
    return f"experience-{method_id.replace('_', '-')}"


def _skill_path(method_id: str) -> str:
    return f"{SKILL_SOURCE}{_skill_name(method_id)}/SKILL.md"


def _skill_body(method_id: str) -> str:
    entry = METHOD_LIBRARY[method_id]
    return (
        f"---\nname: {_skill_name(method_id)}\ndescription: {entry['title']}\n---\n\n"
        f"{entry['body'].strip()}\n"
    )


def _read_json(path: Path, label: str) -> Any:
    try:
        return read_json(path)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{label} is not readable JSON") from exc


def _read_object(path: Path, label: str) -> dict[str, Any]:
    data = _read_json(path, label)
    if not isinstance(data, dict):
        raise ValueError(f"{label} must be a JSON object")
    return data


def _safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ValueError(f"{label} must be a safe identifier")
    return value


def _identifier_list(value: Any, label: str, pattern: re.Pattern[str]) -> list[str]:
    items = [] if value is None else value
    if not isinstance(items, (list, tuple)) or len(items) > _MAX_LIST_ITEMS:
        raise ValueError(f"{label} must be a bounded identifier list")
    if any(not isinstance(item, str) or not pattern.fullmatch(item) for item in items):
        raise ValueError(f"{label} contains an invalid identifier")
    return sorted(set(items))


def _build_candidate(
    method_id: str,
    problem_types: list[str],
    source_task_hashes: list[str],
    source_sample_hashes: list[str],
) -> dict[str, Any]:
    identity = {
        "method_id": method_id,
        "problem_types": problem_types,
        "source_task_hashes": source_task_hashes,
        "source_sample_hashes": source_sample_hashes,
    }
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "candidate",
        "candidate_id": f"cand_{_sha256_json(identity)[:24]}",
        **identity,
    }


def _candidate_document(payload: Mapping[str, Any]) -> dict[str, Any]:
    if set(payload) - _CANDIDATE_INPUT_FIELDS:
        raise ValueError("candidate contains unsupported fields")
    version = payload.get("schema_version", SCHEMA_VERSION)
    if isinstance(version, bool) or version != SCHEMA_VERSION:
        raise ValueError("unsupported candidate schema version")
    method_id = payload.get("method_id")
    if not isinstance(method_id, str) or method_id not in METHOD_LIBRARY:
        raise ValueError("method_id must be in the generic method vocabulary")
    problem_types = _identifier_list(payload.get("problem_types"), "problem_types", _CODE)
    source_tasks = _identifier_list(payload.get("source_task_ids"), "source_task_ids", _TASK_ID)
    source_samples = _identifier_list(payload.get("source_sample_ids"), "source_sample_ids", _SAFE_ID)
    if not source_tasks and not source_samples:
        raise ValueError("candidate must identify at least one source task or sample")
    return _build_candidate(
        method_id,
        problem_types,
        sorted({_sha256_text(item) for item in source_tasks}),
        sorted({_sha256_text(item) for item in source_samples}),
    )


def _candidate_path(store: Path, candidate_id: str) -> Path:
    if not _CANDIDATE_ID.fullmatch(candidate_id):
        raise ValueError("candidate_id is invalid")
    return store / "candidates" / f"{candidate_id}.json"


def _load_candidate(store: Path, candidate_id: str) -> dict[str, Any]:
    path = _candidate_path(store, candidate_id)
    if not path.is_file():
        raise ValueError("unknown experience candidate")
    raw = _read_object(path, "experience candidate")
    method_id = raw.get("method_id")
    if raw.get("kind") != "candidate" or not isinstance(method_id, str) or method_id not in METHOD_LIBRARY:
        raise ValueError("experience candidate has an invalid structure")
    try:
        expected = _build_candidate(
            raw["method_id"],
            raw["problem_types"],
            raw["source_task_hashes"],
            raw["source_sample_hashes"],
        )
    except (KeyError, TypeError) as exc:
        raise ValueError("experience candidate has an invalid structure") from exc
    if expected != raw:
        raise ValueError("experience candidate does not match its stored identity")
    return raw


def _store_candidate(store: Path, document: dict[str, Any]) -> dict[str, Any]:
    path = _candidate_path(store, document["candidate_id"])
    if path.exists():
        existing = _load_candidate(store, document["candidate_id"])
        if existing != document:
            raise ValueError("experience candidate storage conflict")
        return existing
    write_json_atomic(path, document)
    return document


def import_candidate(store: Path, payload: Mapping[str, Any]) -> dict[str, Any]:
    """Import a finite-vocabulary candidate while hashing all task/sample identifiers."""
    if not isinstance(payload, Mapping):
        raise ValueError("candidate input must be a JSON object")
    return _store_candidate(Path(store), _candidate_document(payload))


def _scan_task_audit(task_dir: Path) -> tuple[set[str], set[str]]:
    audit_path = task_dir / "actions.jsonl"
    if not audit_path.is_file():
        raise ValueError("task audit actions.jsonl is missing")
    task_ids: set[str] = set()
    methods: set[str] = set()
    try:
        with audit_path.open("r", encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, start=1):
                if not line.strip():
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"task audit line {line_number} is invalid JSON") from exc
                if not isinstance(event, dict):
                    raise ValueError(f"task audit line {line_number} must be a JSON object")
                if event.get("tool") == "booklet_bound" and "task_id" in event:
                    task_id = event.get("task_id")
                    if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
                        raise ValueError("task audit contains an invalid task_id")
                    task_ids.add(task_id)
                if event.get("tool") == "independent_review":
                    methods.add("independent_final_check")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError("task audit is unreadable") from exc
    return task_ids, methods


def _task_identity(task_dir: Path, audit_task_ids: set[str]) -> str:
    identities = set(audit_task_ids)
    booklet_path = task_dir / "booklet.json"
    if booklet_path.is_file():
        task_id = _read_object(booklet_path, "task booklet").get("task_id")
        if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
            raise ValueError("task booklet has an invalid task_id")
        identities.add(task_id)
    if _TASK_ID.fullmatch(task_dir.name):
        identities.add(task_dir.name)
    if len(identities) != 1:
        raise ValueError("task directory must contain one consistent task_id")
    return next(iter(identities))


def _task_problem_types(task_dir: Path, task_id: str) -> set[str]:
    issues_path = task_dir / "runs" / task_id / "result" / "issues.json"
    if not issues_path.is_file():
        issues_path = task_dir / "result" / "issues.json"
    if not issues_path.is_file():
        return set()
    issues = _read_object(issues_path, "task issues").get("issues")
    if not isinstance(issues, list) or any(not isinstance(issue, dict) for issue in issues):
        raise ValueError("task issues artifact must contain an issues list")
    return {
        kind for issue in issues
        if isinstance((kind := issue.get("type")), str) and _CODE.fullmatch(kind)
    }


def collect_task_candidates(
    task_dir: Path,
    store: Path,
    *,
    method_ids: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """Create safe candidates from a task audit and its issue type codes."""
    task_dir = Path(task_dir)
    if not task_dir.is_dir():
        raise ValueError("task directory does not exist")
    audit_task_ids, audit_methods = _scan_task_audit(task_dir)
    task_id = _task_identity(task_dir, audit_task_ids)
    problem_types = _task_problem_types(task_dir, task_id)
    if method_ids is None:
        selected = set(audit_methods)
        for kind in problem_types:
            selected.update(PROBLEM_METHODS.get(kind, ()))
    else:
        selected = set(method_ids)
        if any(method not in METHOD_LIBRARY for method in selected):
            raise ValueError("method_ids contains a method outside the generic vocabulary")

    candidates = []
    for method_id in sorted(selected):
        matched = [kind for kind in problem_types if method_id in PROBLEM_METHODS.get(kind, ())]
        candidates.append(import_candidate(Path(store), {
            "method_id": method_id,
            "problem_types": matched or sorted(problem_types),
            "source_task_ids": [task_id],
            "source_sample_ids": [],
        }))
    return candidates


def _load_samples(samples_path: Path) -> list[dict[str, Any]]:
    if not samples_path.is_file():
        raise ValueError("independent regression samples file is missing")
    raw = _read_json(samples_path, "independent regression samples")
    if isinstance(raw, dict):
        if set(raw) - {"schema_version", "samples"} or raw.get("schema_version", SCHEMA_VERSION) != SCHEMA_VERSION:
            raise ValueError("regression samples wrapper is invalid")
        items = raw.get("samples")
    else:
        items = raw
    if not isinstance(items, list) or not items or len(items) > _MAX_SAMPLES:
        raise ValueError("regression samples must be a non-empty bounded list")

    samples: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    seen_tasks: set[str] = set()
    for item in items:
        if not isinstance(item, dict) or set(item) - _SAMPLE_FIELDS:
            raise ValueError("regression sample contains unsupported fields")
        sample_id = _safe_id(item.get("sample_id"), "sample_id")
        task_id = item.get("task_id")
        if (
            not isinstance(task_id, str)
            or not _TASK_ID.fullmatch(task_id)
            or sample_id in seen_ids
            or task_id in seen_tasks
        ):
            raise ValueError("regression sample task_id/sample_id is invalid or duplicated")
        seen_ids.add(sample_id)
        seen_tasks.add(task_id)
        predicted, truth = item.get("predicted"), item.get("truth")
        if not isinstance(predicted, dict) or not isinstance(truth, dict):
            raise ValueError("regression sample predicted and truth must be objects")
        predicted_strings = predicted.get("strings")
        if not isinstance(predicted.get("modules"), dict) or not predicted["modules"] or not (
            isinstance(predicted_strings, list) and predicted_strings
        ):
            raise ValueError("regression sample predicted must contain real modules and strings")
        truth_modules, truth_strings = truth.get("modules"), truth.get("strings")
        if not isinstance(truth_modules, list) or not truth_modules or not isinstance(truth_strings, list) or not truth_strings:
            raise ValueError("regression sample truth must contain at least one module and string")
        if any(
            not isinstance(row, dict)
            or not isinstance(row.get("module_ids"), list)
            or not row["module_ids"]
            for row in truth_strings
        ):
            raise ValueError("regression sample truth strings must reference modules")
        module_map = item.get("module_map")
        if module_map is not None and (
            not isinstance(module_map, dict)
            or any(not isinstance(key, str) or not isinstance(value, str) for key, value in module_map.items())
        ):
            raise ValueError("sample module_map must map strings to strings")
        tolerance = item.get("module_tolerance", 5.0)
        if isinstance(tolerance, bool) or not isinstance(tolerance, (int, float)):
            raise ValueError("sample module_tolerance must be a finite nonnegative number")
        tolerance = float(tolerance)
        if not math.isfinite(tolerance) or tolerance < 0:
            raise ValueError("sample module_tolerance must be a finite nonnegative number")
        samples.append({
            "sample_id": sample_id,
            "task_id": task_id,
            "predicted": predicted,
            "truth": truth,
            "module_map": module_map,
            "module_tolerance": tolerance,
        })
    return samples


def _check_isolation(candidate: Mapping[str, Any], samples: Sequence[Mapping[str, Any]]) -> None:
    source = set(candidate["source_task_hashes"]) | set(candidate["source_sample_hashes"])
    for sample in samples:
        if {
            _sha256_text(sample["task_id"]),
            _sha256_text(sample["sample_id"]),
        } & source:
            raise ValueError("independent regression samples overlap candidate source")


def _declared_status_fields(predicted: Mapping[str, Any]) -> frozenset[str]:
    electrical = predicted.get("electrical_topology")
    if not isinstance(electrical, Mapping):
        return frozenset()
    connections = electrical.get("string_connections")
    if not isinstance(connections, list):
        return frozenset()
    string_ids = {row.get("string_id") for row in predicted["strings"]}
    rows = [
        row for row in connections
        if isinstance(row, Mapping) and row.get("string_id") in string_ids
    ]
    return frozenset(
        field for field, status_key in _STATUS_FIELDS.items()
        if any(status_key in row for row in rows)
    )


def _member_refs_valid(
    values: Any,
    module_ids: set[Any],
    claimed: set[Any] | None = None,
) -> bool:
    if not isinstance(values, (list, tuple)):
        return False
    try:
        unique = set(values)
    except TypeError:
        return False
    if len(unique) != len(values) or not unique <= module_ids:
        return False
    if claimed is not None:
        if claimed & unique:
            return False
        claimed.update(unique)
    return True


def _edge_refs_valid(edges: Any, module_ids: set[Any]) -> bool:
    if edges is None:
        return True
    if not isinstance(edges, (list, tuple)):
        return False
    seen = set()
    for edge in edges:
        if not isinstance(edge, (list, tuple)) or len(edge) != 2:
            return False
        first, second = edge
        try:
            if first == second or first not in module_ids or second not in module_ids:
                return False
            pair = frozenset((first, second))
        except TypeError:
            return False
        if pair in seen:
            return False
        seen.add(pair)
    return True


def _component_refs_valid(sample: Mapping[str, Any]) -> bool:
    predicted, truth = sample["predicted"], sample["truth"]
    predicted_ids = set(predicted["modules"])
    truth_module_ids = [row["id"] for row in truth["modules"]]
    truth_ids = set(truth_module_ids)
    if len(truth_ids) != len(truth_module_ids):
        return False
    truth_claimed = set()
    for row in truth["strings"]:
        if not _member_refs_valid(row["module_ids"], truth_ids, truth_claimed):
            return False
        if not _edge_refs_valid(row.get("edges"), truth_ids):
            return False
    predicted_claimed = set()
    for row in predicted["strings"]:
        if not _member_refs_valid(row["member_ids"], predicted_ids, predicted_claimed):
            return False
        ordered = row.get("ordered_module_ids")
        if ordered is not None and not _member_refs_valid(ordered, predicted_ids):
            return False
        if not _edge_refs_valid(row.get("edges"), predicted_ids):
            return False
    return True


def _metrics_pass(
    metrics: Mapping[str, Any],
    *,
    declared_status_fields: frozenset[str] | None = None,
) -> bool:
    modules, strings, fields = metrics.get("modules"), metrics.get("strings"), metrics.get("fields")
    if not isinstance(modules, dict) or not isinstance(strings, dict) or not isinstance(fields, dict):
        return False
    if modules.get("f1") != 1.0 or strings.get("member_f1") != 1.0:
        return False
    if (strings.get("edge_truth") or strings.get("edge_predicted")) and strings.get("edge_f1") != 1.0:
        return False
    if (modules.get("duplicate_truth_ids")
            or modules.get("unknown_predicted_member_refs")
            or modules.get("unknown_truth_member_refs")):
        return False
    if not all(
        counts.get("accuracy") == 1.0
        for counts in fields.values()
        if isinstance(counts, dict) and counts.get("evaluated", 0) > 0
    ):
        return False
    strict_fields = _STATUS_FIELDS if declared_status_fields is None else declared_status_fields
    if strict_fields:
        full_truth = metrics.get("full_truth")
        full_fields = full_truth.get("fields") if isinstance(full_truth, dict) else None
        if not isinstance(full_fields, dict):
            return False
        for name in strict_fields:
            counts = full_fields.get(name)
            if not isinstance(counts, dict):
                return False
            if counts.get("annotated", 0) > 0 and counts.get("accuracy") != 1.0:
                return False
    return True


def _redact_metric_ids(metrics: Mapping[str, Any]) -> dict[str, Any]:
    """Keep topology_eval structure while hashing unmatched identifiers."""
    result = deepcopy(metrics)
    for section, key in (
        ("modules", "unmatched_predicted"),
        ("modules", "unmatched_truth"),
        ("modules", "duplicate_truth_ids"),
        ("strings", "unmatched_predicted_ids"),
        ("strings", "unmatched_truth_ids"),
    ):
        values = result.get(section, {}).get(key)
        if isinstance(values, list):
            result[section][key] = sorted(_sha256_text(str(value)) for value in values)
    return result


def _evaluate_samples(candidate: Mapping[str, Any], samples: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    rows = []
    for index, sample in enumerate(samples, start=1):
        try:
            metrics = evaluate_topology(
                sample["predicted"],
                sample["truth"],
                module_map=sample["module_map"],
                module_tolerance=sample["module_tolerance"],
            )
        except (AttributeError, KeyError, IndexError, TypeError, ValueError, ZeroDivisionError) as exc:
            raise ValueError(
                f"regression sample {index} is invalid for topology_eval ({type(exc).__name__})"
            ) from exc
        rows.append({
            "input_sha256": _sha256_json(sample),
            "metrics": _redact_metric_ids(metrics),
            "passed": (
                _metrics_pass(
                    metrics,
                    declared_status_fields=_declared_status_fields(sample["predicted"]),
                )
                and _component_refs_valid(sample)
            ),
        })
    return {
        "schema_version": SCHEMA_VERSION,
        "kind": "independent_regression",
        "rule_version": _RULE_VERSION,
        "candidate_id": candidate["candidate_id"],
        "method_id": candidate["method_id"],
        "thresholds": dict(_THRESHOLDS),
        "samples": rows,
        "passed": all(row["passed"] for row in rows),
    }


def _report_path(store: Path, candidate_id: str) -> Path:
    _candidate_path(store, candidate_id)
    return store / "reports" / f"{candidate_id}.json"


def verify_candidate(store: Path, candidate_id: str, samples_path: Path) -> dict[str, Any]:
    """Score a candidate on isolated independent samples using topology_eval."""
    store = Path(store)
    candidate = _load_candidate(store, candidate_id)
    samples = _load_samples(Path(samples_path))
    _check_isolation(candidate, samples)
    report = _evaluate_samples(candidate, samples)
    write_json_atomic(_report_path(store, candidate_id), report)
    return report


def promote_candidate(
    store: Path,
    candidate_id: str,
    samples_path: Path,
    reviewed_by: str,
    *,
    report_path: Path | None = None,
) -> dict[str, Any]:
    """Promote only after fresh topology_eval recomputation and explicit review."""
    store = Path(store)
    candidate = _load_candidate(store, candidate_id)
    reviewer = _safe_id(reviewed_by, "reviewed_by")
    samples = _load_samples(Path(samples_path))
    _check_isolation(candidate, samples)
    path = Path(report_path) if report_path is not None else _report_path(store, candidate_id)
    if not path.is_file():
        raise ValueError("independent regression report is missing")
    supplied = _read_object(path, "independent regression report")
    recomputed = _evaluate_samples(candidate, samples)
    if supplied != recomputed:
        raise ValueError("independent regression report does not match fresh topology_eval")
    if not recomputed["passed"]:
        raise ValueError("independent regression did not pass")

    method_id = candidate["method_id"]
    record = {
        "schema_version": SCHEMA_VERSION,
        "kind": "verified_experience",
        "method_id": method_id,
        "candidate_id": candidate["candidate_id"],
        "report_sha256": _sha256_json(recomputed),
        "rule_version": _RULE_VERSION,
        "skill_sha256": _sha256_text(_skill_body(method_id)),
        "reviewed_by": reviewer,
    }
    verified_path = store / "verified" / f"{method_id}.json"
    if verified_path.exists():
        existing = _read_object(verified_path, "verified experience")
        if existing == record:
            return record
        if (
            not _verified_record_structure(existing, method_id)
            or (
                existing.get("skill_sha256") == record["skill_sha256"]
                and existing.get("rule_version") == record["rule_version"]
            )
        ):
            raise ValueError("method already has a different verified experience")
    write_json_atomic(verified_path, record)
    return record


def _verified_record_structure(record: Any, stem: str) -> bool:
    if not isinstance(record, dict) or set(record) not in (_VERIFIED_FIELDS, _LEGACY_VERIFIED_FIELDS):
        return False
    method_id = record.get("method_id")
    if (
        method_id != stem
        or not isinstance(method_id, str)
        or method_id not in METHOD_LIBRARY
        or record.get("schema_version") != SCHEMA_VERSION
        or record.get("kind") != "verified_experience"
    ):
        return False
    rule_version = record.get("rule_version")
    if "rule_version" in record and (
        isinstance(rule_version, bool) or not isinstance(rule_version, int) or rule_version < 1
    ):
        return False
    return all(
        isinstance(record.get(key), str) and record[key]
        for key in ("candidate_id", "report_sha256", "skill_sha256", "reviewed_by")
    )


def _valid_verified_record(record: Any, stem: str) -> bool:
    return (
        _verified_record_structure(record, stem)
        and set(record) == _VERIFIED_FIELDS
        and record.get("rule_version") == _RULE_VERSION
        and record["skill_sha256"] == _sha256_text(_skill_body(stem))
    )


def load_verified_experience(directory: Path | None) -> dict[str, str]:
    """Load verified methods as SDK-discoverable ``/skills/<skill>/SKILL.md`` entries."""
    if directory is None:
        return {}
    root = Path(directory)
    if not root.is_dir():
        return {}
    verified = root / "verified"
    entries_root = verified if verified.is_dir() else root
    try:
        resolved_root = entries_root.resolve()
        entries = sorted(entries_root.iterdir())
    except OSError:
        return {}
    result: dict[str, str] = {}
    for entry in entries:
        if entry.is_symlink() or not entry.is_file() or entry.suffix != ".json":
            continue
        try:
            entry.resolve().relative_to(resolved_root)
            record = read_json(entry)
        except (OSError, ValueError):
            continue
        if not _valid_verified_record(record, entry.stem):
            continue
        method_id = record["method_id"]
        result[_skill_path(method_id)] = _skill_body(method_id)
    return result


def _json_output(value: Mapping[str, Any]) -> None:
    json.dump(value, sys.stdout, ensure_ascii=False, sort_keys=True)
    sys.stdout.write("\n")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Controlled generic experience for PV topology agents")
    commands = parser.add_subparsers(dest="command", required=True)
    collect = commands.add_parser("collect", help="Create candidate proposals from one task audit")
    collect.add_argument("--store", required=True, type=Path)
    collect.add_argument("--task-dir", required=True, type=Path)
    collect.add_argument("--method-id", action="append", choices=sorted(METHOD_LIBRARY))
    imported = commands.add_parser("import", help="Import one finite-vocabulary candidate JSON")
    imported.add_argument("--store", required=True, type=Path)
    imported.add_argument("--input", required=True, type=Path)
    verify = commands.add_parser("verify", help="Run independent samples with topology_eval")
    verify.add_argument("--store", required=True, type=Path)
    verify.add_argument("--candidate-id", required=True)
    verify.add_argument("--samples", required=True, type=Path)
    promote = commands.add_parser("promote", help="Promote after verified regression and review")
    promote.add_argument("--store", required=True, type=Path)
    promote.add_argument("--candidate-id", required=True)
    promote.add_argument("--samples", required=True, type=Path)
    promote.add_argument("--reviewed-by", required=True)
    promote.add_argument("--report", type=Path)
    return parser


def _dispatch(args: argparse.Namespace) -> int:
    if args.command == "collect":
        candidates = collect_task_candidates(args.task_dir, args.store, method_ids=args.method_id)
        _json_output({"candidate_ids": [item["candidate_id"] for item in candidates], "count": len(candidates)})
        return 0
    if args.command == "import":
        candidate = import_candidate(args.store, _read_object(args.input, "candidate input"))
        _json_output({
            "candidate_id": candidate["candidate_id"], "method_id": candidate["method_id"], "status": "candidate",
        })
        return 0
    if args.command == "verify":
        report = verify_candidate(args.store, args.candidate_id, args.samples)
        _json_output({
            "candidate_id": args.candidate_id,
            "passed": report["passed"],
            "report": f"reports/{args.candidate_id}.json",
            "samples": len(report["samples"]),
        })
        return 0 if report["passed"] else 1
    if args.command == "promote":
        record = promote_candidate(
            args.store, args.candidate_id, args.samples, args.reviewed_by, report_path=args.report,
        )
        _json_output({
            "candidate_id": record["candidate_id"],
            "method_id": record["method_id"],
            "reviewed_by": record["reviewed_by"],
            "skill_path": _skill_path(record["method_id"]),
            "status": "verified",
        })
        return 0
    raise ValueError("unknown command")


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return _dispatch(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"error: operation failed ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
