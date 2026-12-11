#!/usr/bin/env python3
"""Build PDF string topology from calibrated quadrilaterals, cables and outlined labels."""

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
from shapely.geometry import LineString, Polygon, box
from shapely.strtree import STRtree

from compile_topology import compile_file, topology_output_paths, write_json
from extract_pdf_linework import ENCODINGS, extract, triangle_chains, triangle_width_bands
from inspect_source import pdf_page, source_info
from drawing_regions import ordered_box, pdf_regions, validate_regions
from linework_chains import interior_passages
from pdf_access_tables import attach_pdf_access, parse_access_page, pdf_access_specs
from pdf_glyph_runs import (fragmented_runs, glyph_runs, glyph_text, outlined_text_runs, record_fragments, record_glyph,
                            record_stroked_glyph, stroked_glyph_runs, write_atlas)
from pdf_raster_outlines import raster_outline_paths
from pdf_raster_wiring import prepare_raster_wiring
from pdf_split_shapes import rectangle_outlines
from pdf_text_outlines import text_outline_paths


OUTLINE_CROPS = {"outline_bounds_pt": "text_outline_paths", "raster_outline_bounds_pt": "raster_outline_paths"}


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def _pair(value, where):
    if not (isinstance(value, list) and len(value) == 2 and all(_number(item) for item in value)):
        raise ValueError(f"{where} must be a pair of finite numbers")
    return value


def _color(value, where):
    if not (isinstance(value, list) and len(value) == 3 and all(_number(item) for item in value)
            and all(0 <= item <= 1 for item in value)):
        raise ValueError(f"{where} must be an RGB triple in [0, 1]")
    return value


def _positive(value, where):
    if not _number(value) or value <= 0:
        raise ValueError(f"{where} must be a positive number")
    return value


def validate_raster_wiring(region, where):
    raster = region["raster_wiring"]
    name = f"{where}.raster_wiring"
    if not isinstance(raster, dict):
        raise ValueError(f"{name} must be an object")
    if "module" in region or "cable" in region:
        raise ValueError(f"{where} must choose raster_wiring or vector module and cable parameters")
    for key in ("component_bounds_pt", "port_bounds_pt"):
        bounds = raster.get(key)
        if not ordered_box(bounds) or not box(*region["bounds_pt"]).covers(box(*bounds)):
            raise ValueError(f"{name}.{key} must be an ordered box inside the extraction region")
    if raster["component_bounds_pt"][2] >= raster["port_bounds_pt"][0]:
        raise ValueError(f"{name} needs the component area to the left of the port bracket area")
    sizes = raster.get("component_size_pt")
    if not isinstance(sizes, list) or len(sizes) != 2:
        raise ValueError(f"{name}.component_size_pt needs two [min, max] size bands")
    for size in sizes:
        low, high = _pair(size, f"{name}.component_size_pt")
        if not 0 < low <= high:
            raise ValueError(f"{name}.component_size_pt needs 0 < min <= max")
    left, right = _pair(raster.get("port_text_offsets_pt"), f"{name}.port_text_offsets_pt")
    if not 0 < left < right:
        raise ValueError(f"{name}.port_text_offsets_pt needs 0 < left < right")
    for key in ("port_min_height_pt", "port_arm_min_pt", "row_tolerance_pt", "trace_deviation_pt"):
        _positive(raster.get(key), f"{name}.{key}")
    for key in ("max_gap_pt", "port_max_gap_pt"):
        if not _number(raster.get(key)) or raster[key] < 0:
            raise ValueError(f"{name}.{key} must be nonnegative")
    for key in ("ink_threshold", "port_ink_threshold"):
        if type(raster.get(key)) is not int or not 0 < raster[key] <= 255:
            raise ValueError(f"{name}.{key} must be an integer in [1, 255]")


