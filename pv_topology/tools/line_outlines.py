"""Recognize paired PDF outline strokes before the short end caps are discarded."""
from typing import Any

from collections import defaultdict
from math import dist
import re

from shapely import LineString, MultiPoint, Point, STRtree, box


def structural_lines(drawings, matrix):
    """Identify the connected beam grid supported by column footprints on the original sheet."""
    columns, beams, braces = defaultdict(list), defaultdict(list), defaultdict(list)
    for mark in drawings:
        if not mark["layer"] or not mark["items"] or mark["type"] not in ("s", "fs"):
            continue
        layer = mark["layer"].upper()
        tokens = set(re.split(r"[^A-Z]+", layer))
        items = mark["items"]
        color = mark["color"]
        if "柱" in layer or tokens & {"COLU", "COLUMN"}:
            rect = mark["rect"]
            if (rect.width and rect.height and max(rect.width, rect.height) <= 3 * min(rect.width, rect.height)
                    and (items[0][0] in ("re", "qu") or (mark["type"] == "fs" and len(items) == 24))):
                columns[color].append(mark)
        if mark["type"] != "s" or any(op[0] != "l" for op in items):
            continue
        style = color, mark["width"]
        if len(items) == 1 and ("梁" in layer or tokens & {"BEAM", "GIRDER"}):
            beams[style].append(mark)
        elif (len(items) == 2 and items[0][2] == items[1][1]
              and layer in {"可见线", "VISIBLE", "BRACE", "支撑"}):
            braces[style].append(mark)

    for style, strokes in beams.items():
        color, width = style
        supports = columns[color]
        if len(supports) < 3:
            continue
        seats = STRtree([box(*c["rect"]) for c in supports])
        lines = [LineString(s["items"][0][1:]) for s in strokes]
        tree = STRtree(lines)
        neighbours: Any = defaultdict(set)
        contacts: Any = defaultdict(set)
        at_column = defaultdict(set)
        for i, line in enumerate(lines):
            ends = [Point(p) for p in line.coords]
            links = [set(tree.query(pt, predicate="dwithin", distance=width)) - {i} for pt in ends]
            columns_at = [seats.query(pt, predicate="dwithin", distance=width) for pt in ends]
            if any(not group and not cols.size for group, cols in zip(links, columns_at)):
                continue
            neighbours[i].update(*links)
            contacts[i].update(*columns_at)
            for column in contacts[i]:
                at_column[column].add(i)
        # Incident beams need not touch one another inside a column footprint.
        for i, linked in neighbours.items():
            for j in linked:
                if j in neighbours:
                    neighbours[j].add(i)
        remaining = set(neighbours)
        while remaining:
            group, stack = set(), [remaining.pop()]
            while stack:
                i = stack.pop()
                group.add(i)
                adjacent = neighbours[i].copy()
                for column in contacts[i]:
                    adjacent.update(at_column[column])
                adjacent.intersection_update(remaining)
                remaining.difference_update(adjacent)
                stack.extend(adjacent)
            hits = set().union(*(contacts[i] for i in group))
            if len(hits) < 3 or not MultiPoint([seats.geometries[i].centroid for i in hits]).convex_hull.area:
                continue
            proof = [supports[i]["seqno"] for i in sorted(hits)]
            for i in sorted(group):
                stroke = strokes[i]
                yield dict(kind="structural_beam", seqnos=[stroke["seqno"]],
                           bbox=list(stroke["rect"] * matrix), column_seqnos=proof)
            connected = []
            for brace in braces[style]:
                ends = [brace["items"][0][1], brace["items"][1][2]]
                if all(group.intersection(tree.query(Point(pt), predicate="dwithin", distance=width)) for pt in ends):
                    vector = tuple(b[j] - a[j] for _, a, b in brace["items"] for j in (0, 1))
                    connected.append((brace, vector))
            # A visible-line layer can also carry wires. Require a second, translated support.
            for brace, vector in connected:
                tolerance = .1 * max(map(abs, vector))
                peer = next((p for p, v in connected if p["layer"] == brace["layer"] and p["rect"] != brace["rect"]
                             and dist(v, vector) <= tolerance), None)
                if peer:
                    yield dict(kind="structural_brace", seqnos=[brace["seqno"]],
                               bbox=list(brace["rect"] * matrix), column_seqnos=proof, peer_seqno=peer["seqno"])


