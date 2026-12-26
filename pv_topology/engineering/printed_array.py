"""Unsigned PDF arrays with outlined string counts and hatched inverter symbols."""
from collections import defaultdict
from math import dist

from shapely import LineString, Point, STRtree, box

from pv_topology.extract.pdf.inverter_symbols import inverter_symbols
from . import geometry, wiring, wiring_geometry
from .array_membership import counted_array


def _grid(paths, expected):
    by_style: dict[tuple, dict[wiring.Rect, None]] = defaultdict(dict)
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] != "qu":
            continue
        x, y, r, b = path["bbox_pt"]
        if {tuple(v) for v in path["items"][0][1:]} == {(x, y), (x, b), (r, y), (r, b)}:
            by_style[wiring._style(path)][x, y, r, b] = None
    grids = []
    for outlines in by_style.values():
        if len(outlines) < expected:
            continue
        widths, heights = zip(*[(r - x, b - y) for x, y, r, b in outlines])
        if 0 < max(widths) <= 1.05 * min(widths) and 0 < max(heights) <= 1.05 * min(heights):
            grids.append(list(outlines))
    if len(grids) == 1:
        return grids[0]


def _trace(record, labels, symbols, panels):
    captions = STRtree([box(*label.bbox) for label in labels])
    reach = max(map(wiring._label_threshold, labels))
    ink = {seq for s in symbols for seq in s["symbol_ref"]["seqnos"]}
    traced = {}
    other_pens = set()
    for wire in wiring._wire_components(wiring._wire_fragments(record, ink)):
        if wire.reason:
            if any(panels.intersections(path) for path in wire.polylines):
                return None
            continue
        hits = panels.intersections(wire.points)
        if not hits:
            continue
        # Roof lines can cross entire rows but neither end terminates in a module.
        start = panels.full_boxes[hits[0].panel_index].covers(Point(wire.points[0]))
        end = panels.full_boxes[hits[-1].panel_index].covers(Point(wire.points[-1]))
        if not start and not end:
            other_pens.add(wire.style)
            continue
        ids = list(dict.fromkeys(hit.panel_index for hit in hits))
        if not (start and end) or len(ids) < 2 or wire.points[0] == wire.points[-1]:
            return None
        line = LineString(wire.points)
        matches = []
        for i in captions.query(line, predicate="dwithin", distance=reach):
            caption = captions.geometries[i]
            if caption.centroid.distance(line) > wiring._label_threshold(labels[i]):
                continue
            overlap = sum(caption.intersection(panels.full_boxes[j]).area for j in ids)
            if overlap > .25 * caption.area:
                matches.append(labels[i])
        if len(matches) != 1 or matches[0].code in traced:
            return None
        label, = matches
        traced[label.code] = (label, wire, ids)
    pens = {wire.style for _, wire, _ in traced.values()}
    if len(traced) != len(labels) or len(pens) != 1 or pens & other_pens:
        return None
    # The ordinary fragment reader skips closed outlines. A same-pen return
    # stroke across the grid must still invalidate the isolated string proof.
    for path in record["paths"]:
        if (path["seqno"] in ink or path["type"] != "s" or len(path["items"]) < 2
                or wiring._style(path) not in pens):
            continue
        for points, _ in wiring._stroke_subpaths(path, include_closed=True):
            if dist(points[0], points[-1]) <= 1e-5 and panels.intersections(points):
                return None
    return traced.values()


def observe(record, labels):
    if (len(labels) < 2 or not all(label.count and label.source == "vector" for label in labels)
            or wiring._native_signs(record)
            or not any("组串平面图" in word["text"] for word in record["words"])):
        return None
    symbols = list(inverter_symbols(record["paths"]))
    # An unsuffixed prefix may identify a family only. Never choose the inverter here.
    if ({s["inverter_id"].partition("(")[0] for s in symbols}
            != {label.code.rpartition("-")[0].partition("(")[0] for label in labels}):
        return None
    grid = _grid(record["paths"], sum(label.count for label in labels))
    if not grid:
        return None
    panels = geometry.PanelIndex(grid)
    traced = _trace(record, labels, symbols, panels)
    if not traced:
        return None
    touched = {j for _, _, ids in traced for j in ids}
    outlines = [list(panels.full_boxes[j].exterior.coords) for j in sorted(touched)]
    routes, counts = [], {}
    for label, wire, ids in traced:
        count = label.count
        members = [grid[j] for j in ids]
        if len(ids) < count:
            # A printed excess cannot add untouched modules or justify moving the line.
            analysis = wiring_geometry.analyze_route(wire.points, members)
            if (analysis["ambiguous"] or analysis["grazing"]
                    or [p["panel_index"] for p in analysis["passages"]] != list(range(len(ids)))
                    or not all(len(t["panels"]) == len(ids) for t in analysis["interpretations"])):
                return None
            count = len(ids)
        counts[label.code.upper()] = count
        routes.append(wiring.Route(
            code=label.code, label_bbox=label.bbox,
            bbox=wiring._union_rects([label.bbox, wiring._path_bbox(wire.points), *members]),
            panels=members, directed=False, seqnos=wire.seqnos, polyline=wire.points,
            evidence=dict(label_text=label.text, printed_count=label.count),
        ))
    resolved = counted_array(routes, outlines, counts)
    if resolved:
        return wiring.WiringObservation(resolved, [])
