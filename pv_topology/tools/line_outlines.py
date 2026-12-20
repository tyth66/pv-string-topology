"""Recognize paired PDF outline strokes before the short end caps are discarded."""

from collections import defaultdict
from math import dist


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


def hatched_symbols(drawings, matrix):
    """A repeated frame encloses a cross hatch, inset border and square opening."""
    frames = defaultdict(list)
    for index, path in enumerate(drawings):
        if path["type"] == "s" and len(path["items"]) == 1 and path["items"][0][0] in ("re", "qu"):
            frames[tuple(round(x, 2) for x in path["rect"])].append(index)
    for bounds, indices in frames.items():
        if len(indices) < 2:
            continue
        for start in indices:
            outer = drawings[start]["rect"]
            short = min(outer.width, outer.height)
            slopes = [0, 0]
            end = start + 1
            while end < len(drawings):
                path = drawings[end]
                if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] != "l":
                    break
                _, a, b = path["items"][0]
                dx, dy = b.x - a.x, b.y - a.y
                if path["rect"] in outer and .8 * abs(dx) <= abs(dy) <= 1.2 * abs(dx) and dx:
                    slopes[int(dx * dy > 0)] += 1
                end += 1
            if min(slopes) < 8 or end + 1 >= len(drawings):
                continue
            inset, opening = drawings[end:end + 2]
            inner, hole = inset["rect"], opening["rect"]
            if (inset["type"] == "s" and inset["items"][0][0] in ("qu", "re")
                    and inner in outer and all(0 < abs(a - b) < .05 * short for a, b in zip(inner, bounds))
                    and opening["type"] == "fs" and hole in inner
                    and .5 * short < hole.width < .9 * short and abs(hole.width - hole.height) < .05 * short):
                yield dict(seqnos=[*(drawings[i]["seqno"] for i in indices), inset["seqno"], opening["seqno"]],
                           bbox=list(outer * matrix), inset=list(inner * matrix))
                break


def annotation_leader(paths, index):
    """A marked endpoint followed by a sloping underline and aligned outline glyphs."""
    line = paths[index]
    if (index < 4 or len(line["items"]) != 1 or line["items"][0][0] != "l"
            or not line["layer"] or line["rect"].width < 8 * line["width"]
            or not 0 < line["rect"].height < .15 * line["rect"].width):
        return False
    _, a, b = line["items"][0]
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
