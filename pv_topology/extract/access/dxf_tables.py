"""Read CAD access tables drawn as axis-aligned LINE grids and native text."""
import argparse
from typing import Any
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path
import re
import sys
from unicodedata import normalize

from ezdxf import bbox as dxf_bbox
from pv_topology.extract.sources import load_dxf_document, source_info
from pv_topology.extract.semantics import cad_access_header, cad_count, cad_mppt, is_sequence_header, string_id_for
from pv_topology.extract.semantics import resolve_profile


HEADER = re.compile(r"([A-Za-z0-9#\u4e00-\u9fff]+)\s*逆变器接入组串参数")
MPPT = re.compile(r"MPPT\s*([0-9]+)")
COUNT = re.compile(r"([0-9]+)\s*块\s*/\s*串")
SEQUENCE = re.compile(r"[0-9]+")
SEQUENCE_HEADER = re.compile(r"序\s*号")
BLANK_ROW_NOTE = (
    "Original CAD drawing leaves this row blank; no string is printed and the intended use is unknown."
)


def inverter_groups(value):
    if value is None:
        return {}
    if isinstance(value, dict):
        return dict(value)
    groups = {}
    for item in value:
        group, separator, inverter = str(item).partition("=")
        if not separator or not group.strip() or not inverter.strip():
            raise ValueError("access.inverter_group entries need GROUP=INVERTER.")
        groups[group.strip()] = inverter.strip()
    return groups


def region_options(region):
    access = region.get("access")
    if not isinstance(access, dict):
        raise ValueError("An access region needs an access table spec object.")
    table_layer = access.get("access_table_layer")
    if not table_layer:
        raise ValueError("A CAD access region needs access.access_table_layer.")
    text_layers = access.get("access_text_layer") or []
    text_layers = [text_layers] if isinstance(text_layers, str) else list(text_layers)
    tolerance = access.get("access_line_tolerance", 0.05)
    if not isfinite(tolerance) or tolerance <= 0:
        raise ValueError("access.access_line_tolerance must be finite and positive.")
    return table_layer, text_layers, tolerance, inverter_groups(access.get("inverter_group"))


def access_rows(layout_name, table_layer, tables, groups, source_id=None, region_id=None):
    def ref(handles, bbox, layer=table_layer):
        return {"source_id": source_id, "region_id": region_id, "layout": layout_name, "layer": layer,
                "coordinate_frame": "drawing_xy", "entity_handles": handles, "bbox": bbox}

    rows = []
    for table in tables:
        group = table["group_id"]
        left, _, right, _ = table["bounds"]
        for row in table["rows"]:
            low, high = row["row_y_range"]
            row_bbox = [left, low, right, high]
            source_handles = [table["header_handle"]]
            if row.get("label_handle"):
                source_handles.append(row["label_handle"])
            else:
                source_handles.extend([
                    row.get("sequence_handle"),
                    *(row.get("row_boundary_handles") or []),
                ])
            entry = {"string_id": row["string_id"], "group_id": group,
                     "inverter_id": groups.get(group), "mppt": None, "terminal": None, "count": None,
                     "source_id": source_id, "region_id": region_id,
                     "source_ref": ref([handle for handle in source_handles if handle], row_bbox),
                     "block_source_ref": ref([table["header_handle"]], table.get("block_bbox", table["bounds"]),
                                             table["header_layer"])}
            if "column_headers" in table:
                entry["column_headers"] = table["column_headers"]
                entry["columns_source_ref"] = ref(table["column_handles"], table["column_bounds"])
            if row.get("label_handle"):
                entry["label_source_ref"] = ref([row["label_handle"]], row_bbox, row["label_layer"])
            if row.get("sequence_handle") is not None:
                entry["seq"] = row["seq"]
                entry["sequence_source_ref"] = ref([row["sequence_handle"]], row_bbox, row["sequence_layer"])
            if row.get("row_boundary_handles"):
                entry["row_source_ref"] = ref(row["row_boundary_handles"], row_bbox)
            if row.get("reserved"):
                entry["reserved"] = True
                if row.get("reserved_note"):
                    entry["reserved_note"] = row["reserved_note"]
            if row.get("blank"):
                entry["blank"] = True
                if row.get("blank_note"):
                    entry["blank_note"] = row["blank_note"]
            candidates: list[Any] = []
            cells = row["mppt_candidates"]
            if row.get("mppt_status") != "unresolved" and len({cell["mppt"] for cell in cells}) == 1:
                cell = cells[0]
                entry["mppt"] = cell["mppt"]
                entry["mppt_source_ref"] = ref([cell["handle"]], cell.get("bbox", row_bbox), cell["layer"])
            else:
                candidates.extend({"field": "mppt", "value": cell["mppt"],
                                   "source_ref": ref([cell["handle"]], cell.get("bbox", row_bbox), cell["layer"]),
                                   **{key: cell[key] for key in ("cell_y_range", "boundary_handles",
                                                                  "column_anchor_x") if key in cell}}
                                  for cell in cells)
            counts = {candidate["count"] for candidate in row["count_candidates"]}
            if len(counts) == 1:
                candidate = row["count_candidates"][0]
                entry["count"] = candidate["count"]
                entry["count_source_ref"] = ref([candidate["handle"]], row_bbox, candidate["layer"])
            else:
                candidates.extend({"field": "count", "value": candidate["count"],
                                   "source_ref": ref([candidate["handle"]], row_bbox, candidate["layer"])}
                                  for candidate in row["count_candidates"])
            if candidates:
                entry["candidates"] = candidates
            for key in ("mppt_status", "mppt_basis"):
                if row.get(key) is not None:
                    entry[key] = row[key]
            rows.append(entry)
    return rows


