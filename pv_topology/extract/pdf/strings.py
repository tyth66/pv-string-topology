#!/usr/bin/env python3
"""Build PDF string topology from calibrated quadrilaterals, cables and outlined labels."""
from typing import Any

import argparse
from contextlib import ExitStack
from collections import Counter, defaultdict
import json
from itertools import pairwise
import math
from pathlib import Path
import re
import sys

import pymupdf
from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

from pv_topology.workspace.io import write_json_atomic as write_json
from pv_topology.extract.pdf.inverter_symbols import inverter_symbols
from pv_topology.extract.pdf.equipment_zones import equipment_captions, infer_equipment_zone_labels
from pv_topology.extract.pdf.string_legend import string_legend
from pv_topology.extract.pdf.linework import extract, triangle_chains, triangle_width_bands
from pv_topology.extract.sources import _load_pdf_page_readonly, source_info
from pv_topology.extract.pdf.regions import pdf_regions
from pv_topology.extract.linework_chains import interior_passages
from pv_topology.extract.access.pdf_tables import access_page, attach_pdf_access, parse_access_page, pdf_access_specs
from pv_topology.extract.semantics import resolve_profile
from pv_topology.extract.glyph.recognition import SHORT_LABEL, atlas_readings, counted_labels
from pv_topology.extract.glyph.runs import (fragmented_runs, glyph_runs, glyph_text, outlined_text_runs, record_fragments, record_glyph,
                            record_stroked_glyph, short_dash_config, stroked_glyph_runs, write_atlas)
from pv_topology.extract.pdf.raster_outlines import raster_outline_paths
from pv_topology.extract.pdf.raster_wiring import prepare_raster_wiring
from pv_topology.extract.pdf.polarity import annotate_polarity
from pv_topology.extract.pdf.split_shapes import rectangle_outlines
from pv_topology.extract.pdf.text_outlines import text_outline_paths


OUTLINE_CROPS = {"outline_bounds_pt": "text_outline_paths", "raster_outline_bounds_pt": "raster_outline_paths"}


def module_outlines(paths, module, bounds):
    strokes = module.get("strokes") or ([module["stroke"]] if "stroke" in module else [])
    if module.get("style") == "segmented_rectangles":
        return [(list(box(*rect).exterior.coords)[:-1], seqs, rect)
                for rect, seqs in rectangle_outlines(paths, bounds, module["size_bands_pt"], strokes=strokes)]
    scope = box(*bounds)
    w, h = module["size_pt"]
    tolerance = module["size_tolerance_pt"]
    if not strokes:
        raise ValueError("module.stroke or module.strokes is required")
    outlines: dict[Any, Any] = {}
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] not in ("qu", "re"):
            continue
        if path["stroke"] is None or not any(
                len(path["stroke"]) == len(target)
                and all(abs(a - b) <= 0.002 for a, b in zip(path["stroke"], target))
                for target in strokes):
            continue
        a, b, c, d = path["bbox_pt"]
        if not scope.covers(box(a, b, c, d)):
            continue
        item = path["items"][0]
        if item[0] == "qu":
            corners = item[1:]
        else:
            x0, y0, x1, y1 = item[1]
            corners = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
        edges = sorted(math.dist(a, b) for a, b in pairwise([*corners, corners[0]]))
        short, long = sorted((w, h))
        if any(abs(length - expected) > tolerance
               for length, expected in zip(edges, (short, short, long, long))):
            continue
        key = tuple(sorted(tuple(round(value, 3) for value in point) for point in corners))
        if key in outlines:
            outlines[key][1].append(path["seqno"])
        else:
            outlines[key] = corners, [path["seqno"]], path["bbox_pt"]
    return list(outlines.values())


def component_legend_outlines(words, outlines):
    """Identify an isolated component symbol adjacent to its legend caption."""
    if len(outlines) < 2:
        return set()
    polygons = [Polygon(corners) for corners, _, _ in outlines]
    excluded = set()
    for word in words:
        if "光伏组件" not in re.sub(r"\s+", "", word["text"]):
            continue
        wx0, wy0, _, wy1 = word["bbox_pt"]
        height = wy1 - wy0
        candidates = []
        for i, (_, _, (x0, y0, x1, y1)) in enumerate(outlines):
            gap, overlap = wx0 - x1, min(wy1, y1) - max(wy0, y0)
            if -1 <= gap <= 2 * height and overlap >= .5 * min(height, y1 - y0):
                candidates.append(i)
        if len(candidates) != 1:
            continue
        i = candidates[0]
        nearest = min(polygons[i].distance(polygon) for j, polygon in enumerate(polygons) if j != i)
        _, _, (x0, y0, x1, y1) = outlines[i]
        if nearest > max(x1 - x0, y1 - y0):
            excluded.add(tuple(sorted(outlines[i][1])))
    return excluded


def crosshatched_outlines(paths, modules, outlines, short_side):
    """Locate dense crossed diagonal strokes inside otherwise module-sized contours."""
    lines = []
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1:
            continue
        item = path["items"][0]
        if item[0] == "l" and path["width_pt"] and 0 < math.dist(item[1], item[2]) <= short_side / 2:
            lines.append(LineString(item[1:]))
    index = STRtree(lines)
    marked = []
    for module, outline in zip(modules, outlines, strict=True):
        a, b = list(outline.exterior.coords)[:2]
        axis = math.atan2(b[1] - a[1], b[0] - a[0])
        counts: Counter[Any] = Counter()
        for i in index.query(outline.buffer(0.01), predicate="covers"):
            a, b = lines[i].coords
            angle = math.degrees(math.atan2(b[1] - a[1], b[0] - a[0]) - axis) % 180
            if abs(angle - 45) <= 12:
                counts[45] += 1
            elif abs(angle - 135) <= 12:
                counts[135] += 1
        if min(counts[45], counts[135]) >= 12:
            marked.append({"module_id": module["module_id"], "source_ref": module["source_ref"],
                           "diagonal_segment_counts": [counts[45], counts[135]]})
    return marked


