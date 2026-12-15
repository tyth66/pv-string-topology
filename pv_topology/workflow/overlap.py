"""Overlap evidence selection shared by workflow automation."""

from __future__ import annotations

from typing import Any, Callable

from pv_topology.contracts.geometry import as_bbox, same_bbox
from pv_topology.workspace import TaskStore


def overlap_review_from_ledger(task_id: str, full_views: dict[str, tuple[bytes, dict]], *,
                               store: TaskStore, review_pages: Callable[[str, dict[str, int]], Any]) -> Any:
    task = store.read_task(task_id)
    drawing = task.get("drawing")
    if not isinstance(drawing, str) or not drawing.lower().endswith(".pdf"):
        return None
    ledger = store.read_artifact(task_id, "units")
    decisions = ledger.get("decisions") or {}
    pages: dict[str, int] = {}
    for unit in ledger.get("units") or []:
        if unit.get("kind") != "page":
            continue
        source_ref = unit.get("source_ref") or {}
        if source_ref.get("source_id", "main") != "main" or "page" not in source_ref:
            continue
        unit_id = unit.get("unit_id")
        entry = decisions.get(unit_id) or {}
        if (entry.get("decision") not in ("extract", "reference")
                or "wiring" not in (entry.get("roles") or []) or entry.get("duplicate_of")):
            continue
        full = full_views.get(unit_id)
        full_bbox = as_bbox((full[1].get("source_ref") or {}).get("bbox")) if full else None
        wiring = [region for region in (entry.get("regions") or [])
                  if isinstance(region, dict) and region.get("role") == "wiring"]
        if wiring and (full_bbox is None or not all(same_bbox(as_bbox(region.get("bounds")), full_bbox)
                                                    for region in wiring)):
            continue
        pages[unit_id] = int(source_ref["page"])
    if len(pages) < 3:
        return None
    return review_pages(drawing, pages)
