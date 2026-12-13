"""Read CAD access tables drawn as axis-aligned LINE grids and native text."""
import argparse
from collections import defaultdict
import json
from math import isfinite
from pathlib import Path
import re
import sys
from unicodedata import normalize

from ezdxf import recover

from inspect_source import source_info


HEADER = re.compile(r"([A-Za-z0-9#\u4e00-\u9fff]+)\s*逆变器接入组串参数")
MPPT = re.compile(r"MPPT\s*([0-9]+)")
COUNT = re.compile(r"([0-9]+)\s*块\s*/\s*串")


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
    def ref(handles):
        return {"source_id": source_id, "region_id": region_id, "layout": layout_name, "layer": table_layer,
                "coordinate_frame": "drawing_xy", "entity_handles": handles}

    rows = []
    for table in tables:
        group = table["group_id"]
        for row in table["rows"]:
            entry = {"string_id": row["string_id"], "group_id": group,
                     "inverter_id": groups.get(group), "mppt": None, "terminal": None, "count": None,
                     "source_id": source_id, "region_id": region_id,
                     "source_ref": ref([table["header_handle"], row["label_handle"]]),
                     "label_source_ref": ref([row["label_handle"]]),
                     "block_source_ref": ref([table["header_handle"]])}
            candidates = []
            cells = row["mppt_candidates"]
            if len({cell["mppt"] for cell in cells}) == 1:
                cell = cells[0]
                entry["mppt"] = cell["mppt"]
                entry["mppt_source_ref"] = ref([table["header_handle"], cell["handle"]])
            else:
                candidates.extend({"field": "mppt", "value": cell["mppt"],
                                   "source_ref": ref([table["header_handle"], cell["handle"]]),
                                   **{key: cell[key] for key in ("cell_y_range", "boundary_handles",
                                                                  "column_anchor_x") if key in cell}}
                                  for cell in cells)
            counts = {candidate["count"] for candidate in row["count_candidates"]}
            if len(counts) == 1:
                candidate = row["count_candidates"][0]
                entry["count"] = candidate["count"]
                entry["count_source_ref"] = ref([table["header_handle"], candidate["handle"]])
            else:
                candidates.extend({"field": "count", "value": candidate["count"],
                                   "source_ref": ref([table["header_handle"], candidate["handle"]])}
                                  for candidate in row["count_candidates"])
            if candidates:
                entry["candidates"] = candidates
            rows.append(entry)
    return rows


def _overlaps(bbox, bounds):
    x0, y0, x1, y1 = bounds
    return not (bbox[2] < x0 or x1 < bbox[0] or bbox[3] < y0 or y1 < bbox[1])


def _covered(point, bounds):
    x0, y0, x1, y1 = bounds
    return x0 <= point[0] <= x1 and y0 <= point[1] <= y1