def native_labels(words, config, group_id, bounds, source_ref):
    pattern = re.compile(config["id_pattern"])
    word_limit = config.get("max_words_per_label", 2)
    lines = defaultdict(list)
    for word in words:
        lines[tuple(word["line"])].append(word)

    def parse(tokens):
        parsed = pattern.fullmatch("".join(word["text"].strip() for word in tokens))
        if parsed is None or not parsed[1]:
            return None
        boxes = [word["bbox_pt"] for word in tokens]
        bbox = [min(b[0] for b in boxes), min(b[1] for b in boxes),
                max(b[2] for b in boxes), max(b[3] for b in boxes)]
        if not bounds.covers(box(*bbox).centroid):
            return None
        named = parsed.groupdict()
        count = named.get("count")
        if "count" not in named and pattern.groups >= 2 and pattern.groupindex.get("group") != 2:
            count = parsed[2]
        return {
            "label_text": " ".join(word["text"].strip() for word in tokens),
            "native": True, "parsed_id": parsed[1],
            "plan_count": int(count) if count is not None else None,
            "group_id": named.get("group") or group_id,
            "source_ref": {**source_ref, "bbox": list(bbox)},
        }

    labels: list[Any] = []
    for line in lines.values():
        best: list[Any] = [None] * (len(line) + 1)
        best[0] = []
        for i, chosen in enumerate(best):
            if chosen is None:
                continue
            if i + 1 < len(best) and (best[i + 1] is None or len(chosen) > len(best[i + 1])):
                best[i + 1] = chosen
            for j in range(i + 1, min(len(line), i + word_limit) + 1):
                label = parse(line[i:j])
                if label is None:
                    continue
                candidate = chosen + [label]
                if best[j] is None or len(candidate) > len(best[j]):
                    best[j] = candidate
        labels.extend(best[-1])
    return labels


def region_labels(page, region, bounds, atlas=None, glyph_tolerance=None):
    config = region["label"]
    style = config.get("style")
    source_ref = {"page": page["page"], "region_id": region["region_id"], "coordinate_frame": "pdf_display_pt"}
    if style == "manual":
        scope = box(*bounds)
        labels: list[Any] = []
        for item in config["labels"]:
            if not scope.intersects(box(*item["bbox"])):
                continue
            group_id = item.get("group_id") or item["id"].rsplit("-", 1)[0]
            label = {"source_ref": {**source_ref, "bbox": item["bbox"], "manual": True},
                     "label_text": item["id"], "native": True, "parsed_id": item["id"],
                     "group_id": group_id,
                     "inverter_claims": [{"inverter_id": item.get("inverter_id") or group_id,
                                          "source": "manual_label"}]}
            if item.get("count"):
                label["plan_count"] = int(item["count"])
            labels.append(label)
        return labels
    if style == "counted_outlines":
        scope = box(*bounds)
        return [{"label_text": item["text"],
                 "source_ref": {**source_ref, "bbox": item["bbox"], "seqnos": item["seqnos"]}}
                for item in counted_labels(page["paths"]) if scope.covers(box(*item["bbox"]))]
    if style == "native_text":
        words = page["words"]
        if (legend := string_legend(words)) and config["id_pattern"] == legend["id_pattern"]:
            sample = box(*legend["example"])
            words = [w for w in words if not sample.covers(box(*w["bbox_pt"]))]
        return native_labels(words, config, config.get("group_id") or region.get("group_id"), box(*bounds), source_ref)
    if style == "rotated_stroked_labels":
        from pv_topology.extract.pdf.rotated_stroked_labels import rotated_stroked_labels

        return [dict(label, rotated=True)
                for label in rotated_stroked_labels(page["paths"], bounds, config, source_ref)]

    paths = page["paths"]
    label_fills = config.get("fills")
    fills = ({tuple(fill) for fill in label_fills} if label_fills
             else {tuple(color) for color in region.get("cable", {}).get("fill", [])} | {(0, 0, 0)})
    outline_crop = next((key for key in OUTLINE_CROPS if key in config), None)
    if style == "fragmented_three_dashes":
        scans, record = fragmented_runs(paths, config, bounds, fills), record_fragments
    elif style == "stroked_glyphs":
        scans, record = stroked_glyph_runs(paths, config, bounds), record_stroked_glyph
    else:
        if style == "outlined_text":
            if outline_crop:
                paths, bounds = page[OUTLINE_CROPS[outline_crop]], config[outline_crop]
            if outline_crop == "raster_outline_bounds_pt":
                fills = {(0, 0, 0)}
            scans = (([[path] for path in run], None) for run in outlined_text_runs(paths, config, bounds, fills))
        else:
            prefix = config.get("prefix_glyphs", 3)
            scans = (([[path] for path in run], run[prefix]["seqno"]) for run in glyph_runs(paths, config, bounds, fills))

        def record(slot, number, atlas, tolerance):
            return record_glyph(slot[0], number, atlas, tolerance, allow_curves=True)

    group_id = (config.get("group_id") or region.get("group_id")) if style == "outlined_text" else None
    labels = []
    for slots, dash in scans:
        run = [path for slot in slots for path in slot]
        bboxes = [path["bbox_pt"] for path in run]
        label = {"source_ref": {
            **source_ref,
            "bbox": [min(b[0] for b in bboxes), min(b[1] for b in bboxes),
                     max(b[2] for b in bboxes), max(b[3] for b in bboxes)]}}
        if outline_crop is None:
            label["source_ref"]["seqnos"] = [path["seqno"] for path in run]
        if dash is not None:
            label["dash_seqno"] = dash
        if group_id is not None:
            label["group_id"] = group_id
        if atlas is not None:
            label["glyphs"] = [record(slot, page["page"], atlas, glyph_tolerance) for slot in slots]
        labels.append(label)
    return labels


def boundary_label_candidates(page, region, labels):
    bounds = box(*region["bounds_pt"])
    frame = box(*page["display_bbox_pt"])
    if bounds.equals(frame):
        return []
    config = region["label"]
    reach = config["match_distance_pt"] + config.get("reach_pt", 0)
    height = config.get("glyph_height_pt", 0)
    margin = reach + (max(height) if isinstance(height, list) else height)
    expanded = bounds.buffer(margin, quad_segs=1, join_style="mitre").intersection(frame).bounds
    detected = {tuple(label["source_ref"]["bbox"]) for label in labels}
    return [{key: label[key] for key in ("source_ref", "label_text") if key in label}
            | {"already_detected": tuple(label["source_ref"]["bbox"]) in detected}
            for label in region_labels(page, region, expanded)
            if not bounds.covers(box(*label["source_ref"]["bbox"]))]


