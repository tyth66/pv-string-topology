"""Read small outlined serial labels whose baselines are rotated in a PDF."""

from __future__ import annotations

import re
from collections import Counter, defaultdict

import numpy as np
from PIL import Image, ImageDraw
from shapely import points

from pv_topology.extract.access.raster_table import _ocr_frames
from pv_topology.extract.glyph.strokes import spatial_groups, stroke_components


def oblique_array(paths):
    """Look for repeated skewed panel quadrilaterals before reading rotated ink."""
    count = 0
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] != "qu":
            continue
        a, b, c, d = path["bbox_pt"]
        if min(c - a, d - b) < 3:
            continue
        if all(x not in (a, c) or y not in (b, d) for x, y in path["items"][0][1:]):
            count += 1
            if count >= 4:
                return True
    return False


def _label_groups(components):
    if len(components) < 3:
        return []
    threshold = max(2.0, 1.2 * float(np.median([item["span"] for item in components])))
    centers = points([item["center"] for item in components])
    clusters = spatial_groups(components, centers, centers, predicate="dwithin", distance=threshold)
    return [group for group in clusters if 6 <= len(group) <= 12]


def _axis(group):
    centers = np.array([component["center"] for component in group])
    values, vectors = np.linalg.eigh(np.cov(centers.T))
    vector = vectors[:, int(np.argmax(values))]
    return float(vector[0]), float(vector[1])


def _render(group, dx, dy, scale, line_width):
    def transform(point):
        return dx * point[0] + dy * point[1], -dy * point[0] + dx * point[1]

    segments = []
    for component in group:
        for path in component["paths"]:
            for item in path.get("items") or ():
                if item[0] == "l":
                    segments.append([transform(point) for point in item[1:]])
    xs = [point[0] for segment in segments for point in segment]
    ys = [point[1] for segment in segments for point in segment]
    padding = 30
    x0, y0 = min(xs), min(ys)
    width = max(1, int(round((max(xs) - min(xs)) * scale)) + 2 * padding)
    height = max(1, int(round((max(ys) - min(ys)) * scale)) + 2 * padding)
    image = Image.new("L", (width, height), 255)
    draw = ImageDraw.Draw(image)
    for segment in segments:
        draw.line([(padding + (x - x0) * scale, padding + (y - y0) * scale)
                   for x, y in segment], fill=0, width=line_width)
    return np.asarray(image)


def _normalize(text, expected):
    compact = re.sub(r"\s+", "", text).upper()
    # Fold round glyphs only in the numeric fields of a complete serial number.
    match = re.fullmatch(r"(\d+#[A-Z]+?)([0-9OQ]+)-([0-9OQ]+)", compact)
    if match and len(compact) == expected:
        digits = str.maketrans({"O": "0", "Q": "0"})
        return f"{match[1]}{match[2].translate(digits)}-{match[3].translate(digits)}"


def _recognize_groups(groups):
    if len(groups) < 2:
        return []
    sizes = Counter(len(group) for group in groups)
    common_size, consistent = sizes.most_common(1)[0]
    if consistent * 2 < len(groups) or common_size < 6:
        return []
    frames = []
    for index, group in enumerate(groups):
        dx, dy = _axis(group)
        for reverse in (False, True):
            ax, ay = (-dx, -dy) if reverse else (dx, dy)
            for line_width in (4, 5, 6):
                frames.append((index, reverse, line_width,
                               _render(group, ax, ay, 12, line_width)))
    images = [(f"{index}_{reverse}_{line_width}", image)
              for index, reverse, line_width, image in frames]
    texts, error = _ocr_frames(images, language="eng",
                              whitelist="0123456789#ABCDEFGHIJKLMNOPQRSTUVWXYZ-",
                              psm="7", timeout=90)
    if error:
        return []
    labels = []
    for index, group in enumerate(groups):
        expected = len(group)
        candidates = []
        for reverse in (False, True):
            for line_width in (4, 5, 6):
                text = _normalize(texts.get(f"{index}_{reverse}_{line_width}", ""), expected)
                if text:
                    candidates.append(text)
        if not candidates:
            continue
        counts = Counter(candidates)
        selected, votes = counts.most_common(1)[0]
        if sum(n == votes for n in counts.values()) > 1:
            continue
        boxes = [component["bbox"] for component in group]
        bbox = [min(v[0] for v in boxes), min(v[1] for v in boxes),
                max(v[2] for v in boxes), max(v[3] for v in boxes)]
        labels.append({"label_text": selected, "parsed_id": selected,
                       "group_id": selected.rsplit("-", 1)[0], "native": True,
                       "source_ref": {}})
        labels[-1]["_bbox"] = bbox
        labels[-1]["_seqnos"] = [path["seqno"] for component in group
                                 for path in component["paths"]]
    return labels