def _overlaps(bbox, bounds, tolerance=0):
    x0, y0, x1, y1 = bounds
    return not (bbox[2] < x0 - tolerance or x1 + tolerance < bbox[0]
                or bbox[3] < y0 - tolerance or y1 + tolerance < bbox[1])


def _covered(point, bounds):
    x0, y0, x1, y1 = bounds
    return x0 <= point[0] <= x1 and y0 <= point[1] <= y1


def _text_center_y(entity, anchor_y):
    try:
        extents = dxf_bbox.extents([entity])
    except (TypeError, ValueError):
        return anchor_y
    if not extents.has_data:
        return anchor_y
    return (extents.extmin.y + extents.extmax.y) / 2


def _sequence_column(vertical, texts, left, right, top, tolerance, semantics=None):
    heading = next((text for text in texts if is_sequence_header(text[0], semantics)), None)
    if heading is None:
        return None
    x = heading[2]
    xs = sorted({left, right, *(
        line[0] for line in vertical if abs(line[2] - top) <= tolerance
    )})
    left = max((value for value in xs if value < x), default=None)
    right = min((value for value in xs if value > x), default=None)
    if left is None or right is None:
        return None
    tokens = [
        text for text in texts
        if left < text[2] < right and SEQUENCE.fullmatch(text[0])
    ]
    values = [int(text[0]) for text in tokens]
    if not tokens or len(values) != len(set(values)):
        return None
    return sorted(tokens, key=lambda text: text[3], reverse=True)


def _band_with_handles(lines, x, y, tolerance):
    levels = [height for left, right, height, _ in lines if left <= x <= right]
    low = max((height for height in levels if height < y), default=None)
    high = min((height for height in levels if height > y), default=None)
    if low is None or high is None:
        return None
    handles = []
    for left, right, height, handle in lines:
        if left <= x <= right and (abs(height - low) <= tolerance or abs(height - high) <= tolerance):
            if handle not in handles:
                handles.append(handle)
    return low, high, handles


def _grid_mppt_candidates(mppt_cells, mid):
    shared = [
        cell for cell in mppt_cells
        if cell.get("grid_cell_y_range") is not None
        and cell["grid_cell_y_range"][0] < mid < cell["grid_cell_y_range"][1]
    ]
    if shared:
        return shared
    return [
        cell for cell in mppt_cells
        if cell.get("cell_y_range") is not None
        and cell["cell_y_range"][0] < mid < cell["cell_y_range"][1]
    ]


def _sequence_mppt_candidates(mppt_cells, mid, minimum_margin=0):
    shared = _grid_mppt_candidates(mppt_cells, mid)
    if len(shared) < 2:
        return shared
    ranked = sorted(shared, key=lambda cell: abs(cell.get("text_center_y", cell["anchor_y"]) - mid))
    first_distance = abs(ranked[0].get("text_center_y", ranked[0]["anchor_y"]) - mid)
    second_distance = abs(ranked[1].get("text_center_y", ranked[1]["anchor_y"]) - mid)
    if second_distance - first_distance > minimum_margin:
        return [ranked[0]]
    return shared


