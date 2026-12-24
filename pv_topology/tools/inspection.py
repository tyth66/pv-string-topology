"""Read neutral drawing primitives and measured parameter choices before classification."""

from typing import Any
from collections import Counter, defaultdict
from copy import deepcopy
import json
from pathlib import Path

from pv_topology.contracts.geometry import as_bbox, bbox_iou
from pv_topology.extract.calibration import candidates
from pv_topology.extract.access.pdf_tables import (
    RASTER_ACCESS_FRACTION, native_access_search, raster_page_access, raster_region_fraction,
)
from pv_topology.extract.region_extraction import source_ref
from pv_topology.extract.sources import (
    CAD_TYPES, _load_pdf_page_readonly, cad_entity, load_dxf_document,
)
from pv_topology.workflow.issues import json_size
from pv_topology.workflow.units import _bounds, _plan_region
from pv_topology.workspace import TaskStore

from .regions import source_errors


def record_page(records, offset=0, limit=50, fragment=0):
    """Bound tool replies by row count and bytes, including a lossless large-record fallback."""
    if any(type(value) is not int or value < 0 for value in (offset, limit, fragment)) or not 1 <= limit <= 200:
        raise ValueError("Use nonnegative offset and fragment, and limit in 1..200.")
    page: list[Any] = []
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
        box = None
        if bounds or kind == "text":
            extent = bbox.extents([entity], fast=True)
            if extent.has_data:
                box = [extent.extmin.x, extent.extmin.y, extent.extmax.x, extent.extmax.y]
            if bounds and (box is None or not _intersects(box, bounds)):
                continue
        record = cad_entity(entity)
        if kind == "text" and box is not None:
            record["text_bbox"] = box
        yield record


def query_primitives(store: TaskStore, task_id: str, unit_id: str, kind: str, bounds=None,
                     layers=None, offset=0, limit=50, fragment=0) -> dict:
    """Read original primitives. CAD text_bbox estimates the text extent in drawing XY, separate from anchor."""
    if kind not in ("text", "geometry", "rectangles", "filled_cables"):
        raise ValueError("Use kind=text, geometry, rectangles or filled_cables.")
    bounds = _bounds(bounds, unit_id)
    with store.lock(task_id):
        unit, drawing = _original(store, task_id, unit_id)
        ref = source_ref({**unit["source_ref"], "unit_id": unit_id, "bounds": bounds})
        if unit["kind"] == "page":
            if layers:
                raise ValueError("Layer filters apply to CAD layouts.")
            page = _load_pdf_page_readonly(drawing, ref["page"])
            if kind == "rectangles":
                from pv_topology.extract.pdf.split_shapes import rectangle_locators
                items = rectangle_locators(page)
            elif kind == "filled_cables":
                from pv_topology.extract.pdf.linework import filled_cables
                items = filled_cables(page["paths"])
            else:
                items = page["words" if kind == "text" else "paths"]
            field = "bbox_pt" if kind in ("text", "geometry") else "bbox"
            records = (deepcopy(item) for item in items if not bounds or _intersects(item[field], bounds))
        elif kind in ("rectangles", "filled_cables"):
            raise ValueError(f"{kind} requires a PDF page")
        else:
            records = _entities(drawing, ref["layout"], kind, bounds, layers)
        return {"source_ref": ref, "kind": kind, **record_page(records, offset, limit, fragment)}


def _access_claim(row):
    terminal = row.get("terminal")
    if terminal is None and row.get("terminal_candidates"):
        terminal = tuple(sorted(str(item.get("terminal")) for item in row["terminal_candidates"]))
    return row.get("group_id"), row.get("mppt"), terminal, row.get("count")


def _access_issue_type(issue):
    if "candidate_cells_outside_configured_bounds" in issue:
        return "missing_mppt_cell"
    if "configured_title" in issue:
        return "title_not_found"
    if issue.get("reason"):
        return issue["reason"]
    if isinstance(issue.get("string_id"), str) and "candidates" in issue:
        return "ambiguous_cell"
    if isinstance(issue.get("string_id"), str):
        return "string_unresolved"
    if "candidates" in issue:
        return "group_unresolved"
    return "unresolved"


def _access_group_summaries(parsed, rows, ambiguous_ids):
    inventory = defaultdict(set)
    for item in (parsed or {}).get("mppt_inventory") or []:
        group = item.get("inverter_id") or item.get("group_id")
        if group and item.get("mppt"):
            inventory[group].add(item["mppt"])
    group_ids = {row.get("group_id") for row in rows if row.get("group_id")}
    group_ids.update(
        (item.get("inverter_id") or item.get("group_id"))
        for item in (parsed or {}).get("inverters") or []
        if item.get("inverter_id") or item.get("group_id"))
    group_ids.update(inventory)
    groups = []
    for group_id in sorted(group_ids):
        group_rows = [row for row in rows if row.get("group_id") == group_id]
        by_id = defaultdict(list)
        for row in group_rows:
            by_id[row["string_id"]].append(row)
        duplicates = {string_id for string_id, items in by_id.items() if len(items) > 1}
        conflicts = {string_id for string_id in duplicates
                     if len({_access_claim(row) for row in by_id[string_id]}) > 1}
        groups.append({
            "group_id": group_id,
            "rows": len(group_rows),
            "unique_ids": len(by_id),
            "duplicate_ids": len(duplicates),
            "conflicting_ids": len(conflicts),
            "ambiguous_ids": len(set(by_id) & ambiguous_ids),
            "mppt_values": len({row.get("mppt") for row in group_rows if row.get("mppt")}),
            "mppt_tokens": len(inventory.get(group_id, ())),
            "terminal_rows": sum(row.get("terminal") is not None for row in group_rows),
            "terminal_ambiguous_rows": sum(bool(row.get("terminal_candidates")) for row in group_rows),
            "count_rows": sum(row.get("count") is not None for row in group_rows),
        })
    return groups