def prepare_region(page, source, region, x_offset, atlas, glyph_tolerance, multiple=False):
    number = page["page"]
    region_id = region["region_id"]
    height = page["display_bbox_pt"][3]
    bounds = region["bounds_pt"]
    module = region["module"]
    split = module.get("style") == "segmented_rectangles"
    small = module["size_bands_pt"][0][0] if split else min(module["size_pt"])

    def drawing(point):
        return [point[0] + x_offset, height - point[1]]

    symbols = list(inverter_symbols(page["paths"]))
    if symbols:
        excluded_ink = {seq for symbol in symbols for seq in symbol["symbol_ref"]["seqnos"]}
        page = dict(page, paths=[p for p in page["paths"] if p["seqno"] not in excluded_ink])
    found = module_outlines(page["paths"], module, bounds)
    excluded = {tuple(sorted(item["seqnos"])) for item in module.get("exclude_outlines", [])}
    if excluded:
        source_keys = Counter(tuple(sorted(seqs)) for _, seqs, _ in found)
        if any(source_keys[key] != 1 for key in excluded):
            raise ValueError(f"{region_id}: each exclude_outlines entry must match one detected outline")
    legend_excluded = component_legend_outlines(page.get("words", []), found)
    outlines, modules = [], []
    for i, (corners, seqs, bbox) in enumerate(found, 1):
        if tuple(sorted(seqs)) in excluded or tuple(sorted(seqs)) in legend_excluded:
            continue
        prefix = region_id if split and multiple else f"P{number}"
        mid = f"{prefix}-R{i}" if split else f"{prefix}-Q{seqs[0]}"
        modules.append({"module_id": mid, "polygon": list(map(drawing, corners)),
                        "source_ref": {"page": number, "region_id": region_id, "seqnos": seqs, "bbox": bbox,
                                       "coordinate_frame": "pdf_display_pt"}})
        outlines.append(Polygon(corners))

    issues = []
    expected = module.get("expected_count")
    if expected is not None and len(modules) != expected:
        issues.append({"description": f"Page {number} module inventory differs from the source count.",
                       "source_ref": {"page": number}, "expected_count": expected, "observed_count": len(modules)})

    cable = region["cable"]
    axes = extract({"source": source, "coordinate_frame": "pdf_display_pt", "pages": [page]},
                   argparse.Namespace(bounds=bounds, **cable))
    inset = module.get("member_inset_pt", small * 0.04)
    min_overlap = module.get("member_min_intersection_pt", small * 0.18)
    max_offset = module.get("member_max_center_offset_pt", float("inf"))
    interiors = [outline.buffer(-inset) if inset else outline for outline in outlines]
    index = STRtree(interiors)

    # The same pen often draws roofs and cables. Keep clipped strokes and any
    # contact with an interior, even if too short or off-center for membership.
    for issue in axes["unresolved"]:
        source_ref = dict(issue)
        strokes = source_ref.pop("polylines_pt", ())
        if strokes and modules and not any(
            len(index.query(LineString(points), predicate="intersects")) for points in strokes
        ):
            continue
        if "bbox" not in source_ref and source_ref.get("bbox_pt") is not None:
            source_ref["bbox"] = list(source_ref["bbox_pt"])
        if issue.get("reason") == "clipped_by_bounds":
            issues.append({
                "reason": "clipped_by_bounds",
                "description": (
                    f"Page {number} cable sequence {issue['seqnos']} crosses region bounds "
                    f"{[round(value, 1) for value in bounds]} and is clipped; its bbox_pt "
                    f"{[round(value, 1) for value in issue['bbox_pt']]} extends past them. "
                    "Widen the region to cover that bbox and re-extract."),
                "source_ref": source_ref,
            })
        else:
            issues.append({"description": f"Page {number} cable axis requires review.", "source_ref": source_ref})
    if not axes["candidates"]:
        issues.append({"description": f"Page {number} has no cable candidates in the calibrated crop.",
                       "source_ref": {"page": number}})

    def crossings(line):
        for i in index.query(line, predicate="intersects"):
            crossing = line.intersection(interiors[i])
            center = outlines[i].centroid
            if crossing.length > min_overlap and line.distance(center) <= max_offset:
                yield int(i), crossing, center

    routes, route_offsets = [], []
    for candidate in axes["candidates"]:
        line = LineString(candidate["points_pt"])
        hits, ambiguous_crossings, offsets = [], [], {}
        for i, crossing, center in crossings(line):
            ranked = interior_passages(line, crossing, center)
            hits.append((ranked[0][1], i))
            offsets[modules[i]["module_id"]] = ranked[0][0]
            if len(ranked) > 1 and math.isclose(ranked[0][0], ranked[1][0], abs_tol=.001):
                ambiguous_crossings.append({"module_id": modules[i]["module_id"],
                                            "passages": [{"center_offset_pt": distance, "stations_pt": [start, end]}
                                                         for distance, start, end in ranked]})
        hits.sort()
        ref = {"page": number, "region_id": region_id,
               "seqnos": candidate["seqnos"], "coordinate_frame": "pdf_display_pt"}
        if "path_items" in candidate:
            ref["path_items"] = candidate["path_items"]
        if candidate.get("points_pt"):
            xs, ys = zip(*candidate["points_pt"])
            ref["bbox"] = [min(xs), min(ys), max(xs), max(ys)]
        if not hits:
            if (cable["encoding"] == "stroked-polylines" and modules
                    and not len(index.query(line, predicate="intersects"))):
                continue
            issues.append({"description": f"Page {number} cable axis has no component interior crossings.",
                           "source_ref": ref, "points_pt": candidate["points_pt"]})
            continue
        route = {
            "ordered_module_ids": [modules[i]["module_id"] for _, i in hits],
            "source_ref": ref, "source_color": candidate.get("fill", candidate.get("stroke")),
            "source_polyline_pt": candidate["points_pt"],
            "source_polyline_xy": list(map(drawing, candidate["points_pt"])),
        }
        if ambiguous_crossings:
            route["ambiguous_crossings"] = ambiguous_crossings
        routes.append(route)
        route_offsets.append(offsets)

    if modules and not routes and axes["candidates"]:
        issues.append({"description": f"Page {number} has no cable axis crossing any component interior.",
                       "source_ref": {"page": number, "region_id": region_id, "bounds_pt": bounds}})

    channel_radius = small / 2
    claimants = defaultdict(list)
    for r, route in enumerate(routes):
        for module_id in route["ordered_module_ids"]:
            claimants[module_id].append(r)
    for module_id, holders in claimants.items():
        if len(holders) < 2:
            continue
        inside = [r for r in holders if route_offsets[r][module_id] <= channel_radius]
        if len(inside) != 1:
            continue
        owner = inside[0]
        for r in holders:
            if r == owner:
                continue
            routes[r]["ordered_module_ids"] = [mid for mid in routes[r]["ordered_module_ids"] if mid != module_id]
            if "ambiguous_crossings" in routes[r]:
                routes[r]["ambiguous_crossings"] = [item for item in routes[r]["ambiguous_crossings"]
                                                    if item["module_id"] != module_id]

    if not region.get("skip_polarity"):
        annotate_polarity(routes, page["paths"], page=number, region_id=region_id, bounds=bounds)

    width_trials = []
    owners = Counter(mid for route in routes for mid in route["ordered_module_ids"])
    shared = sum(count > 1 for count in owners.values())
    missing = len(modules) - len(owners)
    if cable["encoding"] == "filled-triangles" and modules and (shared or not routes):
        strips, bands = triangle_width_bands(page, bounds, cable)
        for band in bands:
            claims: Counter[Any] = Counter()
            with_components = 0
            examples = []
            for _, seqnos, points, _ in triangle_chains(strips, band, cable["min_span"], cable["join_tolerance"]):
                if points is None or len(set(points)) < 2:
                    continue
                line = LineString(points)
                if not line.is_simple:
                    continue
                members = [i for i, _, _ in crossings(line)]
                if members:
                    claims.update(members)
                    with_components += 1
                    examples.append((len(members), seqnos, line.bounds))
            trial_shared = sum(count > 1 for count in claims.values())
            trial_missing = len(modules) - len(claims)
            if trial_shared <= shared and trial_missing <= missing and (trial_shared, trial_missing) != (shared, missing):
                width_trials.append({
                    "width_range_pt": band, "axes_with_crossings": with_components,
                    "shared_components": trial_shared, "unassigned": trial_missing,
                    "source_refs": [
                        {"page": number, "bbox": [max(bounds[0], x0 - small), max(bounds[1], y0 - small),
                                                  min(bounds[2], x1 + small), min(bounds[3], y1 + small)],
                         "seqnos": seqnos}
                        for _, seqnos, (x0, y0, x1, y1) in sorted(examples, reverse=True)[:2]
                    ],
                })
        width_trials.sort(key=lambda item: (item["unassigned"], item["shared_components"], item["axes_with_crossings"]))

    labels = region_labels(page, region, bounds, atlas, glyph_tolerance)
    if region.get("labels"):
        additions = region_labels(page, {**region, "label": {"style": "manual", "labels": region["labels"]}}, bounds)
        replaced = [box(*entry["source_ref"]["bbox"]) for entry in additions]
        labels = [entry for entry in labels if not any(
            patch.intersects(box(*entry["source_ref"]["bbox"])) for patch in replaced)] + additions
    label_style = region["label"].get("style")
    if not labels and (modules or routes or OUTLINE_CROPS.keys() & region["label"].keys()):
        detail = {"native_text": "native text labels",
                  "outlined_text": "outlined label runs; check fills, glyph_height_pt, character_gap_pt and baseline_tolerance_pt"
                  }.get(label_style, "label glyph runs; check label colors, prefix_glyphs and glyph_height_pt")
        issues.append({"description": f"Page {number} has no {detail} in the calibrated crop.", "reason": "no_labels",
                       "source_ref": {"page": number, "region_id": region_id, "bounds_pt": bounds}})

    captions = equipment_captions(page.get("words", []), bounds)
    for caption in captions:
        caption["source_ref"] = {"page": number, "region_id": region_id,
                                  "coordinate_frame": "pdf_display_pt", "bbox": caption["bbox"]}

    return {
        "page": number, "region_id": region_id, "roof": region.get("roof"), "bounds_pt": bounds,
        "unrotated_to_display": page["unrotated_to_display"],
        "offset_x_pt": x_offset, "page_height_pt": height, "calibration": region,
        "source_module_count": expected, "modules": modules, "routes": routes, "labels": labels,
        "equipment_captions": captions,
        "drawing_frames": axes.get("drawing_frames", []),
        "closed_rectangles": axes.get("closed_rectangles", []),
        "crosshatched_component_candidates": crosshatched_outlines(page["paths"], modules, outlines, small),
        "boundary_label_candidates": boundary_label_candidates(page, region, labels),
        "inverter_symbols": [s for s in symbols if box(*bounds).covers(box(*s["symbol_ref"]["bbox"]))],
        "width_trials": width_trials[:3],
        "unresolved": issues,
    }