def _legend_swatches(drawings, matrix):
    samples = defaultdict(list)
    for path in drawings:
        if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] not in ("qu", "re"):
            continue
        rect = path["rect"] * matrix
        if path["color"] and len(set(path["color"])) > 1 and min(rect.width, rect.height) > path["width"]:
            samples[path["color"]].append(rect)
    # Compare the long and short axes so rotated legends use the same evidence.
    isolated = {color: rows[0] for color, rows in samples.items() if len(rows) == 1}
    for color, rect in isolated.items():
        axis = int(rect.height > rect.width)
        span = rect[axis + 2] - rect[axis]
        for peer in isolated.values():
            if (abs(rect[axis] - peer[axis]) <= .15 * span
                    and abs(rect[axis + 2] - peer[axis + 2]) <= .15 * span
                    and not rect.intersects(peer)
                    and abs(rect[1 - axis] - peer[1 - axis]) < 4 * span):
                yield color, rect
                break


def _closed_band(sides):
    widths = [width for _, width in sides]
    if min(widths) <= 0 or max(widths) > 1.3 * min(widths):
        return None
    x, y = zip(*(point for ends, _ in sides for point in ends))
    a, b, c, d = min(x), min(y), max(x), max(y)
    short, long = sorted((c - a, d - b))
    if short < 1.5 * max(widths) or long < 8 * short:
        return None
    corners = [(a, b), (a, d), (c, d), (c, b)]
    edges = set()
    for ends, _ in sides:
        vertices = []
        for point in ends:
            nearest = min(corners, key=lambda corner: dist(point, corner))
            if dist(point, nearest) > .25 * min(widths):
                return None
            vertices.append(corners.index(nearest))
        edges.add(frozenset(vertices))
    if edges == {frozenset((i, (i + 1) % 4)) for i in range(4)}:
        return [a, b, c, d]
    return None


def outlined_bands(drawings, matrix, strips):
    """Each side consists of two adjacent filled triangles, including the short caps."""
    import pymupdf

    samples = dict(_legend_swatches(drawings, matrix))
    if not samples:
        return
    segments = {seq: (fill, ends, width) for seq, fill, ends, width, _ in strips
                if fill and len(set(fill)) > 1}
    direct, variants = [], []
    next_seq = 0
    for start, (color, _, width) in segments.items():
        if start < next_seq:
            continue
        indices = range(start, start + 8, 2)
        if not all(i in segments and segments[i][0] == color for i in indices):
            continue
        sides = [(ends, width) for _, ends, width in (segments[i] for i in indices)]
        bounds = _closed_band(sides)
        if bounds:
            next_seq = start + 8
            rect = pymupdf.Rect(bounds) * matrix
            record = dict(seqnos=list(range(start, next_seq)), bbox=list(rect))
            if color in samples:
                direct.append((rect, width))
                yield dict(record, swatch_bbox=list(samples[color]))
            else:
                variants.append((rect, width, record))

    # An unlisted colour needs two separate, consecutive outlines on the same track.
    for rect, width, record in variants:
        axis = 0 if rect.width < rect.height else 1
        tolerance = .25 * width
        peers = [other for other, stroke in direct
                 if abs(width - stroke) <= tolerance and not rect.intersects(other)
                 and all(abs(rect[i] - other[i]) <= tolerance for i in (axis, axis + 2))]
        peers.sort(key=lambda peer: peer[1 - axis])
        for first, second in zip(peers, peers[1:]):
            gap = max(first[1 - axis] - rect[3 - axis], rect[1 - axis] - second[3 - axis])
            if (0 <= gap <= 3 * min(rect.width, rect.height)
                    and abs(first[3 - axis] - second[1 - axis]) <= tolerance):
                yield dict(record, aligned_outlines=[list(first), list(second)])
                break


def annotation_leader(paths, index):
    """A marked endpoint followed by a sloping underline and aligned outline glyphs."""
    line = paths[index]
    if (index < 4 or len(line["items"]) != 1 or line["items"][0][0] != "l"
            or not line["layer"] or line["rect"].width < 8 * line["width"]
            or not 0 < line["rect"].height < .15 * line["rect"].width):
        return False
    import pymupdf

    _, start, end = line["items"][0]
    a, b = pymupdf.Point(start), pymupdf.Point(end)
    dot = paths[index - 4:index]
    if not all(p["type"] == "fs" and p["layer"] == line["layer"] and p["fill"] == line["color"]
               and max(p["rect"].width, p["rect"].height) < 2 * line["width"]
               and a.distance_to(p["rect"]) < 5 * line["width"] for p in dot):
        return False
    previous = line["rect"].x0
    for count, path in enumerate(paths[index + 1:index + 17], 1):
        r = path["rect"]
        y = a.y + ((r.x0 + r.x1) / 2 - a.x) * (b.y - a.y) / (b.x - a.x)
        if (path["type"] != "f" or path["layer"] != line["layer"] or len(path["items"]) < 8
                or not previous <= r.x0 < r.x1 <= line["rect"].x1 or abs(y - r.y1) > .3 * r.height):
            break
        previous = r.x1
        if count >= 4 and previous - line["rect"].x0 > .7 * line["rect"].width:
            return True
    return False
