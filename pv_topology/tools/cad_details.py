"""Separate CAD construction grids and exploded copies by their original vertices."""

from typing import Any
from collections import Counter, defaultdict
from math import dist
from unicodedata import normalize

from shapely import Point, Polygon, STRtree, box

from pv_topology.extract.discovery import PV_LABEL


def _grid_symbols(layout, panels, short, long):
    """An overlaid rectangle spanning several panels with both midlines in its own style."""
    centers = STRtree([box(*r["bbox"]).centroid for r in panels])
    lines, frames = defaultdict(list), []
    for e in layout.query("LWPOLYLINE"):
        if e.dxf.layer != panels[0]["layer"] or e.has_arc:
            continue
        style = e.dxf.layer, e.dxf.color
        points = [tuple(p)[:2] for p in e.vertices_in_wcs()]
        if len(points) == 2 and not e.closed:
            lines[style].append((e.dxf.handle, points))
        elif len(points) == 4 and e.closed and Polygon(points).area > short * long * 4:
            frames.append((style, e.dxf.handle, points))
    found = defaultdict(list)
    for style, handle, corners in frames:
        polygon = Polygon(corners)
        if len(centers.query(polygon, predicate="contains")) < 4:
            continue
        mids = [((x + u) / 2, (y + v) / 2) for (x, y), (u, v) in zip(corners, corners[1:] + corners[:1])]
        eps = min(dist(a, b) for a, b in zip(corners, corners[1:] + corners[:1])) * .01
        axes = []
        for i in (0, 1):
            matches = [h for h, ends in lines[style]
                       if any(dist(mids[i], p) <= eps and dist(mids[i+2], q) <= eps
                              for p, q in (ends, ends[::-1]))]
            if len(matches) == 1:
                axes.extend(matches)
        if len(set(axes)) == 2:
            shape = tuple(sorted(round(dist(a, b), 1) for a, b in zip(corners, corners[1:] + corners[:1])))
            found[style, shape].append(dict(kind="cad_grid", bbox=list(polygon.bounds), handles=[handle, *axes]))
    return [mark for group in found.values() if len(group) > 1 for mark in group]


def _exploded_copies(layout, panels, short, long, grids):
    layer = panels[0]["layer"]
    bounds = box(*(op(r["bbox"][i] for r in panels) for i, op in enumerate((min, min, max, max)))).buffer(long)
    labels = defaultdict(list)
    for e in layout.query("TEXT MTEXT"):
        text = normalize("NFKC", e.plain_text()).strip()
        if PV_LABEL.fullmatch(text):
            labels[text].append(tuple(e.dxf.insert)[:2])
    if len(labels) < 3:
        return
    offsets = []
    for points in labels.values():
        local = [p for p in points if bounds.covers(Point(p))]
        if len(local) != 1 or len(points) < 2:
            return
        offsets.append([(x - local[0][0], y - local[0][1]) for x, y in points if (x, y) != local[0]])
    step = short * 1e-5

    def edge(a, b, dx=0, dy=0):
        return tuple(sorted((round((x - dx) / step), round((y - dy) / step)) for x, y in (a, b)))

    lines: list[Any] = []
    source: Any = Counter()
    grid_axes = {h for mark in grids for h in mark["handles"][1:]}
    marks = {}
    for e in layout.query("LINE LWPOLYLINE"):
        if e.dxf.layer != layer:
            continue
        if e.dxftype() == "LINE":
            a, b = tuple(e.dxf.start)[:2], tuple(e.dxf.end)[:2]
            if not bounds.covers(Point(a)):
                lines.append((e.dxf.handle, a, b))
                continue
            points = [a, b]
        else:
            points = [tuple(p)[:2] for p in e.vertices_in_wcs()]
            if e.closed:
                points += points[:1]
        if points and all(bounds.covers(Point(p)) for p in points):
            source.update(edge(a, b) for a, b in zip(points, points[1:]))
            if e.dxf.handle in grid_axes:
                marks[edge(*points)] = e.dxf.handle
    for dx, dy in offsets[0]:
        if not all(sum(dist((dx, dy), p) <= step for p in opts) == 1 for opts in offsets):
            continue
        subset = [(h, edge(a, b, dx, dy)) for h, a, b in lines
                  if bounds.covers(Point(a[0] - dx, a[1] - dy)) and bounds.covers(Point(b[0] - dx, b[1] - dy))]
        observed = Counter(k for _, k in subset)
        absent = source - observed
        if (len(subset) >= 4 * len(panels) and not observed - source
                and all(k in marks and count == 1 for k, count in absent.items())):
            yield dict(kind="cad_exploded_copy", handles=[h for h, _ in subset], modules=len(panels),
                       missing_grid_axes=sorted(marks[k] for k in absent),
                       labels=len(labels), translation=[dx, dy],
                       bbox=[v + d for v, d in zip(bounds.bounds, (dx, dy, dx, dy))])


def detail_marks(layout, rectangles):
    sizes = Counter((r["layer"], r["short"], r["long"]) for r in rectangles)
    if not sizes:
        return []
    (layer, short, long), count = sizes.most_common(1)[0]
    if short <= 0 or short == long or count < 4:
        return []
    panels = [r for r in rectangles if (r["layer"], r["short"], r["long"]) == (layer, short, long)]
    grids = _grid_symbols(layout, panels, short, long)
    return [*grids, *_exploded_copies(layout, panels, short, long, grids)]
