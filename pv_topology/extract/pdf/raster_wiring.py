"""Extract visible symbols and trace horizontal scan rows into right-hand MPPT brackets."""
from typing import Any

from collections import Counter, defaultdict
from itertools import pairwise
from math import ceil
from statistics import median

import cv2
import numpy as np
import pymupdf
from shapely import Polygon, get_parts, make_valid

from pv_topology.extract.glyph.runs import outlined_text_runs, record_glyph
from pv_topology.extract.pdf.raster_outlines import raster_outline_paths


SCALE = 4

def runs(on):
    edges = np.diff(np.r_[0, on, 0].astype(np.int8))
    return zip(np.flatnonzero(edges == 1).tolist(), np.flatnonzero(edges == -1).tolist())


class ScanCrop:
    def __init__(self, page, bounds, scale=SCALE):
        self.scale = scale
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), clip=pymupdf.Rect(bounds),
                                 colorspace=pymupdf.csGRAY, alpha=False, annots=False)
        self.origin = pixmap.x, pixmap.y
        self.gray: Any = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(pixmap.height, pixmap.width)

    def pixel_box(self, bounds):
        return tuple(round(value * self.scale) - self.origin[i % 2] for i, value in enumerate(bounds))

    def display_box(self, bounds):
        return [(value + self.origin[i % 2]) / self.scale for i, value in enumerate(bounds)]

    def display_points(self, points):
        return [self.display_box(point) for point in points]