def _sequence_mppt_evidence(mppt_cells, mid, row_y_range, tolerance):
    shared = _grid_mppt_candidates(mppt_cells, mid)
    row_height = max(0, row_y_range[1] - row_y_range[0])
    candidates = _sequence_mppt_candidates(mppt_cells, mid, max(tolerance, row_height * 0.1))
    if not candidates:
        return candidates, "unresolved", "no_mppt_text_in_grid_cell"
    if len(shared) == 1:
        return candidates, "confirmed", "single_mppt_text"
    if len(candidates) == 1:
        return candidates, "inferred", "nearest_mppt_text_center"
    return candidates, "unresolved", "ambiguous_mppt_text_centers"


def _sequence_rows(texts, horizontal, vertical, left, right, top, labels, count_tokens, mppt_cells,
                   tolerance, semantics=None):
    sequences = _sequence_column(vertical, texts, left, right, top, tolerance, semantics)
    if sequences is None:
        return None
    slots = []
    for sequence in sequences:
        band = _band_with_handles(horizontal, sequence[2], sequence[3], tolerance)
        if band is None:
            return None
        low, high, boundary_handles = band
        row_labels = [text for text in labels if low < text[3] < high]
        row_counts = [value for value in count_tokens if low < value[3] < high]
        if len(row_labels) > 1 or (row_labels and not row_counts):
            return None
        slots.append({
            "seq": int(sequence[0]),
            "sequence": sequence,
            "row_y_range": [low, high],
            "boundary_handles": boundary_handles,
            "label": row_labels[0] if row_labels else None,
            "unlabelled_counts": row_counts if not row_labels else [],
        })
    label_handles = {text[4] for text in labels}
    if {slot["label"][4] for slot in slots if slot["label"] is not None} != label_handles:
        return None
    return slots


def _column_headers(verticals, lines, texts, left, right, top, tolerance):
    """Read the entire heading band, including text outside the selected data layers."""
    bottom = max((y for x1, x2, y, _ in lines
                  if x1 <= left + tolerance and x2 >= right - tolerance and y < top - tolerance), default=None)
    if bottom is None:
        return {}
    cuts = sorted({left, right, *(x for x, low, _, _ in verticals
                                 if left + tolerance < x < right - tolerance and low <= bottom + tolerance)})
    headers, handles = [], []
    for a, b in zip(cuts, cuts[1:]):
        hits = [(name, handle) for name, x, y, handle in texts if a < x < b and bottom < y < top]
        if len(hits) != 1:
            return {}
        name, handle = hits[0]
        headers.append("".join(name.split()).upper())
        handles.append(handle)
    return dict(column_headers=headers, column_handles=handles, column_bounds=[left, bottom, right, top])


