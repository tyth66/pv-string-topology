"""Identify non-wiring PDF passages from the source marks around each outline."""
from typing import Any

from functools import cache

from shapely import STRtree, box

from pv_topology.extract.pdf.linework import ribbon_axes


def _cell_marks(bounds, marks):
    """Return local explanations with the original PDF sequence numbers that prove them."""
    x, y, u, v = bounds
    w, h = u - x, v - y
    short = min(w, h)
    ratio = max(w, h) / short
    frames: list[Any] = []
    hatch: Any = {True: [], False: []}
    bars: list[Any] = []
    dividers, glyphs, stroked, rules = [], [], [], []
    lips, posts, holes = [], [], []
    for mark in marks:
        a, b, c, d = mark["bbox_pt"]
        seq, items = mark["seqno"], mark["items"]
        dx, dy = c - a, d - b
        inside = x - 0.01 <= a and c <= u + 0.01 and y - 0.01 <= b and d <= v + 0.01
        if mark["type"] == "f" and inside and len(items) >= 8 and dx < 0.6 * w and dy < 0.65 * h:
            glyphs.append(seq)
        if mark["type"] == "fs" and inside and len(items) == 6 and dx * dy >= 0.8 * w * h and ratio >= 4:
            if ribbon_axes(items):
                bars.append(seq)
        if mark["type"] != "s":
            continue
        if inside and h >= 3 * w and len(items) >= 8 and 0 < dx < .3 * w and 0 < dy < .3 * w:
            stroked.append(mark)
        if items[0][0] in ("qu", "re") and len(items) == 1:
            offsets = (a - x, b - y, u - c, v - d)
            if max(map(abs, offsets)) <= 0.01:
                frames.append((seq, False))
            elif max(map(abs, offsets)) <= 0.1 * short and (
                min(offsets) > 0.01 * short or max(offsets) < -0.01 * short
            ):
                frames.append((seq, True))
        if items[0][0] == "c" and len(items) == 4 and inside and abs(dx - dy) <= 0.05 * short:
            if 0.3 * w < (a + c) / 2 - x < 0.7 * w and 0.05 * short < dx < 0.45 * short:
                holes.append((seq, ((b + d) / 2 - y) / h))
        if items[0][0] != "l":
            continue
        if len(items) == 3 and abs(b - y) < 0.01 and abs(d - v) < 0.01 and a < x and u < c:
            lips.append(seq)
        if len(items) != 1:
            continue
        if dx == 0 and abs(a - (x + u) / 2) < 0.05 * w and b < y - h and d > v + h:
            posts.append(seq)
        if not inside:
            continue
        if dy == 0 and dx >= 0.95 * w:
            if y + 0.05 * h < b < v - 0.05 * h:
                dividers.append(mark)
            if abs(a - x) <= .01 and abs(c - u) <= .01 and y + .01 < b < v - .01:
                rules.append(mark)
        if 0 < 0.8 * dx <= dy <= 1.2 * dx:
            _, p, q = items[0]
            hatch[(p[0] - q[0]) * (p[1] - q[1]) > 0].append(seq)
    result: dict[str, Any] = {}
    if ratio >= 3 and min(map(len, hatch.values())) >= 12 and {nested for _, nested in frames} == {True, False}:
        result["hatched_strip"] = [s for s, _ in frames] + [hatch[True][0], hatch[False][0]]
    if bars:
        result["solid_bar"] = bars
    if dividers:
        result["rules"] = dividers, glyphs
    if stroked and len(rules) >= 4:
        result["stroked_grid"] = rules, stroked
    if ratio < 1.2 and frames and lips and posts:
        result["support_bracket"] = [frames[0][0], lips[0], posts[0]]
    if sum(t < 0.3 for _, t in holes) >= 2 and sum(t > 0.7 for _, t in holes) >= 2:
        result["bolted_plate"] = [s for s, _ in holes]
    return result


def _crosshair(bounds, marks, layers, short):
    x, y, u, v = bounds
    if (x == u) == (y == v):
        return
    size = max(u - x, v - y)
    if size > 1.1 * short:
        return
    cx, cy = (x + u) / 2, (y + v) / 2
    for mark in marks:
        if (mark["type"] != "s" or len(mark["items"]) != 2
                or not all(item[0] == "l" for item in mark["items"])):
            continue
        arms = [(*map(min, zip(a, b)), *map(max, zip(a, b))) for _, a, b in mark["items"]]
        if tuple(bounds) not in arms:
            continue
        arms.remove(tuple(bounds))
        a, b, c, d = arms[0]
        if ((x == u and b != d) or (y == v and a != c)
                or abs(max(c - a, d - b) - size) > .12 * size
                or max(abs((a+c)/2 - cx), abs((b+d)/2 - cy)) > .05 * size):
            continue
        for dot in marks:
            if (dot["type"] != "s" or dot["stroke"] != mark["stroke"] or len(dot["items"]) < 24
                    or layers[dot["seqno"]] != layers[mark["seqno"]]):
                continue
            a, b, c, d = dot["bbox_pt"]
            if (.2 * size <= min(c-a, d-b) <= max(c-a, d-b) <= .6 * size
                    and max(abs((a+c)/2 - cx), abs((b+d)/2 - cy)) <= .08 * size):
                return [mark["seqno"], dot["seqno"]]