def prepare_raster_region(original_page, page, region, x_offset, atlas, glyph_tolerance):
    number, region_id = page["page"], region["region_id"]
    height, bounds = page["display_bbox_pt"][3], region["bounds_pt"]

    def ref(bbox):
        return {"page": number, "region_id": region_id, "coordinate_frame": "pdf_display_pt", "bbox": bbox}

    labels = region_labels(page, region, bounds, atlas, glyph_tolerance)
    found = prepare_raster_wiring(original_page, region, labels, atlas, glyph_tolerance)
    modules = [
        {"module_id": f"{region_id}-M{i}", "source_ref": ref(item["bbox"]),
         "polygon": [[x + x_offset, height - y] for x, y in item["polygon"]]}
        for i, item in enumerate(found["modules"], 1)
    ]
    ports = [
        {"source_ref": ref(port["bbox"]),
         "readings": [{"source_ref": ref(item["bbox"]), "glyphs": item["glyphs"]} for item in port["readings"]]}
        for port in found["ports"]
    ]
    rows, routes, issues = [], [], []
    for row in found["rows"]:
        label_ref = labels[row["label_index"]]["source_ref"]
        source_ref = ref(row["bbox"]) if "bbox" in row else label_ref
        members = [modules[i]["module_id"] for i in row["module_indices"]]
        spans = [
            {"points_pt": span["points"],
             "gaps": [{"source_ref": ref(gap["bbox"]), "length_pt": gap["length_pt"]} for gap in span["gaps"]]}
            for span in row.get("spans", [])
        ]
        reading = {"label_index": row["label_index"], "label_ref": label_ref, "source_ref": source_ref,
                   "observed_module_ids": members, "status": row["status"], "spans": spans}
        if row["status"] == "traced":
            reading["port_index"] = row["port_index"]
            points = [point for span in spans for point in span["points_pt"]]
            routes.append({"ordered_module_ids": members, "source_ref": source_ref, "source_polyline_pt": points})
        else:
            reading["reason"] = row["reason"]
        rows.append(reading)
    if not labels:
        issues.append({"reason": "pdf_raster_no_labels", "description": "No string label runs in the scan crop.",
                       "source_ref": ref(region["label"]["raster_outline_bounds_pt"])})
    return {"page": number, "region_id": region_id, "roof": region.get("roof"), "bounds_pt": bounds,
            "unrotated_to_display": page["unrotated_to_display"], "offset_x_pt": x_offset,
            "page_height_pt": height, "calibration": region, "source_module_count": None,
            "modules": modules, "routes": routes, "labels": labels, "unresolved": issues,
            "raster_wiring": {"ports": ports, "rows": rows}}