def _access_duplicates(rows):
    by_id = defaultdict(list)
    for row in rows:
        by_id[row["string_id"]].append(row)
    duplicates = {string_id for string_id, items in by_id.items() if len(items) > 1}
    conflicts = {string_id for string_id in duplicates
                 if len({_access_claim(row) for row in by_id[string_id]}) > 1}
    records = []
    for string_id in sorted(duplicates):
        claims = []
        for row in by_id[string_id]:
            claims.append({key: row[key] for key in (
                "group_id", "mppt", "terminal", "terminal_candidates", "count",
                "source_ref", "mppt_source_ref", "terminal_source_ref", "count_source_ref",
            ) if key in row})
        records.append({"kind": "duplicate", "string_id": string_id,
                        "conflict": string_id in conflicts, "claims": claims})
    return by_id, duplicates, conflicts, records


def _pdf_access_calibration(unit, drawing, unit_id, bounds, offset, limit, fragment):
    number = unit["source_ref"]["page"]
    page = _load_pdf_page_readonly(drawing, number, detailed=True)
    effective = list(bounds) if bounds is not None else list(page["display_bbox_pt"])
    source_id = unit["source_ref"].get("source_id", "main")
    reference = source_ref({"source_id": source_id, "unit_id": unit_id, "page": number, "bounds": effective})
    found = native_access_search(page, effective, include_mppt_gap_candidates=True)
    raster = 0.0
    if not found["rows"]:
        import pymupdf

        with pymupdf.open(drawing) as document:
            raster = raster_region_fraction(document[number - 1], effective)
        if (raster >= RASTER_ACCESS_FRACTION and effective == list(page["display_bbox_pt"])
                and not unit["signals"].get("mppt_tokens")):
            table = raster_page_access(drawing, number, source_id, unit_id=unit_id)
            if table and table["rows"]:
                found.update(parsed=table, rows=table["rows"], access={"raster_table": True})
    parsed = found["parsed"]
    rows = found["rows"]
    issues = list((parsed or {}).get("unresolved") or [])
    words = found["word_count"]
    issue_types = [_access_issue_type(issue) for issue in issues]
    by_id, duplicates, conflicts, duplicate_records = _access_duplicates(rows)
    ambiguous_ids = {row["string_id"] for row in rows if row.get("terminal_candidates")}
    ambiguous_ids.update(
        issue["string_id"] for issue, kind in zip(issues, issue_types)
        if kind == "ambiguous_cell")
    complete_ids = {
        string_id for string_id, items in by_id.items()
        if len(items) == 1 and string_id not in ambiguous_ids
        and items[0].get("mppt") and items[0].get("terminal") is not None
        and items[0].get("count") is not None
    }
    missing_mppt_cells = issue_types.count("missing_mppt_cell")
    groups = _access_group_summaries(parsed, rows, ambiguous_ids) if parsed is not None else []

    if found["access"] is None:
        if raster >= RASTER_ACCESS_FRACTION:
            status = "raster_region"
        elif words == 0:
            status = "no_native_text"
        else:
            status = "no_match"
    elif rows:
        status = "parsed" if not issues and not duplicates and not ambiguous_ids else "parsed_with_gaps"
    elif missing_mppt_cells:
        status = "matched_no_rows"
    else:
        status = "no_match"
    if found["access"] is None:
        groups = []

    if parsed is None:
        descriptions = {
            "raster_region": "This PDF page crop is covered by an embedded raster image; use a non-overlay view for transcription.",
            "no_native_text": "No native text or supported outline table was found in this crop. Inspect it with view_unit.",
            "no_match": "No supported PDF access-table rows matched this crop; check the title, headers and bounds.",
        }
        by_type = {status: 1}
        records = [{
            "kind": "diagnostic", "status": status, "description": descriptions[status],
            "source_ref": reference, "title_found": found["title_found"],
            "titles_searched": found["titles_searched"], "tolerances_searched": found["tolerances_searched"],
        }]
    else:
        by_type = dict(sorted(Counter(issue_types).items())) if issue_types else {}
        records = list(duplicate_records)
        records.extend(
            {"kind": "ambiguous", **{key: row[key] for key in (
                "string_id", "group_id", "mppt", "terminal_candidates", "count", "source_ref"
            ) if key in row}}
            for row in rows
            if row.get("terminal_candidates") and row["string_id"] not in duplicates
        )
        records.extend(
            {"kind": "unresolved", "type": kind, **issue}
            for issue, kind in zip(issues, issue_types)
        )
        records.extend({"kind": "group", **group} for group in groups)

    mppt_rows = sum(bool(row.get("mppt")) for row in rows)
    terminal_rows = sum(row.get("terminal") is not None for row in rows)
    count_rows = sum(row.get("count") is not None for row in rows)
    inventory = {
        (item.get("inverter_id") or item.get("group_id"), item.get("mppt"))
        for item in (parsed or {}).get("mppt_inventory") or []
        if item.get("mppt")
    }
    summary = {
        "status": status,
        "title_found": found["title_found"],
        "words": words,
        "rows": len(rows),
        "unique_ids": len(by_id),
        "single_row_ids": len(by_id) - len(duplicates),
        "duplicate_ids": len(duplicates),
        "conflicting_ids": len(conflicts),
        "ambiguous_ids": len(ambiguous_ids),
        "complete_ids": len(complete_ids),
        "groups": len(groups),
        "coverage": {
            "mppt": {"rows": mppt_rows, "ids": len({row["string_id"] for row in rows if row.get("mppt")}),
                     "inventory": len(inventory)},
            "terminal": {"rows": terminal_rows,
                         "ids": len({row["string_id"] for row in rows if row.get("terminal") is not None}),
                         "ambiguous_rows": sum(bool(row.get("terminal_candidates")) for row in rows)},
            "count": {"rows": count_rows,
                      "ids": len({row["string_id"] for row in rows if row.get("count") is not None})},
        },
        "unresolved": {"total": len(issues) if parsed is not None else 1,
                       "by_type": by_type, "missing_mppt_cell_rows": missing_mppt_cells},
        "searched": {"titles": found["titles_searched"], "tolerances": found["tolerances_searched"]},
    }
    notes = [
        "Rows are raw PDF observations, not verified electrical truth; duplicate and conflicting ids stay separate.",
        "unique_ids counts distinct parsed ids; single_row_ids and complete_ids describe raw 1:1 coverage.",
        "Paste access with bounds=source_ref.bbox into classification; after classification use read_trial(section='rows').",
    ]
    if missing_mppt_cells:
        notes.append("Rows without a unique MPPT cell remain unresolved observations; if cells may lie outside this crop, widen bounds and recalibrate.")
    return {
        "mode": "pdf_access",
        "source_ref": reference,
        "access": found["access"],
        "summary": summary,
        "notes": notes,
        **record_page(records, offset, limit, fragment),
    }


