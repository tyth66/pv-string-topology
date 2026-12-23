"""Workspace adapter for domain acceptance summaries."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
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


def acceptance_for_root(
    root: str | Path,
    *,
    booklet_ids: Iterable[str] | None = None,
    max_groups: int = MAX_MISSING_GROUPS,
) -> dict[str, Any] | None:
    """Compute acceptance summary for a booklet or station workspace root."""
    base = Path(root)
    single = _booklet_acceptance(base, max_groups=max_groups)
    if single is not None:
        return single
    booklets_dir = base / "booklets"
    if booklet_ids is not None:
        expected = list(dict.fromkeys(item for item in booklet_ids if isinstance(item, str) and item))
        if not expected:
            return None
    elif booklets_dir.is_dir():
        expected = [child.name for child in sorted(booklets_dir.iterdir()) if child.is_dir()]
        if not expected:
            return None
    else:
        return None
    reports: dict[str, dict[str, Any]] = {}
    missing_booklets: list[str] = []
    for booklet_id in expected:
        report = _booklet_acceptance(booklets_dir / booklet_id, max_groups=max_groups)
        if report is None:
            missing_booklets.append(booklet_id)
            reports[booklet_id] = {"state": "missing", "review_complete": False}
        else:
            reports[booklet_id] = report
    present = [report for report in reports.values() if report.get("state") != "missing"]
    if not present:
        return {
            "required_fields": 0, "reviewed_fields": 0, "confirmed_fields": 0,
            "inferred_fields": 0, "unresolved_fields": 0, "missing_fields": 0,
            "review_complete": False, "affected_strings": 0, "open_issues": 0,
            "booklets_total": len(expected), "booklets_reported": 0,
            "missing_booklets": missing_booklets, "missing": [],
            "missing_group_count": 0, "booklets": reports,
        }
    progress_path = base / "station_progress.json"
    progress_rows: dict[str, Any] = {}
    if missing_booklets and progress_path.is_file():
        try:
            raw_progress = json.loads(progress_path.read_bytes())
        except (OSError, ValueError, TypeError):
            raw_progress = None
        if isinstance(raw_progress, dict) and isinstance(raw_progress.get("booklets"), dict):
            progress_rows = raw_progress["booklets"]
    if missing_booklets and progress_rows:
        versions: dict[str, list[str]] = {}
        for booklet_id in expected:
            report = reports.get(booklet_id)
            if not report or report.get("state") == "missing":
                continue
            row = progress_rows.get(booklet_id)
            version = row.get("version") if isinstance(row, dict) else None
            if isinstance(version, str) and version:
                versions.setdefault(version, []).append(booklet_id)
        remaining = []
        for booklet_id in missing_booklets:
            row = progress_rows.get(booklet_id)
            version = row.get("version") if isinstance(row, dict) and row.get("status") == "completed" else None
            covering = versions.get(version) if isinstance(version, str) else None
            if covering:
                reports[booklet_id] = {
                    "state": "covered", "version": version, "covered_by": sorted(covering),
                    "review_complete": all(reports[item].get("review_complete") for item in covering),
                }
            else:
                remaining.append(booklet_id)
        missing_booklets = remaining
        present = [report for report in reports.values() if report.get("state") != "missing"]
    numeric = (
        "required_fields", "reviewed_fields", "confirmed_fields", "inferred_fields",
        "unresolved_fields", "missing_fields", "affected_strings", "open_issues",
    )
    totals = {key: sum(int(report.get(key) or 0) for report in present) for key in numeric}
    missing_details: list[dict[str, Any]] = []
    for booklet_id, report in reports.items():
        if report.get("state") == "missing":
            continue
        for item in report.get("missing") or []:
            missing_details.append({"booklet_id": booklet_id, **item})
    missing_details.sort(key=lambda item: (str(item.get("booklet_id")), str(item.get("unit_id")), str(item.get("label"))))
    group_count = sum(int(report.get("missing_group_count") or 0) for report in present)
    return {
        **totals,
        "review_complete": not missing_booklets and all(bool(report.get("review_complete")) for report in present),
        "missing": missing_details[:max_groups],
        "missing_group_count": group_count,
        **({"missing_truncated": True} if group_count > max_groups else {}),
        "booklets_total": len(expected), "booklets_reported": len(present),
        "missing_booklets": missing_booklets,
        "booklets": reports,
    }
