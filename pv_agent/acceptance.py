"""Structured acceptance progress for booklet workspaces."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from pv_topology.contracts.confirmations import (
    prune_stale_relation_decisions,
    required_relation_decisions,
    unique_decisions,
)
from pv_topology.workspace import TaskStore

from . import confirmations
from .booklet_review import _batches, _pack


logger = logging.getLogger(__name__)
MAX_MISSING_GROUPS = 50


def booklet_acceptance(store: TaskStore, task_id: str, *, max_groups: int = MAX_MISSING_GROUPS) -> dict[str, Any]:
    """Return required, confirmed and missing relation confirmations for one booklet."""
    topology = store.read_artifact(task_id, "topology")
    ledger = store.read_artifact(task_id, "units")
    result = store.read_artifact(task_id, "result")
    document = prune_stale_relation_decisions(
        confirmations.load_document(store, task_id), topology, ledger=ledger,
    )
    done = set(unique_decisions(document))
    required = set(required_relation_decisions(topology))
    confirmed = required & done
    missing = required - done
    details: list[dict[str, Any]] = []
    affected: set[str] = set()
    seen: set[tuple[Any, str]] = set()
    strings = {
        row["string_uid"]: row.get("string_id")
        for row in topology.get("strings") or []
        if isinstance(row, dict) and isinstance(row.get("string_uid"), str)
    }
    if missing:
        for unit_id, records in _batches(_pack(topology), done, by_inverter=True):
            for facts, fields in records:
                group_fields: list[str] = []
                group_targets: list[str] = []
                for row, field in fields:
                    key = (row.get("uid"), field)
                    if key not in missing or key in seen:
                        continue
                    seen.add(key)
                    group_fields.append(field)
                    target = row.get("uid")
                    if isinstance(target, str) and target not in group_targets:
                        group_targets.append(target)
                    string_uid = row.get("string_uid")
                    string_id = strings.get(string_uid)
                    if string_id:
                        affected.add(string_id)
                if group_fields:
                    details.append({
                        "unit_id": unit_id,
                        "label": facts[0] if facts else None,
                        "bbox": list(facts[1]) if len(facts) > 1 and isinstance(facts[1], (list, tuple)) else None,
                        "fields": group_fields,
                        "targets": group_targets,
                    })
    details.sort(key=lambda item: (str(item["unit_id"]), str(item["label"]), str(item["targets"])))
    reported = details[:max_groups]
    open_issues = int(result.get("open_issues") or 0)
    return {
        "required_fields": len(required),
        "confirmed_fields": len(confirmed),
        "missing_fields": len(missing),
        "affected_strings": len(affected),
        "open_issues": open_issues,
        "recoverable": bool(missing or open_issues),
        "missing": reported,
        **({"missing_truncated": True, "missing_group_count": len(details)} if len(details) > max_groups else {}),
    }


def _booklet_acceptance(root: Path, *, max_groups: int = MAX_MISSING_GROUPS) -> dict[str, Any] | None:
    path = root / "booklet.json"
    if not path.is_file():
        return None
    try:
        task_id = json.loads(path.read_bytes())["task_id"]
        return booklet_acceptance(TaskStore(root), task_id, max_groups=max_groups)
    except (OSError, ValueError, KeyError, TypeError) as error:
        logger.warning("Could not compute acceptance for %s: %s", root, type(error).__name__)
        return None


def acceptance_for_root(root: str | Path, *, max_groups: int = MAX_MISSING_GROUPS) -> dict[str, Any] | None:
    """Compute acceptance summary for a booklet or station workspace root."""
    base = Path(root)
    single = _booklet_acceptance(base, max_groups=max_groups)
    if single is not None:
        return single
    booklets_dir = base / "booklets"
    if not booklets_dir.is_dir():
        return None
    reports: dict[str, dict[str, Any]] = {}
    for child in sorted(booklets_dir.iterdir()):
        if not child.is_dir():
            continue
        report = _booklet_acceptance(child, max_groups=max_groups)
        if report is not None:
            reports[child.name] = report
    if not reports:
        return None
    keys = ("required_fields", "confirmed_fields", "missing_fields", "affected_strings", "open_issues")
    totals = {key: sum(int(report.get(key) or 0) for report in reports.values()) for key in keys}
    missing: list[dict[str, Any]] = []
    for booklet_id, report in reports.items():
        for item in report.get("missing") or []:
            missing.append({"booklet_id": booklet_id, **item})
    missing.sort(key=lambda item: (str(item.get("booklet_id")), str(item.get("unit_id")), str(item.get("label"))))
    return {
        **totals,
        "recoverable": any(bool(report.get("recoverable")) for report in reports.values()),
        "missing": missing[:max_groups],
        **({"missing_truncated": True, "missing_group_count": len(missing)} if len(missing) > max_groups else {}),
        "booklets": reports,
    }
