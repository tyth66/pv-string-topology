"""Distinguish roof partitions from independently captioned electrical paths."""
from typing import Any

from collections import Counter, defaultdict
from math import dist

from shapely import Polygon, STRtree, box

from pv_topology.extract.pdf.linework import join_strips, triangle_strips

from .path_geometry import adjacent_labels, label_binding


def _bounds_key(bounds):
    return tuple(round(value, 2) for value in bounds)


def _dimensioned_rules(marks, layers, spans):
    frames, rules, dimensions = defaultdict(list), defaultdict(list), defaultdict(list)
    for mark in marks:
        items = mark["items"]
        if mark["type"] != "s" or not items or len(items) > 3 or mark["dashes"] not in ("[] 0", None):
            continue
        bounds = mark["bbox_pt"]
        seq = mark["seqno"]
        for axis in (0, 1):
            start, end = bounds[axis::2]
            if (axis, start, end) not in spans:
                continue
            across = 1 - axis
            low, high = bounds[across::2]
            key = axis, start, end, mark["stroke"], mark["width_pt"], layers[seq]
            if items[0][0] in ("re", "qu") and len(items) == 1:
                if items[0][0] == "re" or all(p[across] in (low, high) and p[axis] in (start, end)
                                              for p in items[0][1:]):
                    frames[key].append((low, high, seq, None))
                continue
            if not all(item[0] == "l" for item in items):
                continue
            if low == high:
                if len(items) == 1 or (len(items) == 2 and items[0][1:] == items[1][:0:-1]):
                    rules[key].append((low, seq, len(items) == 2, bounds))
                continue
            if len(items) != 3:
                continue
            legs = {a[axis] for _, a, b in items if a[axis] == b[axis] and {a[across], b[across]} == {low, high}}
            if legs != {start, end}:
                continue
            for _, a, b in items:
                if a[across] == b[across] and {a[axis], b[axis]} == legs:
                    if low < a[across] < high:
                        dimensions[key].append((low, high, seq))
                    else:
                        frames[key].append((low, high, seq, high if a[across] == low else low))

    for key in frames.keys() & dimensions.keys() & rules.keys():
        width = key[4]
        doubled = {at: seq for at, seq, twice, _ in rules[key] if twice}
        for low, high, frame, opening in frames[key]:
            if opening is not None and opening not in doubled:
                continue
            for a, b, dimension in dimensions[key]:
                if not 0 < max(low - b, a - high) < high - low:
                    continue
                for at, seq, twice, bounds in rules[key]:
                    if (twice and at == opening) or (not twice and abs(at - (low + high) / 2) <= width / 4):
                        proof = {frame, seq, dimension}
                        if opening is not None:
                            proof.add(doubled[opening])
                        yield _bounds_key(bounds), dict(kind="dimensioned_partition", seqnos=sorted(proof))


def _filled_partitions(marks, layers, minimum):
    """A heavy closed polygon shares walls with adjacent, separately inked areas."""
    strips: dict[Any, Any] = {}
    ink: dict[Any, Any] = {}
    triangles = (mark for mark in marks if mark["type"] == "f" and len(mark["items"]) == 3)
    for seq, color, ends, width, area in triangle_strips(triangles, footprints=ink):
        (x, y), (u, v) = sorted(ends)
        length = dist(*ends)
        if (width < minimum or length <= 3 * width or length * width > 1.55 * area
                or min(abs(x - u), abs(y - v)) > width / 4 or layers[seq] != layers[seq + 1]):
            continue
        axis = int(abs(y - v) > abs(x - u))
        bounds = (min(x, u), min(y, v), max(x, u), max(y, v))
        strips[seq] = (color, layers[seq]), axis, ends, width, bounds
    for start, (style, axis, ends, width, _) in strips.items():
        sides = [ends]
        seq = start + 2
        while seq in strips:
            other, direction, points, w, _ = strips[seq]
            if (other != style or axis == direction or max(width, w) > 1.2 * min(width, w)
                    or not ink[seq - 2].intersects(ink[seq])):
                break
            sides.append(points)
            axis = direction
            line = join_strips(sides, width)
            if not line:
                break
            if (len(sides) >= 4 and len(sides) % 2 == 0 and dist(line[0], line[-1]) <= min(width, w)
                    and ink[start].intersects(ink[seq])):
                # Joined ink can overrun the corner and leave a short backtrack on the centreline.
                polygon = Polygon(line[:-1])
                if polygon.is_valid and polygon.area > 25 * width ** 2:
                    yield from _shared_walls(strips, start, seq)
                break
            seq += 2