def _grounded_protection(bounds, row, nearby):
    """Two inline symbols with a diagonal stroke and a three-bar earth at the wire end."""
    x, _, u, end = bounds
    if len(row) != 2 or x != u:
        return
    left, top, right, bottom = max(row, key=lambda b: b[3])
    width = right - left
    if not (0 < end - bottom <= 2 * width and abs(x - (left + right) / 2) < .05 * width):
        return
    bars = []
    slash = []
    for mark in nearby((left, top, right, end + width)):
        if mark["type"] != "s" or len(mark["items"]) != 1 or mark["items"][0][0] != "l":
            continue
        a, b, c, d = mark["bbox_pt"]
        if b == d and b >= end and abs(x - (a + c) / 2) < .05 * width:
            bars.append((b, c - a, mark["seqno"]))
        if a < left and c > right and abs((b + d) - (top + bottom)) < width and .5 * width < d - b <= 3 * width:
            slash.append(mark["seqno"])
    if len(bars) != 3 or len(slash) != 1:
        return
    (y0, w0, p), (y1, w1, q), (y2, w2, r) = sorted(bars)
    if (y0 == end and y0 < y1 < y2 and abs(y2 + y0 - 2 * y1) < .05 * width
            and .8 * width < w0 < 1.5 * width and w0 > w1 > w2 > 0):
        return [*slash, p, q, r]


def _line_marks(bounds, marks, layers, short):
    x, y, u, v = bounds
    if evidence := _crosshair(bounds, marks, layers, short):
        return "crosshair", evidence
    for mark in marks:
        seq = mark["seqno"]
        layer = layers[seq].upper()
        if not layer or mark["type"] != "s":
            continue
        if max(abs(a - b) for a, b in zip(bounds, mark["bbox_pt"])) > 0.06:
            continue
        items = mark["items"]
        if ("安防" in layer or "SECURITY" in layer) and all(item[0] == "c" for item in items):
            for p in marks:
                if (
                    layers[p["seqno"]].upper() == layer
                    and p["type"] == "fs"
                    and len(p["items"]) >= 24
                    and max(abs(a - b) for a, b in zip(bounds, p["bbox_pt"])) <= mark["width_pt"]
                ):
                    return "equipment_symbol", [seq, p["seqno"]]
        if ("DIM" in layer or "标注" in layer) and (x == u or y == v):
            for p in marks:
                a, b, c, d = p["bbox_pt"]
                if (
                    layers[p["seqno"]].upper() == layer
                    and p["type"] == "fs"
                    and len(p["items"]) == 6
                    and a < u
                    and x < c
                    and b < v
                    and y < d
                    and 0 < 0.8 * (c - a) < d - b < 1.2 * (c - a)
                    and ribbon_axes(p["items"])
                ):
                    for rule in marks:
                        r, s, t, w = rule["bbox_pt"]
                        if (
                            layers[rule["seqno"]].upper() == layer
                            and rule["type"] == "s"
                            and (
                                (x == u and s == w and b < s < d and r <= x <= t)
                                or (y == v and r == t and a < r < c and s <= y <= w)
                            )
                        ):
                            return "dimension", [seq, p["seqno"], rule["seqno"]]


def _ruled_cells(bounds, cells, marks):
    """Require the passage to follow the same grid strokes as the text cells."""
    x, y, u, v = bounds
    if x != u and y != v:
        return
    rules = [cell["rules"] for cell in cells]
    colors = {p["stroke"] for lines, _ in rules for p in lines}
    if len(colors) != 1 or not any(len(text) >= 2 for _, text in rules):
        return
    ids = [p["seqno"] for lines, _ in rules for p in lines]
    ids.extend(seq for _, text in rules for seq in text[:2])
    if all(len({p["bbox_pt"][1] for p in lines}) >= 3 for lines, _ in rules):
        for p in marks:
            if (
                p["type"] == "s"
                and p["stroke"] in colors
                and len(p["items"]) == 1
                and max(abs(a - b) for a, b in zip(bounds, p["bbox_pt"])) < 0.01
            ):
                return "table_grid", ids + [p["seqno"]]
        if y == v and all(any(p["bbox_pt"][1] == y for p in lines) for lines, _ in rules):
            return "table_grid", ids
    if y == v and all(len(lines) == 1 and lines[0]["bbox_pt"][1] == y and len(text) >= 2 for lines, text in rules):
        return "caption_box", ids