def extract_tables(layout, table_layer, text_layers, tolerance, bounds=None, *, semantics=None):
    semantics = resolve_profile(semantics)
    horizontal, vertical, texts = [], [], []
    all_texts = []
    text_centers = {}
    header_tops = {}
    for entity in layout:
        kind, layer = entity.dxftype(), entity.dxf.layer
        handle = entity.dxf.handle
        if kind == "LINE" and layer == table_layer:
            a, b = entity.dxf.start, entity.dxf.end
            if bounds is not None and not _overlaps(
                    (min(a.x, b.x), min(a.y, b.y), max(a.x, b.x), max(a.y, b.y)),
                    bounds, tolerance):
                continue
            if abs(a.y - b.y) <= tolerance and abs(a.x - b.x) > tolerance:
                horizontal.append((min(a.x, b.x), max(a.x, b.x), (a.y + b.y) / 2, handle))
            elif abs(a.x - b.x) <= tolerance and abs(a.y - b.y) > tolerance:
                vertical.append(((a.x + b.x) / 2, min(a.y, b.y), max(a.y, b.y), handle))
        if kind in ("TEXT", "MTEXT"):
            raw = entity.plain_text()
            anchor = entity.ocs().to_wcs(entity.get_placement()[1]) if kind == "TEXT" else entity.dxf.insert
            if bounds is not None and not _covered((anchor.x, anchor.y), bounds):
                continue
            name = normalize("NFKC", raw).strip()
            all_texts.append((name, anchor.x, anchor.y, handle))
            if layer not in text_layers:
                continue
            texts.append((name, raw, anchor.x, anchor.y, handle, layer))
            if cad_access_header(name, semantics):
                height = entity.dxf.height if kind == "TEXT" else entity.dxf.char_height
                header_tops[handle] = anchor.y + height
            if cad_mppt(name, semantics):
                text_centers[handle] = _text_center_y(entity, anchor.y)
    tables = []
    issues: list[dict[str, Any]] = []
    for name, raw_name, x, y, header, header_layer in texts:
        match = cad_access_header(name, semantics)
        if match is None:
            continue
        group = match[1]
        tops = [edge for edge in horizontal if edge[0] < x < edge[1] and edge[2] < y]
        if tops:
            left, right, top, top_handle = max(tops, key=lambda edge: edge[2])
            verticals = [v for v in vertical if abs(v[2] - top) <= tolerance
                         and left - tolerance <= v[0] <= right + tolerance]
        else:
            verticals = []
        if not verticals:
            issues.append({"description": f"Access table {group} has no supported grid around header {header}."})
            continue
        bottom = table_bottom(verticals, horizontal, left, right, tolerance)
        lines = [edge for edge in horizontal
                 if edge[0] <= right + tolerance and edge[1] >= left - tolerance
                 and bottom - tolerance <= edge[2] <= top + tolerance]
        cells = [text for text in texts if left < text[2] < right and bottom < text[3] < top]
        rows = []
        labels = [text for text in cells if not text[0].strip().isdecimal()
                  and string_id_for(text[0], group, semantics) is not None]
        count_tokens = [(count, *text[1:]) for text in cells if (count := cad_count(text[0], semantics)) is not None]
        mppt_tokens = [(mppt, *text[1:]) for text in cells if (mppt := cad_mppt(text[0], semantics))]
        raw_cells = []
        for mppt, raw, xx, yy, handle, layer in mppt_tokens:
            grid_band = band_at(lines, xx, yy)
            boundary_handles = [h for a, b, y, h in lines if a <= xx <= b and grid_band and y in grid_band]
            raw_cells.append({"mppt": mppt, "text": raw, "handle": handle,
                              "grid_cell_y_range": grid_band, "cell_y_range": grid_band,
                              "layer": layer, "column_anchor_x": xx, "anchor_y": yy,
                              "text_center_y": text_centers.get(handle, yy),
                              "boundary_handles": boundary_handles})
        xs = [cell["column_anchor_x"] for cell in raw_cells]
        ys = [cell["anchor_y"] for cell in raw_cells]
        grid_x = [line[0] for line in verticals]
        vertical_layout = (len(raw_cells) > 1
                           and max(ys) - min(ys) > tolerance * 10
                           and max(xs) - min(xs) <= max(tolerance * 10, (right - left) * 0.15)
                           and min(xs) >= min(grid_x) - tolerance
                           and max(xs) <= max(grid_x) + tolerance)
        if vertical_layout:
            ordered = sorted(raw_cells, key=lambda cell: cell["anchor_y"], reverse=True)
            for index, cell in enumerate(ordered):
                high = top if index == 0 else (ordered[index - 1]["anchor_y"] + cell["anchor_y"]) / 2
                low = (bottom if index == len(ordered) - 1
                       else (cell["anchor_y"] + ordered[index + 1]["anchor_y"]) / 2)
                cell["cell_y_range"] = (low, high)
            mppt_cells = raw_cells
            mppt_grouping = "vertical_label_midpoint"
        else:
            mppt_cells = [cell for cell in raw_cells if cell["cell_y_range"]]
            mppt_grouping = "cell_band"
        for tag, raw, xx, yy, h, label_layer in labels:
            band = band_at(lines, xx, yy)
            if band is None:
                issues.append({"description": f"Access table string {tag} has no closed row near {h}."})
                continue
            low, high = band
            rows.append({
                "string_id": tag, "label_text": raw, "label_handle": h,
                "row_y_range": [low, high],
                "label_layer": label_layer,
                "count_candidates": [{"count": value, "text": token, "handle": handle, "layer": layer}
                                     for value, token, _, y, handle, layer in count_tokens if low < y < high],
                "mppt_candidates": ([min(mppt_cells, key=lambda cell: abs(cell["anchor_y"] - yy))]
                                    if vertical_layout
                                    else [cell for cell in mppt_cells
                                          if cell["cell_y_range"][0] < yy < cell["cell_y_range"][1]]),
            })
        physical = _sequence_rows(
            cells, lines, verticals, left, right, top, labels, count_tokens, mppt_cells, tolerance, semantics)
        by_handle = {row["label_handle"]: row for row in rows}
        if physical is not None and any(
                slot["label"] is not None and slot["label"][4] not in by_handle for slot in physical):
            physical = None
        if physical is not None:
            orphaned = [token for slot in physical for token in slot["unlabelled_counts"]]
            if orphaned:
                issues.append({"description": f"{group} 接入表存在无串号的块数，未作为接线或空闲端子。",
                               "entity_handles": [item[4] for item in orphaned]})
                # Only the fully labelled prefix has a provable row position.
                if not all(s["label"] for s in physical[:len(rows)]):
                    physical = None
        if physical is not None:
            ordered = []
            for slot in physical:
                label = slot["label"]
                if label is not None:
                    row = dict(by_handle[label[4]])
                    row["seq"] = slot["seq"]
                    row["sequence_handle"] = slot["sequence"][4]
                    row["sequence_layer"] = slot["sequence"][5]
                    row["row_boundary_handles"] = slot["boundary_handles"]
                    ordered.append(row)
                    continue
                if orphaned:
                    break
                mid = sum(slot["row_y_range"]) / 2
                mppt_candidates, mppt_status, mppt_basis = _sequence_mppt_evidence(
                    mppt_cells, mid, slot["row_y_range"], tolerance)
                ordered.append({
                    "string_id": None,
                    "label_text": None,
                    "label_handle": None,
                    "label_layer": None,
                    "seq": slot["seq"],
                    "sequence_handle": slot["sequence"][4],
                    "sequence_layer": slot["sequence"][5],
                    "row_y_range": slot["row_y_range"],
                    "row_boundary_handles": slot["boundary_handles"],
                    "count_candidates": [],
                    "mppt_candidates": mppt_candidates,
                    "mppt_status": mppt_status,
                    "mppt_basis": mppt_basis,
                    "blank": True,
                    "blank_note": BLANK_ROW_NOTE,
                })
            rows = ordered
            if orphaned:
                physical = None
        # Merged grid cells can contain several MPPT labels. Use the rows assigned
        # to each native label, including blank slots, without changing their status.
        for cell in mppt_cells:
            bands = [row["row_y_range"] for row in rows if cell in row["mppt_candidates"]]
            low, high = cell["cell_y_range"]
            if bands:
                low = min(cell["anchor_y"], *(band[0] for band in bands))
                high = max(cell["text_center_y"], cell["anchor_y"], *(band[1] for band in bands))
            cell["bbox"] = [left, low, right, high]
        headings = _column_headers(verticals, lines, all_texts, left, right, top, tolerance)
        tables.append({"group_id": group, "header_text": raw_name, "header_handle": header,
                       **headings,
                       "block_bbox": [left, bottom, right, header_tops[header]],
                       "header_layer": header_layer,
                       "top_line_handle": top_handle, "bounds": [left, bottom, right, top],
                       "mppt_grouping": mppt_grouping, "mppt_cells": mppt_cells, "rows": rows,
                       **({"physical_row_count": len(rows)} if physical is not None else {})})
    if any(table["rows"] for table in tables) and not any(
        row["count_candidates"] for table in tables for row in table["rows"]
    ):
        issues.append({"description": "No access-table block counts found on the selected text layers. "
                                      "Search the layout for count text and include its layer."})
    return tables, issues


