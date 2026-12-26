"""Check translated CAD plans even when a copy explodes blocks into individual lines."""

from bisect import bisect_left, bisect_right
from collections import defaultdict
from itertools import pairwise
from math import dist


def label_shifts(labels, bounds, tolerance):
    groups = defaultdict(list)
    for label in labels:
        groups[label.code].append(label)
    if len(groups) < 3 or len({len(rows) for rows in groups.values()}) != 1:
        return
    left, bottom, right, top = bounds
    selected = []
    shifts = None
    for rows in groups.values():
        primary = [r for r in rows if left <= r.anchor[0] <= right and bottom <= r.anchor[1] <= top]
        if len(primary) != 1 or len({r.raw for r in rows}) != 1:
            return
        label, = primary
        selected.append(label)
        offsets = [(r.anchor[0] - label.anchor[0], r.anchor[1] - label.anchor[1])
                   for r in rows if r is not label]
        if shifts is None:
            shifts = offsets
        elif any(sum(dist(d, x) <= tolerance for d in offsets) != 1 for x in shifts):
            return
    if shifts and all(abs(dx) > right - left or abs(dy) > top - bottom for dx, dy in shifts):
        return selected, shifts


def verify_copies(primitives, panels, wires, offsets, tolerance):
    """All corners and cable segments must match once under the same shift per copy."""
    segments = []
    for p in primitives:
        if p["layer"] != panels[0].layer or p["entity_type"] not in {"LINE", "POLYLINE", "LWPOLYLINE"}:
            continue
        points = p["points"]
        if p["closed"] and points[-1] != points[0]:
            points = [*points, points[0]]
        for a, b in pairwise(points):
            segments.append(((a[0] + b[0]) / 2, a, b))
    segments.sort(key=lambda e: e[0])
    xs = [e[0] for e in segments]

    def translations(a, b, offset, radius):
        x = (a[0] + b[0]) / 2 + offset[0]
        for i in range(bisect_left(xs, x - radius), bisect_right(xs, x + radius)):
            _, u, v = segments[i]
            for start, end in ((u, v), (v, u)):
                delta = (start[0] - a[0], start[1] - a[1])
                if (dist(delta, offset) <= radius
                        and dist((end[0] - b[0], end[1] - b[1]), delta) <= tolerance):
                    yield delta

    cables = [(a, b) for w in wires for f in w.fragments for a, b in pairwise(f.points)]
    outlines = [edge for p in panels for edge in pairwise(p.outline.exterior.coords)]
    # A different text justification can shift every caption by one line.
    seed = max(cables, key=lambda pair: dist(*pair))
    height = max(w.label.height for w in wires)
    copies = []
    for offset in offsets:
        matches = list(translations(*seed, offset, height * 1.1))
        if len(matches) != 1:
            return
        delta, = matches
        if any(len(list(translations(a, b, delta, tolerance))) != 1 for a, b in cables + outlines):
            return
        copies.append(dict(translation=delta, label_translation=offset, module_edges=len(outlines),
                           wire_segments=len(cables)))
    return copies
