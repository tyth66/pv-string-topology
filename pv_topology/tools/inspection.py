"""Read neutral drawing primitives and measured parameter choices before classification."""

import json
from pathlib import Path

from pv_topology.extract.calibration import candidates
from pv_topology.extract.region_extraction import source_ref
from pv_topology.extract.sources import CAD_TYPES, cad_entity, load_dxf_document, load_pdf_page
from pv_topology.workflow.issues import json_size
from pv_topology.workflow.units import _bounds, _plan_region
from pv_topology.workspace import TaskStore

from .regions import source_errors


def record_page(records, offset=0, limit=50, fragment=0):
    """Bound tool replies by row count and bytes, including a lossless large-record fallback."""
    if any(type(value) is not int or value < 0 for value in (offset, limit, fragment)) or not 1 <= limit <= 200:
        raise ValueError("Use nonnegative offset and fragment, and limit in 1..200.")
    page = []
    size = 0
    for index, record in enumerate(records):
        if index < offset:
            continue
        length = json_size(record)
        if not page and length > 30000:
            encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            start = fragment * 4000
            if start >= len(encoded):
                raise ValueError("Unknown record fragment.")
            more = start + 4000 < len(encoded)
            return {"offset": offset, "fragment": fragment, "json_fragment": encoded[start:start + 4000],
                    "next_fragment": fragment + 1 if more else None, "next_offset": offset if more else offset + 1}
        if fragment:
            raise ValueError("Only oversized records have fragments.")
        if len(page) >= limit or size + length > 30000:
            return {"offset": offset, "records": page, "next_offset": index}
        page.append(record)
        size += length
    return {"offset": offset, "records": page, "next_offset": None}


def _original(store, task_id, unit_id):
    task = store.read_task(task_id)
    ledger = store.read_artifact(task_id, "units")
    unit = next((item for item in ledger["units"] if item["unit_id"] == unit_id), None)
    if not unit:
        raise ValueError(f"Unknown unit_id {unit_id!r}")
    source_id = unit["source_ref"]["source_id"]
    info = task["sources"][source_id]
    errors = source_errors({"sources": {source_id: info}})
    if errors:
        raise ValueError(errors[source_id])
    return unit, Path(info["drawing"])


def _intersects(box, bounds):
    return (box[0] <= bounds[2] and box[2] >= bounds[0]
            and box[1] <= bounds[3] and box[3] >= bounds[1])


def _entities(drawing, layout, kind, bounds, layers):
    from ezdxf import bbox

    document, _ = load_dxf_document(drawing)
    for entity in document.layout(layout):
        entity_type = entity.dxftype()
        if entity_type not in CAD_TYPES or (layers and entity.dxf.layer not in layers):
            continue
        if (entity_type in ("TEXT", "MTEXT")) != (kind == "text"):
            continue
        if bounds:
            extent = bbox.extents([entity], fast=True)
            if not extent.has_data:
                continue
            box = [extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y]
            if not _intersects(box, bounds):
                continue
        yield cad_entity(entity)


def query_primitives(store: TaskStore, task_id: str, unit_id: str, kind: str, bounds=None,
                     layers=None, offset=0, limit=50, fragment=0) -> dict:
    """Read raw text or geometry in display points or drawing XY, without adding a view."""
    if kind not in ("text", "geometry"):
        raise ValueError("Use kind=text or geometry.")
    bounds = _bounds(bounds, unit_id)
    with store.lock(task_id):
        unit, drawing = _original(store, task_id, unit_id)
        ref = source_ref({**unit["source_ref"], "unit_id": unit_id, "bounds": bounds})
        if unit["kind"] == "page":
            if layers:
                raise ValueError("Layer filters apply to CAD layouts.")
            page = load_pdf_page(drawing, ref["page"])
            items = page["words" if kind == "text" else "paths"]
            records = (item for item in items if not bounds or _intersects(item["bbox_pt"], bounds))
        else:
            records = _entities(drawing, ref["layout"], kind, bounds, layers)
        return {"source_ref": ref, "kind": kind, **record_page(records, offset, limit, fragment)}


def calibrate_region(store: TaskStore, task_id: str, unit_id: str, bounds=None, mode=None,
                     offset=0, limit=50, fragment=0) -> dict:
    """Measure wiring parameter candidates on any page or layout before deciding its role."""
    with store.lock(task_id):
        unit, drawing = _original(store, task_id, unit_id)
        modes = ("pdf",) if unit["kind"] == "page" else ("cad_polyline", "cad_segmented")
        if mode is not None and mode not in modes:
            raise ValueError(f"Use mode in {modes} for this unit.")
        region = _plan_region(unit, {"decision": "extract"}, {"role": "wiring", "bounds": bounds}, {}, set())
        region["mode"] = mode
        choices = candidates(drawing, region)
        ref = source_ref(region)
        ref.pop("region_id")
        return {"source_ref": ref, **record_page(choices, offset, limit, fragment)}