def read_access_tables(source_path, config, *, tables_only=False):
    tables = []
    semantics = resolve_profile(config.get("semantic_profile"))
    with ExitStack() as stack:
        documents = {}
        for table in pdf_access_specs(config):
            table_path = Path(table.get("source", source_path)).resolve()
            if table_path not in documents:
                documents[table_path] = (stack.enter_context(pymupdf.open(table_path)), source_info(table_path))
            table_doc, table_source = documents[table_path]
            number = table["page"]
            if not 1 <= number <= len(table_doc):
                raise ValueError(f"Access-table page must be in 1..{len(table_doc)}: {number}")
            tables.append(parse_access_page(access_page(_load_pdf_page_readonly(table_path, number, detailed=True)),
                                            table["data_x_bounds_pt"], table["row_tolerance_pt"],
                                            table["column_tolerance_pt"], table.get("inverter_id_pattern"),
                                            table.get("title", "逆变器接入表格"), table_source,
                                            table.get("divider_fill"),
                                            table.get("divider_max_width_pt", 1.0), semantics=semantics))
    return tables


def prepare(source_path, config, output, *, quiet=False):
    source = source_info(source_path)
    atlas: list[Any] = []
    regions: list[Any] = []
    offset = 0
    configured = pdf_regions(config)
    duplicates = Counter(region["page"] for region in configured)
    outline_crops = defaultdict(list)
    for region in configured:
        if "outline_bounds_pt" in region["label"]:
            outline_crops[region["page"]].append(region["label"]["outline_bounds_pt"])
    pages = {}
    with pymupdf.open(source_path) as document:
        for region in configured:
            number = region["page"]
            if not 1 <= number <= len(document):
                raise ValueError(f"Page must be in 1..{len(document)}: {number}")
            if number not in pages:
                page = _load_pdf_page_readonly(source_path, number, detailed=True)
                if number in outline_crops:
                    page = {**page, "text_outline_paths": text_outline_paths(document[number - 1], outline_crops[number])}
                pages[number] = page, offset
                offset += page["display_bbox_pt"][2] + 48
            page, page_offset = pages[number]
            if not box(*page["display_bbox_pt"]).covers(box(*region["bounds_pt"])):
                raise ValueError(f"{region['region_id']} has extraction bounds outside the original PDF page.")
            if "raster_outline_bounds_pt" in region["label"]:
                crop = region["label"]["raster_outline_bounds_pt"]
                page = {**page, "raster_outline_paths": raster_outline_paths(document[number - 1], crop)}
            if "raster_wiring" in region:
                regions.append(prepare_raster_region(document[number - 1], page, region, page_offset, atlas,
                                                     config.get("glyph_distance", .1)))
            else:
                regions.append(prepare_region(page, source, region, page_offset, atlas, config.get("glyph_distance", .25),
                                              duplicates[number] > 1))
    tables = read_access_tables(source_path, config)
    try:
        output.mkdir(parents=True)
    except FileExistsError as exc:
        raise ValueError("--out-dir must be a new directory") from exc
    sheets = write_atlas(atlas, output / "glyph-atlas.png")
    write_json(output / "prepared.json", {"source": source, "regions": regions, "access_table": tables,
        "automatic_glyphs": atlas_readings(regions, atlas), "glyph_review_sheets": sheets, "glyphs": [
        {key: entry[key] for key in ("id", "page", "seqno", "bbox", "uses", "max_distance") if key in entry}
        for entry in atlas
    ]})
    if not quiet:
        print(json.dumps({"regions": [
            {"page": region["page"], **{key: len(region[key]) for key in ("modules", "routes", "labels", "unresolved")}}
            for region in regions], "glyphs": len(atlas), "access_rows": sum(len(table["rows"]) for table in tables)},
            ensure_ascii=False))