def component_contours(scan, ink, config):
    left, top, right, bottom = scan.pixel_box(config["component_bounds_pt"])
    (min_w, max_w), (min_h, max_h) = config["component_size_pt"]
    crop = ink[top:bottom, left:right].astype(np.uint8)
    offset = (left, top)
    closed = cv2.morphologyEx(crop, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    contours, hierarchy = cv2.findContours(closed, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return []
    holes = defaultdict(list)
    for contour, relation in zip(contours, hierarchy[0], strict=True):
        if relation[3] >= 0:
            holes[relation[3]].append(contour)
    size_band = (min_w, max_w, min_h, max_h)
    matches: list[Any] = []
    for sibling_holes in holes.values():
        regions = [symbol_region(hole, offset, size_band) for hole in sibling_holes]
        matches.extend(region for region in regions if region)
        leftover = [hole for hole, region in zip(sibling_holes, regions, strict=True) if region is None]
        if len(leftover) > 1:
            pairs = crossed_symbols(leftover, crop, offset, size_band)
            claims = Counter(index for pair in pairs for index in pair)
            matches.extend(region for (first, second), region in pairs.items()
                           if claims[first] == claims[second] == 1)
    return sorted(matches)


def crossed_symbols(holes, ink, offset, size_band):
    boxes = [(x, y, x + width, y + height) for x, y, width, height in map(cv2.boundingRect, holes)]
    candidates = {}
    for split_axis, rail_axis, ink_rows in ((1, 0, ink), (0, 1, ink.T)):
        sections = sorted((box[rail_axis], box[rail_axis + 2], box[split_axis], box[split_axis + 2], index)
                          for index, box in enumerate(boxes))
        for position, (rail_start, end, top, bottom, index) in enumerate(sections):
            for next_position in range(position + 1, len(sections)):
                next_start, next_end, next_top, next_bottom, next_index = sections[next_position]
                # Two shared columns are needed to measure the line direction.
                if next_start + 1 >= end:
                    break
                (first_top, first_bottom, first), (second_top, second_bottom, second) = sorted(
                    ((top, bottom, index), (next_top, next_bottom, next_index)))
                rail_end = max(end, next_end)
                if (first_top >= second_top or first_bottom >= second_bottom
                        or rail_end - rail_start > size_band[2 * rail_axis + 1] * SCALE
                        or second_bottom - first_top > size_band[2 * split_axis + 1] * SCALE):
                    continue
                outline = cv2.convexHull(np.concatenate((holes[first], holes[second])))
                region = symbol_region(outline, offset, size_band)
                if region is None:
                    continue
                fragments = [holes[i][:, :, [rail_axis, split_axis]].copy(order="C") for i in (first, second)]
                samples = ((first_top + first_bottom) // 2, (second_top + second_bottom) // 2)
                band = ink_rows[first_top:second_bottom]
                if crosses_frame(band, fragments, rail_start, rail_end, first_top, samples):
                    candidates[tuple(sorted((first, second)))] = region
    return candidates


def crosses_frame(band, fragments, left, right, top, samples):
    """Measure the line between fragment edges and verify its continuation into outside ink."""
    masks = []
    for contour in fragments:
        mask = np.zeros((band.shape[0], right - left), np.uint8)
        cv2.drawContours(mask, [contour], -1, 1, cv2.FILLED, offset=(-left, -top))
        masks.append(mask)
    upper, lower = masks
    columns = np.flatnonzero(upper.any(axis=0) & lower.any(axis=0))
    upper_edge = band.shape[0] - 1 - upper[::-1, columns].argmax(axis=0)
    lower_edge = lower[:, columns].argmax(axis=0)
    facing = upper_edge <= lower_edge
    columns = columns[facing] + left
    if columns.size < 2:
        return False

    centers = (upper_edge[facing] + lower_edge[facing]) / 2
    rows = np.arange(band.shape[0])[:, None]
    corridor = (rows >= upper_edge[facing]) & (rows <= lower_edge[facing])
    sample_rows = tuple(y - top for y in samples)
    for rail, direction in ((left, 1), (right - 1, -1)):
        outside = outside_rail(band, rail, -direction, sample_rows)
        if outside is None:
            continue
        xs, ys = columns[::direction], centers[::direction]
        distance = abs(xs[0] - outside)
        # Fit the local line over twice the distance to the outside pixel.
        count = 2 * distance + 1
        _, center = np.polyfit(xs[:count] - outside, ys[:count], 1)
        start = round(center)
        if not 0 <= start < band.shape[0]:
            continue
        far = xs[-1]
        path = band[:, min(outside, far):max(outside, far) + 1][:, ::direction].copy()
        path[:, np.abs(xs - outside)] &= corridor[:, ::direction]
        if crosses_ink(path, start, round(ys[-1])):
            return True
    return False


def outside_rail(ink_rows, rail, direction, samples):
    """Locate the first clear pixel beyond the frame ink in either unsplit interior row."""
    distances = []
    for y in samples:
        row = ink_rows[y]
        edge = row[:rail + 1][::-1] if direction < 0 else row[rail:]
        first_clear = int(np.argmax(edge == 0))
        if first_clear:
            distances.append(first_clear)
    if distances:
        return rail + direction * min(distances)
    return None


def crosses_ink(band, start, finish):
    """Follow unbroken ink between the projected exit and the observed divider center."""
    reached = np.zeros(band.shape[0], dtype=bool)
    reached[start] = band[start, 0]
    for column in band[:, 1:].T:
        adjacent = reached.copy()
        adjacent[1:] |= reached[:-1]
        adjacent[:-1] |= reached[1:]
        reached = adjacent & column
        if not reached.any():
            return False
    return bool(reached[finish])


def symbol_region(contour, offset, size_band):
    """The region a symbol interior occupies, or None when its size and fill are not symbol-like."""
    min_w, max_w, min_h, max_h = size_band
    x, y, width, height = cv2.boundingRect(contour)
    if not (min_w <= width / SCALE <= max_w and min_h <= height / SCALE <= max_h
            and cv2.contourArea(contour) >= .5 * width * height):
        return None
    polygon = Polygon(contour[:, 0] + offset)
    if not polygon.is_valid:
        # A pixel contour can retrace a spur touching the visible inner edge.
        parts = [part for part in get_parts(make_valid(polygon)) if part.geom_type == "Polygon"]
        if len(parts) != 1:
            return None
        polygon = parts[0]
    return ((x + offset[0], y + offset[1], x + width + offset[0], y + height + offset[1]),
            list(polygon.exterior.coords)[:-1])


def bracket_boxes(scan, ink, config):
    x0, y0, x1, y1 = scan.pixel_box(config["port_bounds_pt"])
    max_gap = round(config["port_max_gap_pt"] * SCALE)
    kernel = np.ones((max_gap // 2 * 2 + 1, 1), np.uint8)
    dark = (scan.gray[y0:y1, x0:x1] < config["port_ink_threshold"]).astype(np.uint8)
    columns = cv2.morphologyEx(dark, cv2.MORPH_CLOSE, kernel)
    arm_width = ceil(config["port_arm_min_pt"] * SCALE)
    min_height = ceil(config["port_min_height_pt"] * SCALE)
    groups: list[Any] = []
    for column in range(x1 - x0):
        x = x0 + column
        for start, stop in runs(columns[:, column]):
            if start == 0 or stop == y1 - y0 or stop - start < min_height:
                continue
            top, bottom = y0 + start, y0 + stop
            arm_x = slice(x + 1, x + 1 + arm_width)
            top_arm = np.any(ink[max(0, top - 3):top + 4, arm_x], axis=0)
            bottom_arm = np.any(ink[bottom - 4:bottom + 3, arm_x], axis=0)
            if min(top_arm.sum(), bottom_arm.sum()) < arm_width:
                continue
            item = (x, top, bottom)
            group = next((g for g in groups if x - g[-1][0] <= 3
                          and abs(top - g[-1][1]) <= 5 and abs(bottom - g[-1][2]) <= 5), None)
            if group is None:
                groups.append([item])
            else:
                group.append(item)
    return sorted((tuple(int(median(values) + .5) for values in zip(*group)) for group in groups),
                  key=lambda bracket: (bracket[1], bracket[0]))


def port_glyphs(page, scan, brackets, region, atlas, tolerance):
    config = region["raster_wiring"]
    left, right = [round(x * SCALE) for x in config["port_text_offsets_pt"]]
    ports = []
    for x, top, bottom in brackets:
        frame = pymupdf.Rect(scan.display_box((x + left, top + 3, x + right, bottom - 3)))
        box = frame & pymupdf.Rect(region["bounds_pt"]) & page.rect
        readings = []
        if not box.is_empty:
            paths = raster_outline_paths(page, list(box))
            for run in outlined_text_runs(paths, region["label"], list(box), {(0, 0, 0)}):
                glyphs = [record_glyph(path, page.number + 1, atlas, tolerance) for path in run]
                boxes = [path["bbox_pt"] for path in run]
                readings.append({"glyphs": glyphs,
                                 "bbox": [min(b[0] for b in boxes), min(b[1] for b in boxes),
                                          max(b[2] for b in boxes), max(b[3] for b in boxes)]})
        ports.append({"bbox": scan.display_box((x, top, x + ceil(config["port_arm_min_pt"] * SCALE), bottom)),
                      "readings": readings})
    return ports


def trace_span(scan, ink, left, right, center, deviation):
    """Trace monotonically along a row, recording every missing pixel interval."""
    top = max(0, center - deviation)
    bottom = min(ink.shape[0], center + deviation + 1)
    band = ink[top:bottom, left:right + 1]
    height, width = band.shape
    offsets = np.abs(np.arange(height) + top - center) * .025
    cost = (~band[:, 0]).astype(float) * 10 + offsets
    parents = np.zeros((width, height), dtype=np.int8)
    for column in range(1, width):
        previous = np.pad(cost, 1, constant_values=np.inf)
        choices = np.stack((previous[:-2] + .5, previous[1:-1], previous[2:] + .5))
        parent = np.argmin(choices, axis=0)
        parents[column] = parent - 1
        cost = choices[parent, np.arange(height)] + (~band[:, column]) * 10 + offsets
    row = int(np.argmin(cost))
    pixels = []
    for column in reversed(range(width)):
        pixels.append(row)
        row += parents[column, row]
    pixels = np.array(pixels[::-1])
    missing = runs(~band[pixels, np.arange(width)])
    gaps = [{"bbox": scan.display_box((left + a, top + int(pixels[a:b].min()),
                                       left + b, top + int(pixels[a:b].max()) + 1)),
             "length_pt": (b - a) / SCALE} for a, b in missing]
    vertices = np.stack((np.arange(left, right + 1), pixels + top), axis=1).astype(np.float32)
    path = cv2.approxPolyDP(vertices, .75, False)[:, 0, :].astype(int).tolist()
    return {"points": scan.display_points(path), "gaps": gaps}


def trace_row(scan, ink, label, modules, brackets, region):
    config = region["raster_wiring"]
    x0, y0, x1, y1 = scan.pixel_box(label["source_ref"]["bbox"])
    center = (y0 + y1) / 2
    tolerance = round(config["row_tolerance_pt"] * SCALE)
    deviation = max(1, round(config["trace_deviation_pt"] * SCALE))
    members = [i for i, (x, y, _, bottom) in enumerate(modules)
               if x > x1 and abs((y + bottom) / 2 - center) <= tolerance]
    row: dict[str, Any] = {"module_indices": members, "status": "broken", "reason": "No traceable horizontal scan row."}
    if not members or not brackets:
        return row
    boxes = [modules[i] for i in members]
    if any(a[2] >= b[0] for a, b in pairwise(boxes)):
        return {**row, "status": "ambiguous", "reason": "Overlapping scan symbols compete for this row."}
    if boxes[0][0] - x1 > region["label"]["match_distance_pt"] * SCALE:
        return row
    terminal_x = min(x for x, _, _ in brackets)
    start = boxes[-1][2] + 2
    if terminal_x <= start:
        return row
    top = max(0, round(center) - tolerance)
    bottom = min(ink.shape[0], round(center) + tolerance + 1)
    strength = (scan.gray[top:bottom, start:terminal_x] < config["port_ink_threshold"]).mean(axis=1)
    tracks = list(runs(strength >= .88))
    if not tracks:
        row["bbox"] = scan.display_box((min(x0, boxes[0][0]), top, terminal_x + 1, bottom))
        row["reason"] = "No continuous terminal approach is supported by the scan."
        return row
    if len(tracks) != 1:
        return {**row, "status": "ambiguous", "reason": "Multiple horizontal tracks compete for the scan label."}
    first, last = tracks[0]
    peak = np.flatnonzero(strength[first:last] == strength[first:last].max())
    y = top + first + int(median([int(value) for value in peak]))
    reachable = [(i, x) for i, (x, a, b) in enumerate(brackets) if a < y < b]
    if len(reachable) != 1:
        status = "ambiguous" if reachable else "broken"
        return {**row, "status": status, "reason": "The scan row does not reach a unique MPPT bracket."}
    port, right = reachable[0]
    spans = [trace_span(scan, ink, a[2] - 1, b[0], y, deviation) for a, b in pairwise(boxes)]
    spans.append(trace_span(scan, ink, boxes[-1][2] - 1, right, y, deviation))
    row.update(bbox=scan.display_box((boxes[0][0], min(boxes[0][1], top),
                                      right + 1, max(boxes[-1][3], bottom))), spans=spans)
    for span in spans[:-1]:
        width = span["points"][-1][0] - span["points"][0][0] + 1 / SCALE
        lengths = [gap["length_pt"] for gap in span["gaps"]]
        if max(lengths, default=0) > config["max_gap_pt"] or sum(lengths) > .2 * width:
            row["reason"] = "A scan connection between visible symbols exceeds the short-gap tolerance."
            return row
    if spans[-1]["gaps"]:
        row["reason"] = "The scan wire is interrupted before the MPPT bracket."
        return row
    end_y = round(spans[-1]["points"][-1][1] * SCALE) - scan.origin[1]
    terminal_ports = [index for index, (_, a, b) in enumerate(brackets) if a < end_y < b]
    if terminal_ports != [port]:
        return {**row, "status": "ambiguous", "reason": "The traced endpoint does not identify the same unique MPPT bracket."}
    row.update(status="traced", reason="Unique horizontal scan path reaches the bracket.", port_index=port)
    return row


def prepare_raster_wiring(page, region, labels, atlas, glyph_tolerance):
    config = region["raster_wiring"]
    area = region["bounds_pt"]
    if region.get("raster_evidence"):
        # The bracket detector samples ink beyond its vertical search column.
        ports = pymupdf.Rect(config["port_bounds_pt"]) + (0, 0, config["port_arm_min_pt"], 0)
        area = (pymupdf.Rect(region["label"]["raster_outline_bounds_pt"]) | ports) & pymupdf.Rect(area)
    scan = ScanCrop(page, area)
    ink = scan.gray < config["ink_threshold"]
    contours = component_contours(scan, ink, config)
    modules = [bounds for bounds, _ in contours]
    brackets = bracket_boxes(scan, ink, config)
    rows = [{"label_index": index, **trace_row(scan, ink, label, modules, brackets, region)}
            for index, label in enumerate(labels)]
    claims = Counter(i for row in rows for i in row["module_indices"])
    for row in rows:
        if any(claims[i] > 1 for i in row["module_indices"]):
            row.update(status="ambiguous", reason="More than one scan label claims the same visible symbol.")
            row.pop("port_index", None)
    return {
        "modules": [{"bbox": scan.display_box(bounds), "polygon": scan.display_points(contour)}
                    for bounds, contour in contours],
        "ports": port_glyphs(page, scan, brackets, region, atlas, glyph_tolerance), "rows": rows,
    }