def validate_calibration(config):
    if not isinstance(config, dict):
        raise ValueError("calibration must be an object")
    distance = config.get("glyph_distance")
    if "glyph_distance" in config and (not _number(distance) or not 0 <= distance < 1):
        raise ValueError("calibration.glyph_distance must be a number in [0, 1)")
    regions = config.get("regions")
    if not isinstance(regions, list) or not regions:
        raise ValueError("calibration.regions must be a non-empty array")
    for index, region in enumerate(regions, 1):
        where = f"calibration.regions[{index}]"
        if not isinstance(region, dict):
            raise ValueError(f"{where} must be an object")
        if type(region.get("page")) is not int or region["page"] < 1:
            raise ValueError(f"{where}.page must be an integer >= 1")
        if not ordered_box(region.get("bounds_pt")):
            raise ValueError(f"{where}.bounds_pt needs ordered finite limits")
        if "raster_wiring" in region:
            validate_raster_wiring(region, where)
        else:
            module = region.get("module")
            if not isinstance(module, dict):
                raise ValueError(f"{where}.module must be an object")
            style = module.get("style")
            if style not in (None, "segmented_rectangles"):
                raise ValueError(f"{where}.module.style must be omitted for closed outlines "
                                 "or set to segmented_rectangles for split outlines")
            if style is None or module.keys() & {"stroke", "strokes"}:
                strokes = module.get("strokes") or ([module.get("stroke")] if module.get("stroke") is not None else [])
                if not strokes or not all(isinstance(stroke, list) and len(stroke) == 3
                                          and all(_number(channel) for channel in stroke) for stroke in strokes):
                    raise ValueError(f"{where}.module needs stroke or strokes")
            if style == "segmented_rectangles":
                bands = module.get("size_bands_pt")
                if not (isinstance(bands, list) and len(bands) == 2 and all(_pair(band, where) for band in bands)):
                    raise ValueError(f"{where}.module.size_bands_pt needs two [min, max] bands")
            else:
                _pair(module.get("size_pt"), f"{where}.module.size_pt")
                tolerance = module.get("size_tolerance_pt")
                if not _number(tolerance) or tolerance < 0:
                    raise ValueError(f"{where}.module.size_tolerance_pt must be nonnegative")
            if "expected_count" in module and (type(module["expected_count"]) is not int or module["expected_count"] < 1):
                raise ValueError(f"{where}.module.expected_count must be a positive integer")
            for key in ("member_inset_pt", "member_min_intersection_pt", "member_max_center_offset_pt"):
                if key in module and not _number(module[key]):
                    raise ValueError(f"{where}.module.{key} must be a finite number")
            excluded = module.get("exclude_outlines", [])
            if not isinstance(excluded, list) or any(
                not isinstance(item, dict) or not isinstance(item.get("seqnos"), list) or not item["seqnos"]
                or any(type(seq) is not int or seq < 0 for seq in item["seqnos"])
                or not isinstance(item.get("reason"), str) or not item["reason"].strip()
                for item in excluded
            ):
                raise ValueError(f"{where}.module.exclude_outlines needs source seqnos and a reason for each outline")
            cable = region.get("cable")
            if not isinstance(cable, dict):
                raise ValueError(f"{where}.cable must be an object")
            if cable.get("encoding") not in ENCODINGS:
                raise ValueError(f"{where}.cable.encoding is unsupported")
            paint = "stroke" if cable["encoding"] == "stroked-polylines" else "fill"
            colors = cable.get(paint)
            if not isinstance(colors, list) or not colors:
                raise ValueError(f"{where}.cable.{paint} must be a non-empty array")
            for color_index, color in enumerate(colors, 1):
                _color(color, f"{where}.cable.{paint}[{color_index}]")
            low, high = _pair(cable.get("width_range"), f"{where}.cable.width_range")
            if not (0 <= low <= high and high > 0):
                raise ValueError(f"{where}.cable.width_range needs 0 <= min <= max and max > 0")
            _positive(cable.get("min_span"), f"{where}.cable.min_span")
            _positive(cable.get("join_tolerance"), f"{where}.cable.join_tolerance")
            if "ribbon_join_tolerance" in cable:
                if cable["encoding"] != "filled-stroked-ribbons":
                    raise ValueError(f"{where}.cable.ribbon_join_tolerance requires filled-stroked-ribbons")
                _positive(cable["ribbon_join_tolerance"], f"{where}.cable.ribbon_join_tolerance")
        label = region.get("label")
        if not isinstance(label, dict):
            raise ValueError(f"{where}.label must be an object")
        style = label.get("style")
        if "raster_wiring" in region and (style != "outlined_text" or "raster_outline_bounds_pt" not in label):
            raise ValueError(f"{where}.raster_wiring needs an outlined_text label with raster_outline_bounds_pt")
        if style not in (None, "fragmented_three_dashes", "native_text", "outlined_text", "stroked_glyphs"):
            raise ValueError(f"{where}.label.style is unsupported")
        if style in ("native_text", "outlined_text") and not isinstance(label.get("id_pattern"), str):
            raise ValueError(f"{where}.label.id_pattern must be a string for {style}")
        if style != "native_text" and "glyph_distance" not in config:
            raise ValueError("calibration.glyph_distance is required for outline labels")
        crop_keys = OUTLINE_CROPS.keys() & label.keys()
        if len(crop_keys) > 1:
            raise ValueError(f"{where}.label must choose one outline crop source")
        for key in crop_keys:
            if style != "outlined_text" or not ordered_box(label[key]):
                raise ValueError(f"{where}.label.{key} needs outlined_text and an ordered box")
            if not box(*region["bounds_pt"]).covers(box(*label[key])):
                raise ValueError(f"{where}.label.{key} must lie inside the extraction region")
        if style == "outlined_text":
            low, high = _pair(label.get("glyph_height_pt"), f"{where}.label.glyph_height_pt")
            if not 0 < low <= high:
                raise ValueError(f"{where}.label.glyph_height_pt needs 0 < min <= max")
            _positive(label.get("character_gap_pt"), f"{where}.label.character_gap_pt")
        elif style != "native_text":
            prefix = label.get("prefix_glyphs", 3)
            if style == "stroked_glyphs" and isinstance(prefix, list):
                low, high = _pair(prefix, f"{where}.label.prefix_glyphs")
                if not (type(low) is int and type(high) is int and 1 <= low <= high):
                    raise ValueError(f"{where}.label.prefix_glyphs range needs positive integers")
            elif type(prefix) is not int or prefix < 1:
                raise ValueError(f"{where}.label.prefix_glyphs must be a positive integer")
            serial_low, serial_high = _pair(label.get("serial_glyphs", [1, 2]), f"{where}.label.serial_glyphs")
            if not (type(serial_low) is int and type(serial_high) is int and 1 <= serial_low <= serial_high):
                raise ValueError(f"{where}.label.serial_glyphs needs positive integers")
            _pair(label.get("dash_width_pt"), f"{where}.label.dash_width_pt")
            _positive(label.get("dash_max_height_pt"), f"{where}.label.dash_max_height_pt")
            if style == "fragmented_three_dashes":
                _positive(label.get("glyph_height_pt"), f"{where}.label.glyph_height_pt")
                _positive(label.get("pitch_pt"), f"{where}.label.pitch_pt")
            else:
                _pair(label.get("glyph_height_pt"), f"{where}.label.glyph_height_pt")
        if style == "stroked_glyphs":
            colors = label.get("strokes")
            if not isinstance(colors, list) or not colors:
                raise ValueError(f"{where}.label.strokes must be a non-empty array")
            for color_index, color in enumerate(colors, 1):
                _color(color, f"{where}.label.strokes[{color_index}]")
            a, b = _pair(label.get("stroke_width_range"), f"{where}.label.stroke_width_range")
            if not 0 <= a <= b or b <= 0:
                raise ValueError(f"{where}.label.stroke_width_range needs 0 <= min <= max and max > 0")
            for key in ("character_gap_pt", "fragment_gap_pt", "overprint_tolerance_pt"):
                if key in label:
                    _positive(label[key], f"{where}.label.{key}")
        match_keys = ("match_distance_pt", "match_margin_pt")
        if style != "native_text":
            match_keys = ("baseline_tolerance_pt", *match_keys)
        if style not in ("native_text", "outlined_text"):
            match_keys = ("reach_pt", *match_keys)
        for key in match_keys:
            if not _number(label.get(key)) or label[key] < 0:
                raise ValueError(f"{where}.label.{key} must be a nonnegative number")
        if "suffix_glyphs" in label and (type(label["suffix_glyphs"]) is not int or label["suffix_glyphs"] < 0):
            raise ValueError(f"{where}.label.suffix_glyphs must be a nonnegative integer")
        if "fills" in label:
            if not isinstance(label["fills"], list) or not label["fills"]:
                raise ValueError(f"{where}.label.fills must be a non-empty array")
            for fill_index, fill in enumerate(label["fills"], 1):
                _color(fill, f"{where}.label.fills[{fill_index}]")
        if label.get("id_pattern") is not None:
            if not isinstance(label["id_pattern"], str):
                raise ValueError(f"{where}.label.id_pattern must be a string")
            try:
                pattern = re.compile(label["id_pattern"])
            except re.error as exc:
                raise ValueError(f"{where}.label.id_pattern is invalid: {exc}") from exc
            if not pattern.groups:
                raise ValueError(f"{where}.label.id_pattern must capture the string ID")
    validate_access_calibration(config)