def associate_labels(region, glyph_map, issues):
    if not region["labels"]:
        return {}
    routes = region["routes"]
    lines = [LineString(route["source_polyline_pt"]) for route in routes]
    index = STRtree(lines)
    by_route = defaultdict(list)
    pending = defaultdict(list)
    label_config = region["calibration"]["label"]
    reach = label_config["match_distance_pt"]
    margin = label_config["match_margin_pt"]
    counted = label_config.get("style") == "counted_outlines"
    pattern = label_config.get("id_pattern")
    if short_dash_config(label_config):
        pattern = f"({SHORT_LABEL.pattern})"
    if pattern is None:
        patterns = {"fragmented_three_dashes": r"([A-Za-z0-9]{2}[0-9]{2}-[0-9]{2})-(?:MTTP|MPPT)([0-9])-(\d{2})",
                    "stroked_glyphs": r"([A-Za-z0-9][A-Za-z0-9#_]*(?:\([0-9]+\))?-[0-9]+)(?:\(([0-9]+)(?:[^\W\d_]+)?\))?"}
        pattern = patterns.get(label_config.get("style"), r"([A-Za-z0-9]+-[0-9]+)(?:\(([0-9]+)\))?")
    pattern = re.compile(pattern)
    for label in region["labels"]:
        ref = label["source_ref"]
        token = label.get("label_text") or glyph_text(label["glyphs"], glyph_map)
        label = {**label, "label_text": token}
        bounds = box(*ref["bbox"])
        point = bounds.centroid
        rank = sorted((lines[i].distance(point), int(i))
                      for i in index.query(point, predicate="dwithin", distance=reach + margin))
        close = [(d, i) for d, i in rank if d == rank[0][0] or d - rank[0][0] < margin]
        box_hits = [(lines[i].intersection(bounds).length, i) for _, i in rank
                    if label.get("rotated") and lines[i].intersects(bounds)]
        unique_box = box_hits[0][1] if len(box_hits) == 1 and box_hits[0][0] > 0 else None
        if unique_box is not None:
            rank = sorted(rank, key=lambda item: item[1] != unique_box)
        fits = (len(close) == 1 and close[0][0] <= reach) or unique_box is not None
        parsed = None if label.get("native") else pattern.fullmatch(token)
        label_id = label.get("parsed_id") if label.get("native") else parsed[1] if parsed else None
        label["parsed_id"] = label_id
        if parsed and label_config.get("style") == "fragmented_three_dashes" and len(parsed.groups()) >= 3:
            label.update(plan_mppt=f"MPPT{parsed[2]}", plan_count=int(parsed[3]))
        elif parsed and len(parsed.groups()) >= 2 and parsed[2] is not None:
            label["plan_count"] = int(parsed[2])
        if not label_id or not fits:
            tied = [(d, i) for d, i in close if d <= reach]
            count = label.get("plan_count")
            external = not rank and label_id and count is not None
            if external:
                rank = sorted((lines[idx].distance(bounds), int(idx))
                              for idx in index.query(bounds, predicate="dwithin", distance=reach + margin))
                if len(rank) == 1 and rank[0][0] <= reach:
                    tied = rank
            if counted and external and rank and rank[0][0] <= reach:
                # A long label can extend into an array gap. Require its box and centre
                # to independently select the same cable, before considering any counts.
                nearest = rank[0][1]
                if ((len(rank) == 1 or rank[0][0] < rank[1][0])
                        and all(lines[nearest].distance(point) + margin <= lines[i].distance(point)
                                for _, i in rank[1:])):
                    by_route[nearest].append(label)
                    continue
            observed = [routes[i].get("ordered_module_ids", []) for _, i in tied]
            issue = {"description": f"Page {region['page']} label or cable match requires review.",
                     "reason": "pdf_label_route_match", "label_text": token, "source_ref": ref,
                     "candidate_paths": [{"distance_pt": d, "member_count": len(routes[i].get("ordered_module_ids", [])),
                                          **routes[i]["source_ref"]} for d, i in (tied or rank[:2])]}
            if label_id:
                issue["candidate_string_id"] = label_id
            if count is not None:
                issue["declared_count"] = count
            if counted:
                issues.append(issue)
                continue
            if (label_id and count is not None and (external or len(tied) > 1) and all(observed)
                    and not any(routes[i].get("ambiguous_crossings") for _, i in tied)
                    and len({mid for ids in observed for mid in ids}) == sum(map(len, observed))):
                matches = [i for (_, i), ids in zip(tied, observed) if len(ids) == count]
                if len(matches) == 1:
                    method = "unique_bbox_declared_count" if external else "unique_nearby_declared_count"
                    label["match_evidence"] = {"method": method,
                                               "declared_count": count, "candidates": issue["candidate_paths"]}
                    pending[matches[0]].append((label, issue))
                    continue
            unclaimed = [(d, i) for d, i in rank if i not in by_route]
            if (label_id and count is not None and len(unclaimed) == 1
                    and len(routes[unclaimed[0][1]].get("ordered_module_ids", [])) == count
                    and not routes[unclaimed[0][1]].get("ambiguous_crossings")):
                label["match_evidence"] = {"method": "unique_unclaimed_declared_count",
                                           "declared_count": count, "candidates": issue["candidate_paths"]}
                pending[unclaimed[0][1]].append((label, issue))
                continue
            if label_id and count is None and not counted and not rank:
                box_rank = sorted((lines[idx].distance(bounds), int(idx))
                                  for idx in index.query(bounds, predicate="dwithin", distance=reach + margin))
                box_close = [(d, i) for d, i in box_rank
                             if d == box_rank[0][0] or d - box_rank[0][0] < margin] if box_rank else []
                if (len(box_close) == 1 and box_close[0][0] <= reach
                        and box_close[0][1] not in by_route
                        and not routes[box_close[0][1]].get("ambiguous_crossings")):
                    distance, nearest = box_close[0]
                    label["match_evidence"] = {
                        "method": "unique_bbox",
                        "candidates": [{"distance_pt": distance,
                                        "member_count": len(routes[nearest].get("ordered_module_ids", [])),
                                        **routes[nearest]["source_ref"]}],
                    }
                    by_route[nearest].append(label)
                    continue
            issues.append(issue)
            continue
        selected = by_route[rank[0][1]]
        overprint = label_config.get("overprint_tolerance_pt", 0)
        if overprint:
            duplicate = next((p for p in selected if p["label_text"] == token and all(
                abs(a - b) <= overprint for a, b in zip(p["source_ref"]["bbox"], ref["bbox"])
            )), None)
            if duplicate is not None:
                old = duplicate["source_ref"]
                x, y, u, v = old["bbox"]
                a, b, c, d = ref["bbox"]
                duplicate["source_ref"] = {**old, "seqnos": sorted(set(old["seqnos"] + ref["seqnos"])),
                                           "bbox": [min(x, a), min(y, b), max(u, c), max(v, d)]}
                continue
        selected.append(label)
    for route, proposed in pending.items():
        if route not in by_route and len(proposed) == 1:
            by_route[route].append(proposed[0][0])
        else:
            issues.extend(issue for _, issue in proposed)
    return by_route


def raster_port_reading(port, glyph_map):
    readings = port["readings"]
    if len(readings) != 1:
        return None
    reading = readings[0]
    text = glyph_text(reading["glyphs"], glyph_map)
    if re.fullmatch(r"MPPT[0-9]+", text):
        return {"mppt": text, "source_ref": reading["source_ref"], "bracket_ref": port["source_ref"]}
    return None


def add_raster_manifest_rows(region, glyph_map, labels, routes, issues):
    wiring = region["raster_wiring"]
    pattern = re.compile(region["calibration"]["label"]["id_pattern"])
    for row in wiring["rows"]:
        index = row["label_index"]
        reading = region["labels"][index]
        token = glyph_text(reading["glyphs"], glyph_map)
        parsed = pattern.fullmatch(token)
        if parsed is None or not parsed[1] or "?" in token:
            issues.append({"description": "Scanned string label did not decode to the configured format.",
                           "source_ref": reading["source_ref"], "label_text": token,
                           "reason": "pdf_raster_label_unresolved"})
            continue
        printed = parsed[1]
        sid = f"{printed}@{region['region_id']}-{index + 1}"
        label = {"string_id": sid, "original_string_id": printed, "label_text": token,
                 "group_id": reading.get("group_id"), "source_ref": reading["source_ref"],
                 "expected_count": None, "evidence": "String label outlined from the original scan crop."}
        labels.append(label)
        if row["status"] != "traced":
            issues.append({"reason": f"pdf_raster_{row['status']}", "description": row["reason"], "string_id": sid,
                           "source_ref": row["source_ref"], "label_ref": row["label_ref"],
                           "candidate_module_ids": row["observed_module_ids"], "candidate_spans": row["spans"]})
            continue
        port = raster_port_reading(wiring["ports"][row["port_index"]], glyph_map)
        if port:
            label["electrical_assignment"] = {
                "status": "confirmed", "mppt": port["mppt"], "terminal": None,
                "claims": [{**port, "route_ref": row["source_ref"],
                            "association_basis": "Traced scanned wiring reaches the labelled MPPT bracket."}],
            }
        else:
            issues.append({"description": "The reached MPPT bracket has no uniquely decoded port text.",
                           "reason": "pdf_raster_port_unresolved", "string_id": sid,
                           "source_ref": wiring["ports"][row["port_index"]]["source_ref"]})
        routes.append({
            "string_id": sid, "status": "partial", "member_ids": row["observed_module_ids"],
            "source_ref": row["source_ref"],
            "trace_evidence": ["Visible schematic symbols and traced scan segments. Omitted modules remain unknown."],
            "raster_trace": {"source_ref": row["source_ref"], "spans": row["spans"],
                             "observed_module_ids": row["observed_module_ids"],
                             "bracket_ref": wiring["ports"][row["port_index"]]["source_ref"]},
        })


