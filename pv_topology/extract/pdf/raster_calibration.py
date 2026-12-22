"""Measure a single bank of horizontal string rows from the original scan."""
from typing import Any

from collections import Counter, defaultdict
from itertools import pairwise
import re
from statistics import median

import cv2
import numpy as np
import pymupdf

from pv_topology.extract.glyph.recognition import read_scan_char
from pv_topology.extract.glyph.runs import glyph_text, outlined_text_runs, record_glyph
from pv_topology.extract.semantics import is_string_label
from .raster_outlines import raster_outline_paths
from .raster_wiring import SCALE, ScanCrop, bracket_boxes, component_contours, port_glyphs, trace_row


def _banks(mask, scale):
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    contours, hierarchy = cv2.findContours(closed, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return
    by_size = defaultdict(list)
    for contour, relation in zip(contours, hierarchy[0], strict=True):
        if relation[3] < 0:
            continue
        x, y, w, h = cv2.boundingRect(contour)
        if min(w, h) < 3 * scale or max(w, h) > 6 * min(w, h) or cv2.contourArea(contour) < .7 * w * h:
            continue
        by_size[w, h].append((x, y, x + w, y + h))
    sizes = Counter({key: len(group) for key, group in by_size.items()})
    for (width, height), _ in sizes.most_common():
        if (width, height) not in by_size:
            continue
        similar = [key for key in by_size if abs(key[0] - width) <= max(1, .1 * width)
                   and abs(key[1] - height) <= max(1, .1 * height)]
        boxes = [b for key in similar for b in by_size.pop(key)]
        rows: list[Any] = []
        for bounds in sorted(boxes, key=lambda b: b[1]):
            if not rows or bounds[1] - rows[-1][0][1] > height / 3:
                rows.append([])
            rows[-1].append(bounds)
        rows = [sorted(row) for row in rows if len(row) >= 2]
        if len(rows) < 2 or any(a[2] >= b[0] for row in rows for a, b in pairwise(row)):
            continue
        if max(r[0][0] for r in rows) - min(r[0][0] for r in rows) > width:
            continue
        yield rows


def measure_raster_wiring(page, bounds, semantics=None):
    """Locate one bank with unique readable IDs, bracket labels and independently traceable rows."""
    rect = pymupdf.Rect(bounds)
    scale = min(SCALE, 4096 / max(rect.width, rect.height))
    preview = ScanCrop(page, bounds, scale)
    threshold, mask = cv2.threshold(preview.gray, 0, 1, cv2.THRESH_BINARY_INV | cv2.THRESH_OTSU)
    paper = int(cv2.calcHist([preview.gray], [0], None, [256], [0, 256]).argmax())
    # Locate the repeated symbols with dark ink. Include faint scan edges only inside the measured bank.
    ink_level = int(threshold + .85 * max(0, paper - threshold)) + 1
    candidate = None
    for rows in _banks(mask, scale):
        options = _measure_bank(page, rows, rect, preview, ink_level, int(threshold) + 1, semantics)
        if options:
            if candidate:
                return
            candidate = options
    return candidate


def _measure_bank(page, rows, rect, preview, ink_level, threshold, semantics):
    boxes = [preview.display_box(b) for row in rows for b in row]
    width = median(b[2] - b[0] for b in boxes)
    height = median(b[3] - b[1] for b in boxes)
    left, top, right, bottom = [op(b[i] for b in boxes) for i, op in enumerate((min, min, max, max))]
    margin = min(width, height) / 3
    if left - rect.x0 < height or rect.x1 - right < height:
        return

    def crop(a, b, c, d):
        return list(pymupdf.Rect(a, b, c, d) & rect)

    labels = crop(left - 6 * height, top - height, left - margin / 2, bottom + height)
    options = {
        "label": {"style": "outlined_text", "id_pattern": r"([A-Z]+[0-9]+)",
                  "raster_outline_bounds_pt": labels, "glyph_height_pt": [.3 * height, 2 * height],
                  "baseline_tolerance_pt": .3 * height, "character_gap_pt": .4 * height,
                  "match_distance_pt": 3 * height},
        "raster_wiring": {
            "component_bounds_pt": crop(left - margin, top - margin, right + margin, bottom + margin),
            "component_size_pt": [[.72 * side, 1.2 * side] for side in (width, height)],
            "ink_threshold": ink_level, "port_ink_threshold": threshold,
            "port_bounds_pt": crop(right + margin, top - 6 * height, rect.x1, bottom + 6 * height),
            "port_arm_min_pt": .4 * height, "port_min_height_pt": height, "port_max_gap_pt": .2 * height,
            "port_text_offsets_pt": [.3 * height, 8 * height],
            "row_tolerance_pt": .45 * height, "trace_deviation_pt": .25 * height, "max_gap_pt": .2 * height,
        },
    }
    config = options["raster_wiring"]
    paths = raster_outline_paths(page, labels)
    runs = list(outlined_text_runs(paths, options["label"], labels, {(0, 0, 0)}))
    if len(runs) != len(rows):
        return
    atlas: list[Any] = []
    label_ids = [[record_glyph(p, page.number + 1, atlas, .1) for p in run] for run in runs]
    glyphs = {item["id"]: read_scan_char(item["bits"]) for item in atlas}
    numbers = {glyph_text(ids, glyphs) for ids in label_ids}
    if len(numbers) != len(runs) or not all(
            is_string_label(n, semantics) and re.fullmatch(options["label"]["id_pattern"], n) for n in numbers):
        return
    area = pymupdf.Rect(labels) | pymupdf.Rect(config["port_bounds_pt"])
    scan = preview if preview.scale == SCALE else ScanCrop(page, area)
    ink = scan.gray < config["ink_threshold"]
    modules = [box for box, _ in component_contours(scan, ink, config)]
    if len(modules) < len(boxes):
        return
    label_boxes = [[op(p["bbox_pt"][i] for p in run) for i, op in enumerate((min, min, max, max))]
                   for run in runs]
    centers = [(a + b) / 2 for _, a, _, b in map(scan.pixel_box, label_boxes)]
    columns: list[Any] = []
    for bracket in sorted(bracket_boxes(scan, ink, config)):
        if not columns or bracket[0] - columns[-1][0][0] > margin * SCALE:
            columns.append([])
        columns[-1].append(bracket)
    matches = [col for col in columns if len(col) <= len(rows)
               and all(sum(a < y < b for _, a, b in col) == 1 for y in centers)
               and all(any(a < y < b for y in centers) for _, a, b in col)]
    if len(matches) != 1:
        return
    column, = matches
    x0, x1 = (scan.display_box([item[0]])[0] for item in (column[0], column[-1]))
    _, y0, _, y1 = config["port_bounds_pt"]
    config["port_bounds_pt"] = crop(x0 - margin, y0, x1 + margin, y1)
    brackets = bracket_boxes(scan, ink, config)
    if sorted(brackets) != column:
        return
    ports = port_glyphs(page, scan, brackets, dict(options, bounds_pt=list(rect)), atlas, .1)
    if any(len(port["readings"]) != 1 for port in ports):
        return
    glyphs = {item["id"]: read_scan_char(item["bits"]) for item in atlas}
    names = {glyph_text(p["readings"][0]["glyphs"], glyphs) for p in ports}
    if len(names) != len(ports) or not all(re.fullmatch(r"MPPT[0-9]+", name) for name in names):
        return
    claimed: Any = Counter()
    traced = 0
    for bounds in label_boxes:
        row = trace_row(scan, ink, {"source_ref": {"bbox": bounds}}, modules, brackets, options)
        if row["status"] == "ambiguous" or not row.get("spans") or len(row["module_indices"]) < 2:
            return
        traced += row["status"] == "traced"
        claimed.update(row["module_indices"])
    if claimed != Counter(range(len(modules))) or traced * 2 <= len(rows):
        return
    options["raster_evidence"] = {"rows": len(rows), "traced": traced, "visible_symbols": len(modules),
                                  "brackets": len(brackets)}
    return options
