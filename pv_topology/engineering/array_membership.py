"""Resolve array membership using original cable passages and independent table counts."""
from collections import defaultdict
from dataclasses import replace

from shapely import LineString, Point, Polygon
from shapely.affinity import scale
from shapely.ops import substring

from .geometry import PanelIndex
from .route_registration import register_serpentine


def _opposite_crossing(segment, polygon):
    """A straight crossing of the middle half of two opposite module sides."""
    corners = list(polygon.exterior.coords)
    if len(corners) != 5 or len(segment.coords) != 2:
        return False
    sides = []
    for end in segment.coords:
        point = Point(end)
        for i, pair in enumerate(zip(corners, corners[1:])):
            edge = LineString(pair)
            if edge.distance(point) < 1e-6 and .25 <= edge.project(point, normalized=True) <= .75:
                sides.append(i)
    return len(sides) == 2 and abs(sides[0] - sides[1]) == 2


def _traversal(line, panels, hits, ids):
    """Keep a geometric traversal only if each module has one distinct passage.

    A diagonal return lead may cross a module a second time. Its central
    passage must be unambiguous, also when the polyline is read backwards.
    """
    entries = defaultdict(list)
    for hit in hits:
        entries[hit.panel_index].append(hit)
    visits = []
    for position, cell in enumerate(ids):
        passages = entries[cell]
        if len(passages) == 1:
            visit, = passages
        else:
            polygon = panels[cell]
            center = polygon.centroid
            pitch = 2 * center.distance(polygon.exterior)
            segments = [substring(line, hit.entry, hit.exit) for hit in passages]
            distances = [part.distance(center) for part in segments]
            closest, second = sorted(distances)[:2]
            if second < .25 * pitch:
                return None
            index = distances.index(closest)
            if closest > .05 * pitch:
                # A consistently off-centre run is distinct from a corner
                # shortcut only if it crosses both sides and the others miss the core.
                core = scale(polygon, 1/3, 1/3, origin="centroid")
                if (not _opposite_crossing(segments[index], polygon) or not segments[index].intersects(core)
                        or any(part.intersects(core) for i, part in enumerate(segments) if i != index)):
                    return None
            visit = passages[index]
        visits.append((visit, position))
    visits.sort(key=lambda row: row[0].order)
    if any(a.exit >= b.order or a.order >= b.entry for (a, _), (b, _) in zip(visits, visits[1:])):
        return None
    return [position for _, position in visits]


def _forced_owners(candidates, quotas):
    """Apply only forced assignments. If two assignments remain possible, certify neither."""
    owners = {}
    remaining = dict(quotas)
    pending = {cell: set(options) for cell, options in candidates.items()}
    while pending:
        available = defaultdict(set)
        forced = {}
        for cell, options in pending.items():
            options.intersection_update(remaining)
            if not options:
                return None
            if len(options) == 1:
                forced[cell] = next(iter(options))
            for option in options:
                available[option].add(cell)
        for route, required in remaining.items():
            if len(available[route]) < required:
                return None
            if len(available[route]) == required:
                for cell in available[route]:
                    if forced.setdefault(cell, route) != route:
                        return None
        if not forced:
            return None
        for cell, route in forced.items():
            if route not in remaining:
                return None
            remaining[route] -= 1
            if not remaining[route]:
                del remaining[route]
            owners[cell] = route
            del pending[cell]
    return owners if not remaining else None


def counted_array(routes, outlines, counts):
    """Keep an exact cover only for a whole independently observed array.

    Every assignment needs interior ink. Counts can disambiguate return bends
    and overlapping leads but cannot add a cell or choose between two covers.
    """
    if len(routes) < 2 or not outlines or any(not route.polyline or route.directed for route in routes):
        return None
    codes = [route.code.upper() for route in routes]
    if len(set(codes)) != len(codes) or not all(counts.get(code) for code in codes):
        return None
    quotas = {i: counts[code] for i, code in enumerate(codes)}
    if sum(quotas.values()) != len(outlines):
        return None
    panels = [Polygon(points) for points in outlines]
    index = PanelIndex(panels)
    options: dict[int, set[int]] = defaultdict(set)
    walks = []
    for i, route in enumerate(routes):
        points = route.polyline
        hits = index.intersections(points)
        fit = None
        if len({hit.panel_index for hit in hits}) < quotas[i]:
            fit = register_serpentine(points, panels, quotas[i])
            if fit is None:
                return None
            points = fit.points
            hits = index.intersections(points)
        for hit in hits:
            options[hit.panel_index].add(i)
        walks.append((hits, fit))
    if len(options) != len(outlines):
        return None
    owners = _forced_owners(options, quotas)
    if owners is None:
        return None
    resolved = []
    for i, (route, (hits, fit)) in enumerate(zip(routes, walks, strict=True)):
        selected = [hit for hit in hits if owners[hit.panel_index] == i]
        ids = list(dict.fromkeys(hit.panel_index for hit in selected))
        # Test penetration in each module's own frame, including rotated arrays.
        line = LineString(fit.points if fit else route.polyline)
        anchors = 0
        for j in ids:
            if not scale(panels[j], .9, .9, origin="centroid").intersects(line):
                return None
            if scale(panels[j], .5, .5, origin="centroid").intersects(line):
                anchors += 1
        if anchors < 2:
            return None
        proof = dict(count=quotas[i], array_modules=len(outlines), array_strings=len(routes),
                     repeated_passage=len(selected) != len(ids),
                     traversal=_traversal(line, panels, selected, ids))
        if fit:
            proof.update(original_polyline=route.polyline, offset=fit.offset, max_residual=fit.max_residual)
        evidence = dict(route.evidence, panel_outlines=[outlines[j] for j in ids], counted_array=proof)
        resolved.append(replace(route, polyline=fit.points if fit else route.polyline,
                                panels=[index.panels[j] for j in ids], evidence=evidence))
    return resolved