def _label_group(label):
    sid = label["parsed_id"]
    return label.get("group_id") or (sid.split("-", 1)[0] if "-" in sid else None)


def _terminal_members(region, matched):
    """Check short terminal strokes only after the label has been bound to a route."""
    routes = region["routes"]
    targets = {}
    for i, labels in matched.items():
        route = routes[i]
        if len(labels) != 1 or route.get("ambiguous_crossings") or labels[0].get("match_evidence"):
            continue
        count = labels[0].get("plan_count")
        size = len(route["ordered_module_ids"])
        if count and size >= 2 and 0 < count - size <= 2 and not labels[0]["source_ref"].get("manual"):
            targets[i] = count
    if not targets or not region["modules"]:
        return {}
    config = region["calibration"]["module"]
    if "member_min_intersection_pt" in config:
        return {}
    small = config["size_bands_pt"][0][0] if config.get("style") == "segmented_rectangles" else min(config["size_pt"])
    inset = max(.1 * small, config.get("member_inset_pt", 0))
    radius = min(.4 * small, config.get("member_max_center_offset_pt", math.inf))
    modules = {m["module_id"]: m for m in region["modules"]}
    unowned = modules.keys() - {mid for route in routes for mid in route["ordered_module_ids"]}
    if not unowned:
        return {}
    axes = [LineString(r["source_polyline_pt"]) for r in routes]
    for issue in region["unresolved"]:
        if issue.get("points_pt"):
            axes.append(LineString(issue["points_pt"]))
        elif issue.get("source_ref", {}).get("bbox"):
            axes.append(box(*issue["source_ref"]["bbox"]))
    index = STRtree(axes)
    tips: Any = defaultdict(lambda: defaultdict(list))
    for mid in unowned:
        cell = Polygon([(x - region["offset_x_pt"], region["page_height_pt"] - y)
                        for x, y in modules[mid]["polygon"]])
        hits = index.query(cell, predicate="intersects")
        if len(hits) != 1 or hits[0] not in targets:
            continue
        i = int(hits[0])
        points, members = routes[i]["source_polyline_pt"], routes[i]["ordered_module_ids"]
        for end, step in ((0, 1), (-1, -1)):
            tip = Point(points[end])
            if not cell.buffer(-inset).contains(tip):
                continue
            leg = LineString([points[end], points[end + step]])
            center = cell.centroid
            if leg.project(center) or tip.distance(center) > radius:
                continue
            first, second = (box(*modules[members[j]]["source_ref"]["bbox"]).centroid for j in (end, end + step))
            predicted = Point(2 * first.x - second.x, 2 * first.y - second.y)
            if max(leg.distance(first), leg.distance(second), center.distance(predicted)) <= .1 * small:
                tips[i][end].append(mid)
    extensions = {}
    for i, ends in tips.items():
        members = [*ends[0], *routes[i]["ordered_module_ids"], *ends[-1]]
        if max(map(len, ends.values())) == 1 and len(members) == len(set(members)) == targets[i]:
            extensions[i] = members
    return extensions


def apply_plan_claims(label, path, issues, count, mppt):
    """Keep printed values as evidence even when the traced membership differs."""
    raw, ref = label.get("label_text"), label["source_ref"]
    if count is not None:
        traced = len(path["ordered_module_ids"])
        label["count_claims"] = [{"count": count, "label_text": raw, "source_ref": ref}]
        if traced == count:
            label["expected_count"] = count
        else:
            issues.append({"description": "PDF plan count differs from the traced component count.",
                           "reason": "pdf_plan_count", "string_id": label["string_id"],
                           "declared_count": count, "traced_count": traced,
                           "source_ref": ref, "route_source_ref": path["source_ref"]})
    if mppt:
        label["electrical_assignment"] = {
            "status": "confirmed", "mppt": mppt, "terminal": None,
            "claims": [{"mppt": mppt, "label_text": raw, "source_ref": ref}],
        }