def _shared_walls(strips, start, end):
    for seq in range(start, end + 1, 2):
        style, axis, _, width, bounds = strips[seq]
        lo, hi = bounds[axis::2]
        for peer, (other, direction, _, w, rect) in strips.items():
            if (start <= peer <= end or other != style or axis != direction
                    or max(width, w) > 1.2 * min(width, w)):
                continue
            a, b = rect[axis::2]
            gap = abs(sum(bounds[1 - axis::2]) - sum(rect[1 - axis::2])) / 2
            if (.25 * width < gap < width and min(abs(a - lo), abs(b - hi)) < width
                    and min(b, hi) - max(a, lo) >= .8 * max(hi - lo, b - a)):
                seqnos = sorted([*range(start, end + 2), peer, peer + 1])
                for side in (bounds, rect):
                    yield _bounds_key(side), dict(kind="filled_partition", seqnos=seqnos, width=width)


def separate_partitions(data, original, drawings):
    """Retire a structural crossing only when every cell has its own measured, labelled passage."""
    routes, labels = data["paths"], data["labels"]
    if not routes or sum(bool(label["count"]) for label in labels) < 2:
        return
    spans = {(i, r["bbox"][i], r["bbox"][i + 2]) for r in routes for i in (0, 1)
             if r["bbox"][1 - i] == r["bbox"][3 - i]}
    layers = {mark["seqno"]: mark["layer"] for mark in drawings}
    keys = [_bounds_key(route["bbox"]) for route in routes]
    sizes = {}
    for key, route in zip(keys, routes):
        x, y, u, v = route["outlines"][0]
        sizes[key] = min(u - x, v - y)
    candidates = dict(_dimensioned_rules(original["paths"], layers, spans))
    for bounds, proof in _filled_partitions(original["paths"], layers, min(sizes.values()) / 4):
        if bounds in sizes and proof["width"] >= sizes[bounds] / 4:
            candidates[bounds] = proof
    if not candidates:
        return
    multiplicity = Counter(keys)
    tree = STRtree([box(*label["bbox"]) for label in labels])
    counts = {tuple(label["bbox"]): label["count"] for label in labels}
    nearby: Any = defaultdict(dict)
    for key, route in zip(keys, routes):
        if key in candidates:
            axis = route["axis"]
            simple = len(axis) == 2 or (len(axis) == 3 and axis[0] == axis[2])
            if (multiplicity[key] > 1 or not simple
                    or any(counts[anchor] == len(route["outlines"]) and distance <= short
                           for anchor, distance, short in adjacent_labels(route, tree))):
                del candidates[key]
            else:
                continue
        group = frozenset(map(tuple, route["outlines"]))
        for anchor, distance, short in adjacent_labels(route, tree):
            if group not in nearby[anchor] or distance < nearby[anchor][group][0]:
                nearby[anchor][group] = distance, short, {}, route["outlines"]
    owners = defaultdict(set)
    for label in labels:
        paths = nearby[tuple(label["bbox"])]
        if not paths:
            continue
        group = min(paths, key=lambda key: paths[key][0])
        if (len(group) == label["count"] and label_binding(label, group, paths, {}, label["code"], [],
                                                          counted=True) == "supported"):
            for cell in group:
                owners[cell].add((label["code"], group))

    retained = []
    for key, route in zip(keys, routes):
        evidence = candidates.get(key)
        cells = [owners[tuple(r)] for r in route["outlines"]] if evidence else []
        if cells and all(len(matches) == 1 for matches in cells):
            codes = {code for matches in cells for code, _ in matches}
            if len(codes) > 1:
                data["bands"].append(dict(evidence or {}, bbox=route["bbox"], supporting_labels=sorted(codes)))
                continue
        retained.append(route)
    data["paths"] = retained
