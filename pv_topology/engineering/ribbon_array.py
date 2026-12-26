"""Inspect a dimensioned module array with native labels and filled cable ribbons."""
from collections import Counter
from dataclasses import dataclass, replace
from math import sqrt
import re
from statistics import median
from types import SimpleNamespace

from shapely import LineString, Polygon, STRtree, box

from pv_topology.extract.pdf.linework import ribbon_paths
from . import wiring
from .array_membership import counted_array


@dataclass(frozen=True)
class ArraySheet:
    outlines: list
    routes: list[wiring.Route]


_CODE = re.compile(r"([A-Z]+\d+ZC\d+)(?:\((\d+)(?:块)?\))?")


def native_labels(words):
    """A PDF text line can contain several codes, each split at a different space."""
    for i, word in enumerate(words):
        text = word["text"].strip().upper()
        if not re.fullmatch(r"[A-Z]+\d+.*", text):
            continue
        parts = [word]
        for nxt in words[i + 1:i + 3]:
            if (not word.get("line") or nxt.get("line") != word["line"]
                    or not re.fullmatch(r"\d*ZC\d+(?:\(\d+块?\))?|\(\d+块?\)", nxt["text"].strip(), re.I)):
                break
            if text.endswith(")") or "ZC" in text and not nxt["text"].startswith("("):
                break
            text += nxt["text"].strip().upper()
            parts.append(nxt)
        if match := _CODE.fullmatch(text):
            yield wiring._Label(match[1], text, wiring._union_rects(w["bbox_pt"] for w in parts),
                                count=int(match[2]) if match[2] else None)


def _module_outlines(record, expected):
    shapes = []
    for path in record["paths"]:
        items = path["items"]
        if path["type"] == "s" and len(items) == 1 and items[0][0] == "qu":
            shapes.append(Polygon(items[0][1:]))
    if len(shapes) < expected:
        return None
    area = median(p.area for p in shapes)
    shapes = [p for p in shapes if p.is_valid and .97 * area < p.area < 1.03 * area]
    if len(shapes) == expected + 1:
        # A component symbol in the legend has a caption and is isolated from the array.
        captions = [box(*w["bbox_pt"]) for w in record["words"] if w["text"] == "光伏组件"]
        index = STRtree(shapes)
        isolated = [p for p in shapes if any(p.distance(c) < 4 * sqrt(area) for c in captions)
                    and len(index.query(p, predicate="dwithin", distance=sqrt(area))) == 1]
        if len(isolated) == 1:
            shapes.remove(isolated[0])
    if len(shapes) != expected:
        return None
    return shapes, sqrt(area)


def _pair_labels(lines, labels):
    """Require mutually unique nearest labels with a margin in both directions."""
    centers = [box(*label.bbox).centroid for label in labels]
    distances = [[line.distance(point) for point in centers] for line, _ in lines]
    chosen = []
    for i, row in enumerate(distances):
        j, second = sorted(range(len(row)), key=row.__getitem__)[:2]
        label = labels[j]
        # Both paths may shift by the endpoint join tolerance in opposite directions.
        margin = 2 * wiring._JOIN_TOLERANCE
        if (row[j] > 1.5 * label.text_size or row[second] <= row[j] + margin
                or any(other[j] <= row[j] + margin for k, other in enumerate(distances) if k != i)):
            return None
        chosen.append(label)
    return chosen


def inspect_array(record):
    words = record["words"]
    counts = [int(words[i + 1]["text"]) for i in range(1, len(words) - 1)
              if words[i]["text"] == "块" and words[i + 1]["text"].isdigit()
              and re.fullmatch(r"\d+(?:\.\d+)?Wp", words[i - 1]["text"], re.I)]
    if not counts or not sum(counts) or wiring._native_signs(record):
        return None
    labels = list(native_labels(words))
    if len(labels) < 2:
        return None
    original = _module_outlines(record, sum(counts))
    if not original:
        return None
    shapes, size = original
    index = STRtree(shapes)
    options = SimpleNamespace(min_span=.45 * size, width_range=(.025 * size, .12 * size),
                              join_tolerance=.001, ribbon_join_tolerance=wiring._JOIN_TOLERANCE)
    lines = []
    for _, seqnos, points, reason in ribbon_paths(record["paths"], options):
        if not points or reason != "ribbon_seam":
            continue
        line = LineString(points)
        if len(index.query(line, predicate="intersects")) >= 4:
            if not line.is_simple:
                return None
            lines.append((line, seqnos))
    if len(lines) < 2 or len(lines) > len(labels):
        return None
    chosen = _pair_labels(lines, labels)
    if not chosen:
        return None
    extras = [label for label in labels if label not in chosen]
    for label in extras:
        area = box(*label.bbox)
        if not all(any(key in word["text"] and area.distance(box(*word["bbox_pt"])) < 6 * label.text_size
                       for word in words) for key in ("逆变器编号", "组串编号")):
            return None
    routes = [wiring.Route(label.code, line.bounds, [], False, seqnos, label.bbox, list(line.coords),
                           dict(printed_code=label.code, printed_count=label.count))
              for label, (line, seqnos) in zip(chosen, lines, strict=True)]
    return ArraySheet([list(p.exterior.coords)[:-1] for p in shapes], routes)


def resolve_array(sheet, counts):
    """Distinguish a repeated print only when exactly one complete assignment survives."""
    by_code = Counter(route.code for route in sheet.routes)
    repeats = [key for key, n in by_code.items() if n > 1]
    variants = [sheet.routes]
    if repeats:
        if len(repeats) != 1 or by_code[repeats[0]] != 2:
            return None
        duplicate = repeats[0]
        groups = {key.split("ZC")[0] for key in by_code}
        missing = [key for key in counts.keys() - by_code.keys()
                   if key.split("ZC")[0] in groups and key.endswith("ZC" + duplicate.split("ZC")[1])]
        if len(missing) != 1:
            return None
        variants = [[replace(row, code=missing[0]) if row is candidate else row for row in sheet.routes]
                    for candidate in sheet.routes if candidate.code == duplicate]
    solutions = []
    for rows in variants:
        if any(row.evidence["printed_count"] not in (None, counts.get(row.code)) for row in rows):
            continue
        resolved = counted_array(rows, sheet.outlines, counts)
        if resolved:
            solutions.append(resolved)
    return solutions[0] if len(solutions) == 1 else None
