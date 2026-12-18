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