def _stroked_grid(route, cells):
    """Require shared full-width row boundaries and small strokes inside distinct occupied rows."""
    bounds = route["bbox"]
    if bounds[1] != bounds[3]:
        return
    vertices = {round(x, 2) for x, _ in route["axis"]}
    if any(x not in vertices or u not in vertices for x, _, u, _ in route["outlines"]):
        return
    columns = [cell["stroked_grid"] for cell in cells]
    shared = set.intersection(*({p["bbox_pt"][1] for p in lines} for lines, _ in columns))
    if bounds[1] not in shared or len(shared) < 4:
        return
    levels = sorted(shared)
    ids, colors = [], set()
    for lines, marks in columns:
        occupied = {}
        for mark in marks:
            _, top, _, bottom = mark["bbox_pt"]
            for a, b in zip(levels, levels[1:]):
                if a < top < bottom < b:
                    occupied[a] = mark["seqno"]
                    break
        if len(occupied) < 2:
            return
        ids.extend(list(occupied.values())[:2])
        for mark in lines:
            if mark["bbox_pt"][1] in shared:
                colors.add(mark["stroke"])
                ids.append(mark["seqno"])
    if len(colors) == 1:
        return "table_grid", ids


def mark_auxiliary(routes, original, drawings, rail_pairs):
    """Annotate candidates without dropping paths or consulting extraction choices."""
    marks = original["paths"]
    if not routes or not marks:
        return

    def touching(row):
        return all(any(a[k + 2] == b[k] or b[k + 2] == a[k] for k in (0, 1)) for a, b in zip(row, row[1:]))

    candidates = []
    for route in routes:
        row = route["outlines"]
        x, y, u, v = row[0]
        if len(row) == 2 or max(u - x, v - y) >= 3 * min(u - x, v - y) or touching(row):
            candidates.append(route)
    if not candidates:
        return
    layers = {p["seqno"]: p["layer"] for p in drawings}
    index = STRtree(box(*zip(*(p["bbox_pt"] for p in marks))))

    def nearby(bounds, pad=0.01):
        x, y, u, v = bounds
        return [marks[i] for i in sorted(index.query(box(x - pad, y - pad, u + pad, v + pad)))]

    @cache
    def cell(bounds):
        x, y, u, v = bounds
        return _cell_marks(bounds, nearby(bounds, 0.1 * min(u - x, v - y)))

    # Mounting rails have paired clamps at the outer edge and at the shared seam.
    for (row, low, high), indices in rail_pairs.items():
        if len(row) != 2:
            continue
        axis = int(low[1] == low[3])
        along = 1 - axis
        length = low[along + 2] - low[along]
        clamps = []
        for line in (low, high):
            rail_marks = nearby(line)
            for station in (low[along], low[along] + length / 2):
                for mark in rail_marks:
                    b = mark["bbox_pt"]
                    if (
                        mark["items"][0][0] in ("qu", "re")
                        and b[axis] < line[axis] < b[axis + 2]
                        and b[along] < station < b[along + 2]
                        and b[axis + 2] - b[axis] < 0.2 * length
                        and b[along + 2] - b[along] < 0.1 * length
                    ):
                        clamps.append(mark["seqno"])
                        break
        if len(set(clamps)) == 4:
            for i in indices:
                routes[i]["auxiliary"] = dict(kind="clamped_rails", seqnos=sorted(set(clamps)))

    for route in candidates:
        if "auxiliary" in route:
            continue
        bounds = route["bbox"]
        marks_at_line = nearby(bounds, 0.1)
        row = route["outlines"]
        short = min(min(u - x, v - y) for x, y, u, v in row)
        if points := _grounded_protection(bounds, row, nearby):
            route["auxiliary"] = dict(kind="grounded_protection", seqnos=points)
            continue
        if proof := _line_marks(bounds, marks_at_line, layers, short):
            kind, seqnos = proof
            route["auxiliary"] = dict(kind=kind, seqnos=seqnos)
            continue
        cells = [cell(tuple(b)) for b in row]
        for kind in cells[0]:
            if not all(kind in c for c in cells):
                continue
            if kind == "stroked_grid":
                if not (proof := _stroked_grid(route, cells)):
                    continue
                kind, seqnos = proof
            elif kind == "rules":
                if not touching(row) or not (proof := _ruled_cells(bounds, cells, marks_at_line)):
                    continue
                kind, seqnos = proof
            else:
                seqnos = [s for c in cells for s in c[kind]]
            route["auxiliary"] = dict(kind=kind, seqnos=sorted(set(seqnos)))
            break


def auxiliary_locations(routes, matched, modules, labels, decision):
    """Only retire a location if every passage agrees and no module or label is implicated."""
    locations: dict[Any, Any] = {}
    module_short = min((min(u - x, v - y) for _, (x, y, u, v) in modules), default=0)
    for route, (sequence, bounds) in zip(routes, matched, strict=True):
        key = tuple(bounds)
        proof = route.get("auxiliary")
        kind = proof["kind"] if proof else None
        if not kind or any(sequence) or locations.get(key, kind) != kind or len(labels.query(box(*bounds))):
            locations[key] = None
            continue
        if decision != "reference" or modules:
            # A narrow construction strip on a wiring plan must differ from every measured module.
            if kind not in ("hatched_strip", "solid_bar") or any(
                min(u - x, v - y) >= 0.75 * module_short for x, y, u, v in route["outlines"]
            ):
                locations[key] = None
                continue
        locations[key] = kind
    return {key: kind for key, kind in locations.items() if kind}