def discover_rotated_stroked_labels(paths, bounds, source_ref, *, max_span_pt=12.0, require_routes=False):
    """Discover rotated outlined serial labels without relying on a crop calibration."""
    left, top, right, bottom = bounds
    by_style = defaultdict(list)
    routes: Counter = Counter()
    for path in paths:
        if (path.get("type") != "s" or path.get("stroke") is None
                or not path.get("width_pt") or not path.get("items")
                or not any(item[0] == "l" for item in path["items"])):
            continue
        x0, y0, x1, y1 = path["bbox_pt"]
        if not (left <= x0 and top <= y0 and right >= x1 and bottom >= y1):
            continue
        style = (tuple(round(float(value), 6) for value in path["stroke"]),
                 round(float(path["width_pt"]), 2))
        if max(x1 - x0, y1 - y0) <= max_span_pt:
            by_style[style].append(path)
        elif len(path["items"]) > 1 and any(
                item[0] == "l" and max(abs(item[1][i] - item[2][i]) for i in (0, 1)) >= max_span_pt
                for item in path["items"]):
            routes[style] += 1

    ranked = []
    for style, glyph_paths in by_style.items():
        if len(glyph_paths) < 6 or (require_routes and routes[style] < 2):
            continue
        groups = [group for group in _label_groups(stroke_components(glyph_paths, .13))
                  if 6 <= len(group) <= 12]
        if len(groups) < 2:
            continue
        sizes = Counter(len(group) for group in groups)
        common_size, consistent = sizes.most_common(1)[0]
        if consistent < 2:
            continue
        consistent_groups = [group for group in groups if len(group) == common_size]
        ranked.append((consistent, common_size, len(glyph_paths), style, consistent_groups))

    for _, _, _, _, groups in sorted(ranked, key=lambda item: item[:3], reverse=True)[:4]:
        recognized = _recognize_groups(groups)
        if not recognized:
            continue
        for item in recognized:
            item["source_ref"] = {**source_ref, "bbox": item.pop("_bbox"),
                                   "seqnos": item.pop("_seqnos")}
        return recognized
    return []


def rotated_stroked_labels(paths, bounds, config, source_ref):
    left, top, right, bottom = bounds
    routes = set(config.get("eligible_seqnos") or ())
    stroke = tuple(config["stroke"])
    low, high = config.get("width_range", (0, 1))
    max_span = config.get("glyph_max_span_pt", 8.0)
    by_width = defaultdict(list)
    for path in paths:
        if (path.get("type") != "s" or path.get("seqno") in routes
                or tuple(path.get("stroke") or ()) != stroke
                or not low <= (path.get("width_pt") or 0) <= high):
            continue
        a, b, c, d = path["bbox_pt"]
        if (not (left <= a and top <= b and right >= c and bottom >= d)
                or max(c - a, d - b) > max_span
                or not any(item[0] == "l" for item in path.get("items") or ())):
            continue
        by_width[round(path["width_pt"], 2)].append(path)

    best = None
    for width, glyph_paths in sorted(by_width.items()):
        if len(glyph_paths) > 5000:
            continue
        components = stroke_components(glyph_paths, .13)
        groups = _label_groups(components)
        if len(groups) < 2:
            continue
        labels = []
        for item in _recognize_groups(groups):
            item["source_ref"] = {**source_ref, "bbox": item.pop("_bbox"),
                                  "seqnos": item.pop("_seqnos")}
            labels.append(item)
        if len(labels) > (len(best[1]) if best else 0):
            best = (width, labels)
    return best[1] if best else []