def band_at(lines, x, y):
    levels = [height for left, right, height, _ in lines if left <= x <= right]
    below = max((height for height in levels if height < y), default=None)
    above = min((height for height in levels if height > y), default=None)
    if below is not None and above is not None:
        return below, above
    return None


def table_bottom(verticals, horizontal, left, right, tolerance):
    lowers = sorted(vertical[1] for vertical in verticals)
    boundaries = {value for value in lowers
                  if any(abs(edge[2] - value) <= tolerance
                         and edge[0] <= right + tolerance and edge[1] >= left - tolerance
                         for edge in horizontal)}
    candidates = sorted(boundaries) or lowers
    best, support = candidates[0], 0
    for value in candidates:
        count = sum(1 for other in lowers if abs(other - value) <= tolerance)
        if count > support:
            best, support = value, count
    return best



def attach_access_tables(manifest, layout, table_layer, text_layers, tolerance, inverter_groups=None):
    tables, issues = extract_tables(layout, table_layer, {table_layer, *text_layers}, tolerance)
    apply_access_tables(manifest, tables, issues, layout.name, table_layer,
                        inverter_groups=inverter_groups)


def base_string_id(label):
    return label.get("original_string_id") or label["string_id"].split("@", 1)[0]


def apply_access_tables(manifest, tables, issues, layout_name, table_layer, source=None,
                        inverter_groups=None):
    manifest["unresolved"].extend(issues)
    source_info_ = manifest.setdefault("source", {})
    existing_groups = source_info_.get("inverter_groups", [])
    if inverter_groups is not None:
        replaced = set(inverter_groups)
        existing_groups = [entry for entry in existing_groups if entry.get("group_id") not in replaced]
    mapping = {entry.get("group_id"): entry.get("inverter_id") for entry in existing_groups
               if isinstance(entry, dict) and entry.get("group_id") and entry.get("inverter_id")}
    mapping.update(inverter_groups or {})
    traced_counts = {route["string_id"]: len(route["ordered_module_ids"])
                     for route in manifest.get("routes", []) if "ordered_module_ids" in route}
    by_string = defaultdict(list)
    for table in tables:
        for row in table["rows"]:
            if row.get("reserved") or row.get("blank"):
                continue
            by_string[row["string_id"]].append((table["header_handle"], row))
    sources = []
    for table in tables:
        groups = defaultdict(list)
        cells = {}
        for row in table["rows"]:
            if row.get("reserved") or row.get("blank"):
                continue
            candidates = row["mppt_candidates"]
            if len({c["mppt"] for c in candidates}) > 1:
                key = tuple(c["handle"] for c in candidates)
                groups[key].append(row["string_id"])
                cells[key] = candidates
        sources.append({
            **(source or {}),
            "group_id": table["group_id"], "layout": layout_name, "layer": table["header_layer"],
            "header_handle": table["header_handle"], "bounds": table["bounds"],
            "mppt_grouping": table.get("mppt_grouping"),
            "ambiguous_mppt_cells": [{"string_ids": ids, "candidates": cells[k]} for k, ids in groups.items()],
        })
    manifest["source"]["access_tables"] = sources

    def ref(handles, layer=table_layer):
        return {**(source or {}), "layout": layout_name, "layer": layer, "entity_handles": handles}

    existing_ids = {entry.get("group_id") for entry in existing_groups if isinstance(entry, dict)}
    generated = [{"group_id": table["group_id"], "inverter_id": mapping[table["group_id"]],
                  "source_refs": [ref([table["header_handle"]], table["header_layer"])]}
                 for table in tables
                 if mapping.get(table["group_id"]) and table["group_id"] not in existing_ids]
    if inverter_groups is not None:
        manifest["source"]["inverter_groups"] = existing_groups + generated
    elif generated:
        manifest["source"]["inverter_groups"] = existing_groups + generated
    if mapping:
        inventory = source_info_.setdefault("mppt_inventory", [])
        known_inventory = {(entry.get("inverter_id"), entry.get("mppt")) for entry in inventory}
        for table in tables:
            inverter_id = mapping.get(table["group_id"])
            if not inverter_id:
                continue
            for cell in table.get("mppt_cells", ()):
                key = (inverter_id, cell["mppt"])
                if key in known_inventory:
                    continue
                known_inventory.add(key)
                inventory.append({"inverter_id": inverter_id, "mppt": cell["mppt"],
                                  "source_ref": ref([cell["handle"]], cell["layer"])})

    label_bases = defaultdict(list)
    for label in manifest["labels"]:
        label_bases[base_string_id(label)].append(label["string_id"])
    used, reported_ambiguity = set(), set()
    for label in manifest["labels"]:
        sid = label["string_id"]
        base = base_string_id(label)
        rows = by_string.get(base, [])
        if not rows and base != sid:
            rows = by_string.get(sid, [])
        for _, row in rows:
            used.add(id(row))
        if not rows:
            manifest["unresolved"].append({"string_id": sid,
                                           "description": f"No access-table row found for {sid}."})
            continue
        counts: list[Any] = []
        claims: list[Any] = []
        row_handles = []
        for header, row in rows:
            refs = [header, row["label_handle"]]
            row_handles.extend(refs)
            counts.extend({"count": c["count"], "label_text": c["text"],
                           "source_ref": ref([c["handle"]], c["layer"])} for c in row["count_candidates"])
            claims.extend({"mppt": c["mppt"], "label_text": c["text"],
                           "source_ref": ref([c["handle"]], c["layer"]),
                           "access_block_ref": ref([header], table["header_layer"]),
                           **{key: c[key] for key in ("cell_y_range", "boundary_handles") if key in c}}
                          for c in row["mppt_candidates"])
        ambiguous = len(label_bases[base]) > 1
        known = len(rows) == 1 and len({c["mppt"] for c in claims}) == 1 and not ambiguous
        label["electrical_assignment"] = {
            "status": "confirmed" if known else "unknown",
            "mppt": claims[0]["mppt"] if known else None, "terminal": None, "claims": claims,
        }
        if not known:
            if ambiguous:
                if base not in reported_ambiguity:
                    reported_ambiguity.add(base)
                    manifest["unresolved"].append({
                        "description": f"Access-table row {base} matches more than one extracted CAD string; "
                                       "review each physical string separately.",
                        "string_id": sid, "original_string_id": base,
                        "candidate_string_ids": label_bases[base], "source_ref": ref(row_handles),
                    })
            else:
                manifest["unresolved"].append({
                    "description": f"Access table does not uniquely identify an MPPT for {sid}.",
                    "string_id": sid, "candidate_mppt": sorted({c["mppt"] for c in claims}),
                    "source_ref": ref(row_handles + [c["source_ref"]["entity_handles"][-1] for c in claims]),
                })
        plan_count = label["expected_count"]
        traced_count = traced_counts.get(sid)
        if plan_count is not None:
            label["count_claims"] = [
                {"count": plan_count, "label_text": label["label_text"], "source_ref": label["source_ref"]},
                *counts,
            ]
        else:
            label["count_claims"] = counts
        reference_count = plan_count if plan_count is not None else traced_count
        if len(rows) == len(counts) == 1 and counts[0]["count"] == reference_count:
            label["expected_count"] = counts[0]["count"]
        else:
            if plan_count is not None and counts and any(c["count"] != plan_count for c in counts):
                label["expected_count"] = None
            manifest["unresolved"].append({
                "description": f"Access-table count for {sid} is missing, ambiguous, or differs from the plan or trace.",
                "string_id": sid, "count_claims": label["count_claims"], "traced_count": traced_count,
                "source_ref": ref(row_handles),
            })
    for sid, rows in by_string.items():
        for header, row in rows:
            if id(row) in used:
                continue
            manifest["unresolved"].append({
                "description": f"Access-table row {sid} has no extracted plan label.",
                "string_id": sid, "source_ref": ref([header, row["label_handle"]]),
            })


def parser_for():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drawing", type=Path)
    parser.add_argument("--layout", default="Model")
    parser.add_argument("--table-layer", required=True)
    parser.add_argument("--text-layer", action="append", default=[], help="Additional text layer, repeatable")
    parser.add_argument("--line-tolerance", type=float, default=0.05)
    return parser


def run(options):
    if not isfinite(options.line_tolerance) or options.line_tolerance <= 0:
        raise SystemExit(2)
    doc, _ = load_dxf_document(options.drawing)
    layout = doc.layout(options.layout)
    tables, issues = extract_tables(layout, options.table_layer, {options.table_layer, *options.text_layer},
                                    options.line_tolerance)
    if not tables:
        issues.append({"description": "No supported access table found on the selected grid and text layers."})
    json.dump({"source": source_info(options.drawing), "layout": layout.name, "table_layer": options.table_layer,
               "tables": tables, "unresolved": issues}, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0


def main():
    return run(parser_for().parse_args())

if __name__ == "__main__":
    main()
