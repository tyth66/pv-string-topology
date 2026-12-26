"""Reassemble dimension-checked rectangles from same-stroke PDF boundary segments."""
from typing import Any

from bisect import bisect_left
from collections import defaultdict
from itertools import pairwise


def rectangle_outlines(paths, bounds, size_bands=None, *, strokes=()):
    horizontal: Any = defaultdict(lambda: defaultdict(set))
    vertical: Any = defaultdict(lambda: defaultdict(set))
    min_x, min_y, max_x, max_y = bounds
    for path in paths:
        if path["type"] != "s" or path["stroke"] is None:
            continue
        if strokes and not any(len(path["stroke"]) == len(stroke)
                               and all(abs(a - b) <= .002 for a, b in zip(path["stroke"], stroke))
                               for stroke in strokes):
            continue
        color = path.get("layer"), tuple(round(v, 3) for v in path["stroke"])
        seq = path["seqno"]
        for item in path["items"]:
            if item[0] == "l":
                segments = [(item[1], item[2])]
            elif item[0] == "qu":
                segments = list(pairwise((*item[1:], item[1])))
            else:
                continue
            for (x0, y0), (x1, y1) in segments:
                # Endpoints sharing a coordinate rounded to 0.01 pt must
                # already lie within one rounding interval on that axis.
                if abs(x0 - x1) > .01 and abs(y0 - y1) > .01:
                    continue
                x, y = round(x0, 2), round(y0, 2)
                u = x if x0 == x1 else round(x1, 2)
                v = y if y0 == y1 else round(y1, 2)
                if not (min_x <= x <= max_x and min_x <= u <= max_x
                        and min_y <= y <= max_y and min_y <= v <= max_y):
                    continue
                if y == v and x != u:
                    horizontal[color, min(x, u), max(x, u)][y].add(seq)
                if x == u and y != v:
                    vertical[color, x][min(y, v), max(y, v)].add(seq)

    vertical_index = {key: sorted(spans.items()) for key, spans in vertical.items()}
    rectangles = defaultdict(set)
    for (color, x0, x1), levels in horizontal.items():
        for y0, y1 in pairwise(sorted(levels)):
            short, long = sorted((x1 - x0, y1 - y0))
            if size_bands is not None and not (size_bands[0][0] <= short <= size_bands[0][1]
                                               and size_bands[1][0] <= long <= size_bands[1][1]):
                continue
            left = covering_edges(vertical_index.get((color, x0), ()), y0, y1)
            if not left:
                continue
            right = covering_edges(vertical_index.get((color, x1), ()), y0, y1)
            if right:
                rectangles[x0, y0, x1, y1].update(levels[y0] | levels[y1] | left | right)
    return [(bounds, sorted(refs)) for bounds, refs in sorted(rectangles.items())]


def covering_edges(spans, low, high):
    reached = low
    support = set()
    start = bisect_left(spans, low, key=lambda item: item[0][0])
    for i in range(start, len(spans)):
        (a, b), seqs = spans[i]
        if a > reached:
            break
        if reached < b <= high:
            reached = b
            support.update(seqs)
    return support if reached == high else set()


def rectangle_locators(page):
    """A single set of drawing sequences may outline several adjacent rectangles."""
    for bounds, seqnos in rectangle_outlines(page["paths"], page["display_bbox_pt"]):
        yield dict(seqnos=seqnos, bbox=list(bounds))