def validate_access_calibration(config):
    for index, table in enumerate(pdf_access_specs(config), 1):
        spot = f"calibration.access_tables[{index}]"
        if not isinstance(table, dict):
            raise ValueError(f"{spot} must be an object")
        if type(table.get("page")) is not int or table["page"] < 1:
            raise ValueError(f"{spot}.page must be an integer >= 1")
        _pair(table.get("data_x_bounds_pt"), f"{spot}.data_x_bounds_pt")
        _positive(table.get("row_tolerance_pt"), f"{spot}.row_tolerance_pt")
        _positive(table.get("column_tolerance_pt"), f"{spot}.column_tolerance_pt")
        if not isinstance(table.get("inverter_id_pattern"), str):
            raise ValueError(f"{spot}.inverter_id_pattern must be a string")
        if "title" in table and not isinstance(table["title"], str):
            raise ValueError(f"{spot}.title must be a string")
        if "divider_fill" in table:
            _color(table["divider_fill"], f"{spot}.divider_fill")
        if "divider_max_width_pt" in table:
            _positive(table["divider_max_width_pt"], f"{spot}.divider_max_width_pt")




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
    outlines = {}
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
        counts = Counter()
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
    used = set()
    labels = []

    def add(text, tokens, bbox):
        parsed = pattern.fullmatch(text)
        if parsed is None or not parsed[1] or not bounds.covers(box(*bbox).centroid):
            return False
        named = parsed.groupdict()
        count = named.get("count")
        if "count" not in named and pattern.groups >= 2 and pattern.groupindex.get("group") != 2:
            count = parsed[2]
        labels.append({
            "label_text": " ".join(tokens), "native": True, "parsed_id": parsed[1],
            "plan_count": int(count) if count is not None else None,
            "group_id": named.get("group") or group_id,
            "source_ref": {**source_ref, "bbox": list(bbox)},
        })
        return True

    for i, word in enumerate(words):
        text = word["text"].strip()
        if add(text, [text], word["bbox_pt"]):
            used.add(i)
    for i, (first, second) in enumerate(pairwise(words)):
        if i in used or i + 1 in used or first["line"] != second["line"]:
            continue
        tokens = [word["text"].strip() for word in (first, second)]
        a, b = first["bbox_pt"], second["bbox_pt"]
        bbox = [min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])]
        if add("".join(tokens), tokens, bbox):
            used.update((i, i + 1))
    return labels