def cad_frame_candidates(unit: dict) -> list[dict]:
    signals = unit.get("signals") or {}
    module_layer = signals.get("module_layer")
    if signals.get("wiring_frames"):
        originals = {frame["handle"]: frame for frame in signals["frame_candidates"]}
        return [{**originals.get(frame.get("handle"), {}), **frame} for frame in signals["wiring_frames"]]
    frames = []
    for frame in signals.get("frame_candidates") or []:
        if not isinstance(frame, dict):
            continue
        bbox = as_bbox(frame.get("bbox"))
        count = frame.get("component_like") or 0
        if bbox is None or frame.get("layer") == module_layer or count <= 0:
            continue
        frames.append({**frame, "bbox": bbox, "component_like": count})
    if not frames:
        return []
    peak = max(frame["component_like"] for frame in frames)
    eligible = [frame for frame in frames if frame["component_like"] >= max(20, peak * 0.5)]
    kept: list[Any] = []
    for frame in eligible:
        if any(bbox_iou(frame["bbox"], other["bbox"]) >= 0.95 for other in kept):
            continue
        kept.append(frame)
    kept.sort(key=lambda frame: -frame["component_like"])
    return kept[:8]


def calibrate_region(store: TaskStore, task_id: str, unit_id: str, bounds=None, mode=None,
                     offset=0, limit=50, fragment=0) -> dict:
    """Measure wiring candidates or PDF access-table parameters before classification."""
    with store.lock(task_id):
        unit, drawing = _original(store, task_id, unit_id)
        if mode == "pdf_access" and unit["kind"] != "page":
            raise ValueError("mode='pdf_access' is only for PDF pages; use cad_polyline or cad_segmented for CAD.")
        modes = ("pdf", "pdf_access") if unit["kind"] == "page" else ("cad_polyline", "cad_segmented")
        if mode is not None and mode not in modes:
            raise ValueError(f"Use mode in {modes} for this unit.")
        if mode == "pdf_access":
            return _pdf_access_calibration(
                unit, drawing, unit_id, _bounds(bounds, unit_id), offset, limit, fragment)
        region = _plan_region(unit, {"decision": "extract"}, {"role": "wiring", "bounds": bounds}, {}, set())
        region["mode"] = mode
        choices = candidates(drawing, region)
        ref = source_ref(region)
        ref.pop("region_id")
        reply = {"source_ref": ref, **record_page(choices, offset, limit, fragment)}
        if unit["kind"] == "layout" and bounds is None:
            reply["frame_candidates"] = cad_frame_candidates(unit)
        return reply