def build_manifest(prepared, glyph_map):
    issues: list[Any] = []
    linked: list[Any] = []
    modules: list[Any] = []
    source_regions: list[Any] = []
    labels: list[Any] = []
    routes: list[Any] = []
    geometry_verified = True
    for region in prepared["regions"]:
        issues.extend(region["unresolved"])
        if any(issue.get("reason") == "clipped_by_bounds" for issue in region["unresolved"]):
            geometry_verified = False
        modules.extend(region["modules"])
        source_count = region["source_module_count"]
        if source_count is not None and source_count != len(region["modules"]):
            geometry_verified = False
        source_regions.append({key: region[key] for key in (
            "page", "roof", "bounds_pt", "unrotated_to_display", "offset_x_pt",
            "page_height_pt", "source_module_count", "calibration",
        )})
        if "region_id" in region:
            source_regions[-1]["region_id"] = region["region_id"]
        if region.get("equipment_captions"):
            source_regions[-1]["equipment_captions"] = region["equipment_captions"]
        if "raster_wiring" in region:
            geometry_verified = False
            add_raster_manifest_rows(region, glyph_map, labels, routes, issues)
            continue
        matched = associate_labels(region, glyph_map, issues)
        extended = _terminal_members(region, matched)
        adjusted_routes = []
        for i, route in enumerate(region["routes"]):
            if i in extended:
                route = {**route, "ordered_module_ids": extended[i],
                         "terminal_module_ids": [mid for mid in extended[i] if mid not in route["ordered_module_ids"]]}
            adjusted_routes.append(route)
        infer_equipment_zone_labels({**region, "routes": adjusted_routes}, matched)
        for i, route in enumerate(adjusted_routes):
            chosen = matched.get(i, [])
            label = chosen[0] if len(chosen) == 1 else None
            if label is None:
                issues.append({"description": "A PDF cable has no uniquely matched string label.", "reason": "missing_label",
                               "source_ref": route["source_ref"], "candidate_labels": chosen})
            linked.append((route, label))

    names = Counter(label["parsed_id"] for _, label in linked if label is not None)
    nearby_groups = defaultdict(set)
    for route, label in linked:
        if label is not None and names[label["parsed_id"]] == 1:
            group = _label_group(label)
            if group is not None:
                nearby_groups[route["source_ref"]["page"], tuple(route["source_color"])].add(group)

    def color_corroborates(route, group):
        return (group is not None
                and nearby_groups[route["source_ref"]["page"], tuple(route["source_color"])] == {group})

    for path, reading in linked:
        page, seqnos = path["source_ref"]["page"], path["source_ref"]["seqnos"]
        wire = f"wire{seqnos[0]}"
        if items := path["source_ref"].get("path_items"):
            wire += f".{items[0]['start']}"
        if reading is None:
            sid, group, raw, ref = f"P{page}-{wire}", None, None, path["source_ref"]
        else:
            raw, ref = reading["label_text"], reading["source_ref"]
            sid = reading["parsed_id"]
            group = _label_group(reading)
            if names[sid] > 1:
                location = reading["dash_seqno"] if "dash_seqno" in reading else wire
                sid = f"{sid}@P{page}-{location}"
                if not reading.get("group_id") and not color_corroborates(path, group):
                    group = None
                issues.append({"reason": "duplicate_label", "original_string_id": reading["parsed_id"],
                               "description": f"String label {raw} repeats on separate cable paths.",
                               "string_id": sid, "label_text": raw, "source_ref": ref,
                               "candidate_group_ids": sorted(nearby_groups[page, tuple(path["source_color"])])})
        if "seqnos" in ref:
            evidence = f"PDF page {page}, drawing sequences {ref['seqnos']}."
        else:
            evidence = f"PDF page {page}, label bbox {ref.get('bbox')}."
        if reading is not None and reading.get("basis"):
            evidence = f"{reading['basis']} {evidence}"
        label = {"string_id": sid, "group_id": group, "expected_count": None, "source_ref": ref,
                 "evidence": evidence}
        if reading is not None and reading.get("inverter_claims"):
            label["inverter_claims"] = reading["inverter_claims"]
        if raw is not None:
            label["label_text"] = raw
            original = reading.get("original_parsed_id") if reading is not None else None
            if original is None and reading is not None and sid != reading["parsed_id"]:
                original = reading["parsed_id"]
            if original is not None:
                label["original_string_id"] = original
        if reading is not None:
            if reading.get("status"):
                label["status"] = reading["status"]
            if reading.get("equipment_zone"):
                label["equipment_zone"] = reading["equipment_zone"]
            apply_plan_claims(label, path, issues, reading.get("plan_count"), reading.get("plan_mppt"))
        labels.append(label)
        if ambiguous := path.get("ambiguous_crossings"):
            issues.append({"description": "PDF route has multiple equally close interior crossings of a component.",
                           "reason": "ambiguous_crossings",
                           "string_id": sid, "source_ref": path["source_ref"], "candidate_crossings": ambiguous})
            routes.append({"string_id": sid, "status": "membership_only", "member_ids": path["ordered_module_ids"],
                           "trace_evidence": [f"PDF page {page}, cable sequences {seqnos} and interior crossings."],
                           **{key: value for key, value in path.items()
                              if key not in ("ordered_module_ids", "ambiguous_crossings")}})
        else:
            match = reading.get("match_evidence") if reading is not None else None
            route_evidence = [f"PDF page {page}, cable sequences {seqnos} and ordered interior crossings."]
            if path.get("terminal_module_ids"):
                route_evidence.append("Terminal strokes enter the next aligned cells at the measured row spacing "
                                      "and complete the independently matched label count.")
            if match:
                if match["method"] == "unique_bbox_declared_count":
                    route_evidence.append("Only one cable was near the label bounds and matched the printed module count.")
                elif match["method"] == "unique_bbox":
                    route_evidence.append("Only one cable was uniquely nearest to the printed label bounds.")
                else:
                    route_evidence.append("One nearby cable matched the printed string count among disjoint candidate paths.")
                label["match_evidence"] = match
            routes.append({"string_id": sid, "status": "inferred" if match else "traced", "direction_basis": "canonical",
                           "trace_evidence": route_evidence, **path})

    identity = prepared["source"]
    source = {
        "name": Path(identity["file"]).name, **identity, "coordinate_frame": "drawing_xy", "units": "PDF display pt",
        "regions": source_regions, "geometry_completeness": "complete" if geometry_verified else "partial",
        "geometry_evidence": "Calibrated closed component outlines counted by source page.",
        "label_completeness": "partial" if issues else "complete",
        "label_evidence": "Outlined label glyphs and nearest distinct source cable on each page.",
    }
    manifest = {"source": source, "inventory": {"type": "explicit", "modules": modules},
                "labels": labels, "routes": routes, "unresolved": issues}
    if access := prepared.get("access_table"):
        attach_pdf_access(manifest, access)
    return manifest


def parser_for():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    p = commands.add_parser("prepare", help="Trace source geometry and produce the glyph atlas")
    p.add_argument("pdf", type=Path)
    p.add_argument("calibration", type=Path)
    p.add_argument("--out-dir", type=Path, required=True)
    p = commands.add_parser("build", help="Apply the reviewed glyph map and compile topology")
    p.add_argument("prepared", type=Path)
    p.add_argument("glyph_map", type=Path)
    p.add_argument("--out-dir", type=Path, required=True)
    return parser


def run(args):
    if args.command == "prepare":
        try:
            config = json.loads(args.calibration.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from None
    else:
        try:
            prepared = json.loads(args.prepared.read_text(encoding="utf-8"))
            glyph_map = json.loads(args.glyph_map.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from None
    if args.command == "prepare":
        try:
            prepare(args.pdf, config, args.out_dir)
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from None
        return 0
    try:
        manifest = build_manifest(prepared, glyph_map)
        args.out_dir.mkdir(parents=True)
    except FileExistsError:
        raise SystemExit("--out-dir must be a new directory") from None
    except (KeyError, TypeError) as exc:
        raise SystemExit(f"prepared data is malformed: {exc}") from None
    write_json(args.out_dir / "extraction_manifest.json", manifest)
    return 0


def main():
    return run(parser_for().parse_args())


if __name__ == "__main__":
    sys.exit(main())