def region_labels(page, region, bounds, atlas=None, glyph_tolerance=None):
    config = region["label"]
    style = config.get("style")
    source_ref = {"page": page["page"], "region_id": region["region_id"], "coordinate_frame": "pdf_display_pt"}
    if style == "native_text":
        return native_labels(page["words"], config, config.get("group_id") or region.get("group_id"),
                             box(*bounds), source_ref)

    paths = page["paths"]
    label_fills = config.get("fills")
    fills = ({tuple(fill) for fill in label_fills} if label_fills
             else {tuple(color) for color in region.get("cable", {}).get("fill", [])} | {(0, 0, 0)})
    outline_crop = next((key for key in OUTLINE_CROPS if key in config), None)
    if style == "fragmented_three_dashes":
        scans, record = fragmented_runs(paths, config, bounds, fills), record_fragments
    elif style == "stroked_glyphs":
        scans, record = stroked_glyph_runs(paths, config, bounds), record_stroked_glyph
    elif style == "outlined_text":
        if outline_crop:
            paths, bounds = page[OUTLINE_CROPS[outline_crop]], config[outline_crop]
        if outline_crop == "raster_outline_bounds_pt":
            fills = {(0, 0, 0)}
        scans = (([[path] for path in run], None) for run in outlined_text_runs(paths, config, bounds, fills))
        record = lambda slot, number, atlas, tolerance: record_glyph(slot[0], number, atlas, tolerance,
                                                                    allow_curves=True)
    else:
        prefix = config.get("prefix_glyphs", 3)
        scans = (([[path] for path in run], run[prefix]["seqno"]) for run in glyph_runs(paths, config, bounds, fills))
        record = lambda slot, number, atlas, tolerance: record_glyph(slot[0], number, atlas, tolerance)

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

    found = module_outlines(page["paths"], module, bounds)
    excluded = {tuple(sorted(item["seqnos"])) for item in module.get("exclude_outlines", [])}
    if excluded:
        source_keys = Counter(tuple(sorted(seqs)) for _, seqs, _ in found)
        if any(source_keys[key] != 1 for key in excluded):
            raise ValueError(f"{region_id}: each exclude_outlines entry must match one detected outline")
    outlines, modules = [], []
    for i, (corners, seqs, bbox) in enumerate(found, 1):
        if excluded and tuple(sorted(seqs)) in excluded:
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
    for issue in axes["unresolved"]:
        issues.append({"description": f"Page {number} cable axis requires review.", "source_ref": issue})
    if not axes["candidates"]:
        issues.append({"description": f"Page {number} has no cable candidates in the calibrated crop.",
                       "source_ref": {"page": number}})
    inset = module.get("member_inset_pt", small * 0.04)
    min_overlap = module.get("member_min_intersection_pt", small * 0.18)
    max_offset = module.get("member_max_center_offset_pt", float("inf"))
    interiors = [outline.buffer(-inset) if inset else outline for outline in outlines]
    index = STRtree(interiors)
    def crossings(line):
        for i in index.query(line, predicate="intersects"):
            crossing = line.intersection(interiors[i])
            center = outlines[i].centroid
            if crossing.length > min_overlap and line.distance(center) <= max_offset:
                yield int(i), crossing, center

    routes = []
    for candidate in axes["candidates"]:
        line = LineString(candidate["points_pt"])
        hits, ambiguous_crossings = [], []
        for i, crossing, center in crossings(line):
            ranked = interior_passages(line, crossing, center)
            hits.append((ranked[0][1], i))
            if len(ranked) > 1 and math.isclose(ranked[0][0], ranked[1][0], abs_tol=.001):
                ambiguous_crossings.append({"module_id": modules[i]["module_id"],
                                            "passages": [{"center_offset_pt": distance, "stations_pt": [start, end]}
                                                         for distance, start, end in ranked]})
        hits.sort()
        ref = {"page": number, "region_id": region_id,
               "seqnos": candidate["seqnos"], "coordinate_frame": "pdf_display_pt"}
        if "path_items" in candidate:
            ref["path_items"] = candidate["path_items"]
        if not hits:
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

    width_trials = []
    owners = Counter(mid for route in routes for mid in route["ordered_module_ids"])
    shared = sum(count > 1 for count in owners.values())
    missing = len(modules) - len(owners)
    if cable["encoding"] == "filled-triangles" and modules and (shared or not routes):
        strips, bands = triangle_width_bands(page, bounds, cable)
        for band in bands:
            claims = Counter()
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
    label_style = region["label"].get("style")
    if not labels and (modules or routes or OUTLINE_CROPS.keys() & region["label"].keys()):
        detail = {"native_text": "native text labels",
                  "outlined_text": "outlined label runs; check fills, glyph_height_pt, character_gap_pt and baseline_tolerance_pt"
                  }.get(label_style, "label glyph runs; check label colors, prefix_glyphs and glyph_height_pt")
        issues.append({"description": f"Page {number} has no {detail} in the calibrated crop.",
                       "source_ref": {"page": number, "region_id": region_id, "bounds_pt": bounds}})

    return {
        "page": number, "region_id": region_id, "roof": region.get("roof"), "bounds_pt": bounds,
        "unrotated_to_display": page["unrotated_to_display"],
        "offset_x_pt": x_offset, "page_height_pt": height, "calibration": region,
        "source_module_count": expected, "modules": modules, "routes": routes, "labels": labels,
        "crosshatched_component_candidates": crosshatched_outlines(page["paths"], modules, outlines, small),
        "boundary_label_candidates": boundary_label_candidates(page, region, labels),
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
    if tables_only:
        validate_access_calibration(config)
    else:
        validate_calibration(config)
    tables = []
    with ExitStack() as stack:
        documents = {}
        for table in pdf_access_specs(config):
            table_path = Path(table.get("source", source_path)).resolve()
            if table_path not in documents:
                documents[table_path] = (stack.enter_context(pymupdf.open(table_path)), source_info(table_path))
            table_doc, table_source = documents[table_path]
            if table.get("source_sha256", table_source["sha256"]) != table_source["sha256"]:
                raise ValueError(f"Access-table PDF changed: {table_path}")
            number = table["page"]
            if not 1 <= number <= len(table_doc):
                raise ValueError(f"Access-table page must be in 1..{len(table_doc)}: {number}")
            tables.append(parse_access_page(pdf_page(table_doc[number - 1], detailed=True),
                                            table["data_x_bounds_pt"], table["row_tolerance_pt"],
                                            table["column_tolerance_pt"], table["inverter_id_pattern"],
                                            table.get("title", "逆变器接入表格"), table_source,
                                            table.get("divider_fill"),
                                            table.get("divider_max_width_pt", 1.0)))
    return tables


def prepare(source_path, config, output, *, quiet=False):
    source = source_info(source_path)
    atlas, regions = [], []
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
                page = pdf_page(document[number - 1], detailed=True)
                if number in outline_crops:
                    page["text_outline_paths"] = text_outline_paths(document[number - 1], outline_crops[number])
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
                                                     config["glyph_distance"]))
            else:
                regions.append(prepare_region(page, source, region, page_offset, atlas, config.get("glyph_distance"),
                                              duplicates[number] > 1))
    tables = read_access_tables(source_path, config)
    try:
        output.mkdir(parents=True)
    except FileExistsError as exc:
        raise ValueError("--out-dir must be a new directory") from exc
    sheets = write_atlas(atlas, output / "glyph-atlas.png")
    write_json(output / "prepared.json", {"source": source, "regions": regions, "access_table": tables,
        "glyph_review_sheets": sheets, "glyphs": [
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
    pattern = label_config.get("id_pattern")
    if pattern is None:
        patterns = {"fragmented_three_dashes": r"([A-Za-z0-9]{2}[0-9]{2}-[0-9]{2})-(?:MTTP|MPPT)([0-9])-(\d{2})",
                    "stroked_glyphs": r"([A-Za-z0-9][A-Za-z0-9#_]*(?:\([0-9]+\))?-[0-9]+)(?:\(([0-9]+)(?:[^\W\d_]+)?\))?"}
        pattern = patterns.get(label_config.get("style"), r"([A-Za-z0-9]+-[0-9]+)(?:\(([0-9]+)\))?")
    pattern = re.compile(pattern)
    for label in region["labels"]:
        ref = label["source_ref"]
        token = label.get("label_text") or glyph_text(label["glyphs"], glyph_map)
        label = {**label, "label_text": token}
        point = box(*ref["bbox"]).centroid
        rank = sorted((lines[i].distance(point), int(i))
                      for i in index.query(point, predicate="dwithin", distance=reach + margin))
        close = [(d, i) for d, i in rank if d == rank[0][0] or d - rank[0][0] < margin]
        fits = len(close) == 1 and close[0][0] <= reach
        parsed = None if label.get("native") else pattern.fullmatch(token)
        label_id = label.get("parsed_id") if label.get("native") else parsed[1] if parsed else None
        label["parsed_id"] = label_id
        if parsed and label_config.get("style") == "fragmented_three_dashes" and len(parsed.groups()) >= 3:
            label.update(plan_mppt=f"MPPT{parsed[2]}", plan_count=int(parsed[3]))
        elif parsed and len(parsed.groups()) >= 2 and parsed[2] is not None:
            label["plan_count"] = int(parsed[2])
        if not label_id or not fits:
            tied = [(d, i) for d, i in close if d <= reach]
            observed = [routes[i].get("ordered_module_ids", []) for _, i in tied]
            count = label.get("plan_count")
            issue = {"description": f"Page {region['page']} label or cable match requires review.",
                     "reason": "pdf_label_route_match", "label_text": token, "source_ref": ref,
                     "candidate_paths": [{"distance_pt": d, "member_count": len(routes[i].get("ordered_module_ids", [])),
                                          **routes[i]["source_ref"]} for d, i in (tied or rank[:2])]}
            if (label_id and count is not None and len(tied) > 1 and all(observed)
                    and not any(routes[i].get("ambiguous_crossings") for _, i in tied)
                    and len({mid for ids in observed for mid in ids}) == sum(map(len, observed))):
                matches = [i for (_, i), ids in zip(tied, observed) if len(ids) == count]
                if len(matches) == 1:
                    label["match_evidence"] = {"method": "unique_nearby_declared_count",
                                               "declared_count": count, "candidates": issue["candidate_paths"]}
                    pending[matches[0]].append((label, issue))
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


def build_manifest(prepared, glyph_map):
    issues, linked, modules, source_regions = [], [], [], []
    labels, routes = [], []
    ownership = Counter(mid for region in prepared["regions"] for route in region["routes"]
                        for mid in route["ordered_module_ids"])
    geometry_verified = True
    for region in prepared["regions"]:
        issues.extend(region["unresolved"])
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
        if "raster_wiring" in region:
            geometry_verified = False
            add_raster_manifest_rows(region, glyph_map, labels, routes, issues)
            continue
        matched = associate_labels(region, glyph_map, issues)
        for i, route in enumerate(region["routes"]):
            if any(ownership[mid] > 1 for mid in route["ordered_module_ids"]):
                issues.append({"description": "Multiple PDF cable axes claim at least one component.",
                               "source_ref": route["source_ref"], "candidate_paths": [route]})
                continue
            chosen = matched.get(i, [])
            label = chosen[0] if len(chosen) == 1 else None
            if label is None:
                issues.append({"description": "A PDF cable has no uniquely matched string label.",
                               "source_ref": route["source_ref"], "candidate_labels": chosen})
            linked.append((route, label))

    names = Counter(label["parsed_id"] for _, label in linked if label is not None)
    nearby_groups = defaultdict(set)
    for route, label in linked:
        if label is not None and names[label["parsed_id"]] == 1:
            nearby_groups[route["source_ref"]["page"], tuple(route["source_color"])].add(
                label["parsed_id"].split("-")[0])

    def color_corroborates(route, group):
        return nearby_groups[route["source_ref"]["page"], tuple(route["source_color"])] == {group}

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
            group = reading.get("group_id") or sid.split("-")[0]
            if names[sid] > 1:
                location = reading["dash_seqno"] if "dash_seqno" in reading else wire
                sid = f"{sid}@P{page}-{location}"
                if not reading.get("group_id") and not color_corroborates(path, group):
                    group = None
                issues.append({"description": f"String label {raw} repeats on separate cable paths.",
                               "string_id": sid, "label_text": raw, "source_ref": ref,
                               "candidate_group_ids": sorted(nearby_groups[page, tuple(path["source_color"])])})
        if "seqnos" in ref:
            evidence = f"PDF page {page}, drawing sequences {ref['seqnos']}."
        else:
            evidence = f"PDF page {page}, label bbox {ref.get('bbox')}."
        label = {"string_id": sid, "group_id": group, "expected_count": None, "source_ref": ref,
                 "evidence": evidence}
        if raw is not None:
            label["label_text"] = raw
        if reading is not None and ("plan_count" in reading or "plan_mppt" in reading):
            claimed = reading.get("plan_count")
            if claimed is not None:
                traced = len(path["ordered_module_ids"])
                label["count_claims"] = [{"count": claimed, "label_text": raw, "source_ref": ref}]
                if traced == claimed:
                    label["expected_count"] = claimed
                else:
                    issues.append({"description": "PDF plan count differs from the traced component count.",
                                   "string_id": sid, "declared_count": claimed, "traced_count": traced,
                                   "source_ref": ref, "route_source_ref": path["source_ref"]})
            if reading.get("plan_mppt"):
                label["electrical_assignment"] = {
                    "status": "confirmed", "mppt": reading["plan_mppt"], "terminal": None,
                    "claims": [{"mppt": reading["plan_mppt"], "label_text": raw, "source_ref": ref}],
                }
        labels.append(label)
        if ambiguous := path.get("ambiguous_crossings"):
            issues.append({"description": "PDF route has multiple equally close interior crossings of a component.",
                           "string_id": sid, "source_ref": path["source_ref"], "candidate_crossings": ambiguous})
            routes.append({"string_id": sid, "status": "membership_only", "member_ids": path["ordered_module_ids"],
                           "trace_evidence": [f"PDF page {page}, cable sequences {seqnos} and interior crossings."],
                           **{key: value for key, value in path.items()
                              if key not in ("ordered_module_ids", "ambiguous_crossings")}})
        else:
            match = reading.get("match_evidence") if reading is not None else None
            evidence = [f"PDF page {page}, cable sequences {seqnos} and ordered interior crossings."]
            if match:
                evidence.append("One nearby cable matched the printed string count among disjoint candidate paths.")
                label["match_evidence"] = match
            routes.append({"string_id": sid, "status": "inferred" if match else "traced", "direction_basis": "canonical",
                           "trace_evidence": evidence, **path})

    identity = prepared["source"]
    source = {
        "name": Path(identity["file"]).name, **identity, "coordinate_frame": "drawing_xy", "units": "PDF display pt",
        "regions": source_regions, "geometry_completeness": "complete" if geometry_verified else "partial",
        "geometry_evidence": "Calibrated closed component outlines counted by source page.",
        "label_completeness": "partial" if issues else "complete",
        "label_evidence": "Outlined label glyphs and nearest distinct source cable on each page.",
    }
    manifest = {"schema_version": "1.0", "source": source, "inventory": {"type": "explicit", "modules": modules},
                "labels": labels, "routes": routes, "unresolved": issues}
    if access := prepared.get("access_table"):
        attach_pdf_access(manifest, access)
    return manifest


def glyph_map_issues(prepared, glyph_map):
    if not isinstance(glyph_map, dict):
        return ["Glyph map must be an object"]
    issues = []
    ids = {g["id"] for g in prepared["glyphs"]}
    if stale := sorted(glyph_map.keys() - ids):
        issues.append(f"Glyph map IDs absent from the current atlas: {', '.join(stale)}. "
                      "Review the current glyph-atlas.png before applying a mapping.")
    if invalid := [key for key, value in glyph_map.items()
                   if not isinstance(value, str) or len(value) != 1 or not value.isprintable()
                   or value.isspace() or value == "?"]:
        issues.append("Assign a single visible character other than '?' to each atlas ID: " + ", ".join(invalid))
    return issues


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
            validate_calibration(config)
            validate_regions(pdf_regions(config), lambda region: region["page"], "bounds_pt")
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from None
    else:
        try:
            prepared = json.loads(args.prepared.read_text(encoding="utf-8"))
            glyph_map = json.loads(args.glyph_map.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(str(exc)) from None
        if not isinstance(prepared, dict) or not isinstance(prepared.get("glyphs"), list):
            raise SystemExit("Prepared data must contain a glyphs array")
        if issues := glyph_map_issues(prepared, glyph_map):
            raise SystemExit("\n".join(issues))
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
    path = args.out_dir / "extraction_manifest.json"
    write_json(path, manifest)
    return compile_file(path, topology_output_paths(args.out_dir))


def main():
    return run(parser_for().parse_args())


if __name__ == "__main__":
    sys.exit(main())