def extract_tables(layout, table_layer, text_layers, tolerance, bounds=None):
    horizontal, vertical, texts = [], [], []
    for entity in layout:
        kind, layer = entity.dxftype(), entity.dxf.layer
        handle = entity.dxf.handle
        if kind == "LINE" and layer == table_layer:
            a, b = entity.dxf.start, entity.dxf.end
            if bounds is not None and not _overlaps((min(a.x, b.x), min(a.y, b.y), max(a.x, b.x), max(a.y, b.y)),
                                                     bounds):
                continue
            if abs(a.y - b.y) <= tolerance and abs(a.x - b.x) > tolerance:
                horizontal.append((min(a.x, b.x), max(a.x, b.x), (a.y + b.y) / 2, handle))
            elif abs(a.x - b.x) <= tolerance and abs(a.y - b.y) > tolerance:
                vertical.append(((a.x + b.x) / 2, min(a.y, b.y), max(a.y, b.y), handle))
        if kind in ("TEXT", "MTEXT") and layer in text_layers:
            raw = entity.plain_text()
            anchor = entity.ocs().to_wcs(entity.get_placement()[1]) if kind == "TEXT" else entity.dxf.insert
            if bounds is not None and not _covered((anchor.x, anchor.y), bounds):
                continue
            texts.append((normalize("NFKC", raw).strip(), raw, anchor.x, anchor.y, handle))
    tables, issues = [], []
    for name, raw_name, x, y, header in texts:
        match = HEADER.fullmatch(name)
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
        labels = [text for text in cells if re.fullmatch(rf"{re.escape(group)}-[0-9]+", text[0])]
        count_tokens = [(int(count[1]), *text[1:]) for text in cells if (count := COUNT.fullmatch(text[0]))]
        mppt_tokens = [(f"MPPT{mppt[1]}", *text[1:]) for text in cells if (mppt := MPPT.fullmatch(text[0]))]
        raw_cells = []
        for mppt, raw, xx, yy, handle in mppt_tokens:
            band = band_at(lines, xx, yy)
            boundary_handles = [h for a, b, y, h in lines if a <= xx <= b and band and y in band]
            raw_cells.append({"mppt": mppt, "text": raw, "handle": handle, "cell_y_range": band,
                              "column_anchor_x": xx, "anchor_y": yy,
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
        for tag, raw, xx, yy, h in labels:
            band = band_at(lines, xx, yy)
            if band is None:
                issues.append({"description": f"Access table string {tag} has no closed row near {h}."})
                continue
            low, high = band
            rows.append({
                "string_id": tag, "label_text": raw, "label_handle": h,
                "row_y_range": [low, high],
                "count_candidates": [{"count": value, "text": token, "handle": handle}
                                     for value, token, _, y, handle in count_tokens if low < y < high],
                "mppt_candidates": ([min(mppt_cells, key=lambda cell: abs(cell["anchor_y"] - yy))]
                                    if vertical_layout
                                    else [cell for cell in mppt_cells
                                          if cell["cell_y_range"][0] < yy < cell["cell_y_range"][1]]),
            })
        tables.append({"group_id": group, "header_text": raw_name, "header_handle": header,
                       "top_line_handle": top_handle, "bounds": [left, bottom, right, top],
                       "mppt_grouping": mppt_grouping, "mppt_cells": mppt_cells, "rows": rows})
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
            by_string[row["string_id"]].append((table["header_handle"], row))
    sources = []
    for table in tables:
        groups = defaultdict(list)
        cells = {}
        for row in table["rows"]:
            candidates = row["mppt_candidates"]
            if len({c["mppt"] for c in candidates}) > 1:
                key = tuple(c["handle"] for c in candidates)
                groups[key].append(row["string_id"])
                cells[key] = candidates
        sources.append({
            **(source or {}),
            "group_id": table["group_id"], "layout": layout_name, "layer": table_layer,
            "header_handle": table["header_handle"], "bounds": table["bounds"],
            "mppt_grouping": table.get("mppt_grouping"),
            "ambiguous_mppt_cells": [{"string_ids": ids, "candidates": cells[k]} for k, ids in groups.items()],
        })
    manifest["source"]["access_tables"] = sources

    def ref(handles):
        return {**(source or {}), "layout": layout_name, "layer": table_layer, "entity_handles": handles}

    existing_ids = {entry.get("group_id") for entry in existing_groups if isinstance(entry, dict)}
    generated = [{"group_id": table["group_id"], "inverter_id": mapping[table["group_id"]],
                  "source_refs": [ref([table["header_handle"]])]}
                 for table in tables
                 if mapping.get(table["group_id"]) and table["group_id"] not in existing_ids]
    if inverter_groups is not None:
        manifest["source"]["inverter_groups"] = existing_groups + generated
    elif generated:
        manifest["source"]["inverter_groups"] = existing_groups + generated
    if mapping:
        inventory = source_info_.setdefault("mppt_inventory", [])
        known = {(entry.get("inverter_id"), entry.get("mppt")) for entry in inventory}
        for table in tables:
            inverter_id = mapping.get(table["group_id"])
            if not inverter_id:
                continue
            for cell in table.get("mppt_cells", ()):
                key = (inverter_id, cell["mppt"])
                if key in known:
                    continue
                known.add(key)
                inventory.append({"inverter_id": inverter_id, "mppt": cell["mppt"],
                                  "source_ref": ref([table["header_handle"], cell["handle"]])})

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
        counts, claims = [], []
        row_handles = []
        for header, row in rows:
            refs = [header, row["label_handle"]]
            row_handles.extend(refs)
            counts.extend({"count": c["count"], "label_text": c["text"],
                           "source_ref": ref([*refs, c["handle"]])} for c in row["count_candidates"])
            claims.extend({"mppt": c["mppt"], "label_text": c["text"],
                           "source_ref": ref([*refs, c["handle"]]), "access_block_ref": ref([header]),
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
    doc, _ = recover.readfile(options.drawing)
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
