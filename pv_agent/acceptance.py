"""Workspace adapter for domain acceptance summaries."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

from pv_topology.workspace import TaskStore
from pv_topology.workflow.acceptance import MAX_MISSING_GROUPS, acceptance_report

from . import confirmations


logger = logging.getLogger(__name__)


def booklet_acceptance(store: TaskStore, task_id: str, *, max_groups: int = MAX_MISSING_GROUPS) -> dict[str, Any]:
    """Return relation acceptance counts for one booklet workspace."""
    return acceptance_report(
        store.read_artifact(task_id, "topology"),
        store.read_artifact(task_id, "units"),
        confirmations.load_document(store, task_id),
        store.read_artifact(task_id, "result"),
        max_groups=max_groups,
    )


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
    numeric = (
        "required_fields", "reviewed_fields", "confirmed_fields", "inferred_fields",
        "unresolved_fields", "missing_fields", "affected_strings", "open_issues",
    )
    totals = {key: sum(int(report.get(key) or 0) for report in reports.values()) for key in numeric}
    missing: list[dict[str, Any]] = []
    for booklet_id, report in reports.items():
        for item in report.get("missing") or []:
            missing.append({"booklet_id": booklet_id, **item})
    missing.sort(key=lambda item: (str(item.get("booklet_id")), str(item.get("unit_id")), str(item.get("label"))))
    group_count = sum(int(report.get("missing_group_count") or 0) for report in reports.values())
    return {
        **totals,
        "review_complete": all(bool(report.get("review_complete")) for report in reports.values()),
        "missing": missing[:max_groups],
        "missing_group_count": group_count,
        **({"missing_truncated": True} if group_count > max_groups else {}),
        "booklets": reports,
    }
