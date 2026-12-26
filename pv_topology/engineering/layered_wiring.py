"""Check counted PDF strings against native panel outlines and filled cable axes."""

from collections import defaultdict
from math import dist

from shapely import LineString, MultiPoint, box

from . import geometry, wiring


def _module_outlines(paths):
    outlines = {}
    overprints = defaultdict(list)
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1:
            continue
        op, *points = path["items"][0]
        if op not in {"qu", "re"}:
            continue
        bounds = tuple(round(v, 3) for v in path["bbox_pt"])
        if path.get("layer") != "组件":
            if path.get("width_pt"):
                overprints[bounds].append(path)
            continue
        polygon = box(*points[0]) if op == "re" else MultiPoint(points).convex_hull
        if polygon.geom_type != "Polygon" or len(polygon.exterior.coords) != 5:
            continue
        corners = list(polygon.exterior.coords)
        sizes = [dist(a, b) for a, b in zip(corners, corners[1:])]
        if min(sizes) * 3 < max(sizes):
            continue
        if bounds in outlines:
            return []
        outlines[bounds] = polygon

    # A shaft may be hatched over a cell left in the underlying layout.
    # Require a second outline on a different layer with dense interior strokes.
    for bounds in outlines.keys() & overprints.keys():
        x, y, u, v = bounds
        for border in overprints[bounds]:
            count = sum(
                p["type"] == "s" and p.get("layer") == border.get("layer")
                and len(p["items"]) == 1 and p["items"][0][0] == "l"
                and x - .1 <= p["bbox_pt"][0] and p["bbox_pt"][2] <= u + .1
                and y - .1 <= p["bbox_pt"][1] and p["bbox_pt"][3] <= v + .1
                for p in paths
            )
            if count >= 16:
                del outlines[bounds]
                break
    return list(outlines.values())


def observe(record, notes):
    """Require a complete, disjoint cover. Fall back to ordinary inspection on ambiguity."""
    if not notes:
        return None
    labels = [(label, label.count) for label in wiring._labels(record) if label.count]
    if not labels or len(labels) != sum(len(track["strings"]) for tracks in notes.values() for track in tracks):
        return None
    outlines = _module_outlines(record["paths"])
    if not outlines or len(outlines) != sum(count for _, count in labels):
        return None
    index = geometry.PanelIndex(outlines)
    paths = [p for p in record["paths"] if p["type"] == "fs" and not p.get("width_pt")]
    fragments = wiring._wire_fragments(dict(paths=paths, display_bbox_pt=record["display_bbox_pt"]), set())
    by_count = defaultdict(list)
    for wire in wiring._wire_components(fragments):
        points = wire.points
        if wire.reason:
            if wire.reason != "branch_or_jump" or len(wire.polylines) != 2:
                continue
            first, second = map(LineString, wire.polylines)
            if first.hausdorff_distance(second) > .1 or abs(first.length - second.length) > .1:
                continue
            points = wire.polylines[0]
        line = LineString(points)
        if not line.is_simple:
            continue
        sequence = index.ordered_panels(points)
        if not sequence.reason:
            by_count[len(sequence.hits)].append((line, wire.seqnos, sequence))

    routes = []
    claimed: set[int] = set()
    for label, count in labels:
        caption = box(*label.bbox)
        matches = [
            (line, seqnos, sequence) for line, seqnos, sequence in by_count[count]
            if caption.centroid.distance(line) <= label.strong_threshold
            and sum(caption.intersection(outlines[h.panel_index]).area for h in sequence.hits) > .4 * caption.area
        ]
        if len(matches) != 1:
            return None
        line, seqnos, sequence = matches[0]
        ids = [hit.panel_index for hit in sequence.hits]
        if claimed.intersection(ids):
            return None
        claimed.update(ids)
        routes.append(wiring.Route(
            code=label.code, label_bbox=label.bbox, bbox=wiring._union_rects([label.bbox, line.bounds, *sequence.panels]),
            panels=sequence.panels, directed=False, seqnos=seqnos, polyline=list(line.coords),
            evidence=dict(label_text=label.text, panel_outlines=[list(outlines[i].exterior.coords) for i in ids],
                          counted_array=dict(count=count, traversal=list(range(len(ids))),
                                             basis=["printed module count and unique complete panel layer cover"])),
        ))
    return wiring.WiringObservation(routes, [])
