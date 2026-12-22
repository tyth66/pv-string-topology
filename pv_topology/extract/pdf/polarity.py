"""Recognize endpoint circles carrying native vector plus/minus bars in PDF paths."""
from typing import Any

from collections import defaultdict
import math

from shapely import minimum_bounding_circle
from shapely.geometry import MultiPoint, Point, Polygon, box
from shapely.ops import unary_union
from shapely.strtree import STRtree


def _flatten(path):
    subpaths: list[Any] = []
    current: list[Any] = []
    for item in path["items"]:
        op = item[0]
        if op == "l":
            points = [tuple(item[1]), tuple(item[2])]
        elif op == "c":
            p0, p1, p2, p3 = (tuple(point) for point in item[1:5])
            points = [p0]
            for step in range(1, 9):
                t = step / 8
                u = 1 - t
                points.append((
                    u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
                    u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1],
                ))
        elif op == "qu":
            corners = [tuple(point) for point in item[1:5]]
            corners.append(corners[0])
            if current:
                subpaths.append(current)
                current = []
            subpaths.append(corners)
            continue
        elif op == "re":
            x0, y0, x1, y1 = item[1]
            corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
            if current:
                subpaths.append(current)
                current = []
            subpaths.append(corners)
            continue
        else:
            return None
        if current and math.dist(current[-1], points[0]) <= 1e-3:
            current.extend(points[1:])
        else:
            if current:
                subpaths.append(current)
            current = points
    if current:
        if path.get("close_path") and math.dist(current[-1], current[0]) > 1e-6:
            current.append(current[0])
        subpaths.append(current)
    return subpaths


def _circle(path, scope):
    if path["type"] != "s" or path.get("fill") is not None or not path.get("stroke"):
        return None
    subpaths = _flatten(path)
    if not subpaths or len(subpaths) != 1:
        return None
    points = subpaths[0]
    if len(points) < 5:
        return None
    ring = Polygon(points)
    if not ring.is_valid or ring.area <= 0:
        return None
    x0, y0, x1, y1 = ring.bounds
    width, height = x1 - x0, y1 - y0
    if min(width, height) <= 0 or max(width, height) / min(width, height) > 1.15:
        return None
    if math.dist(points[0], points[-1]) > max(1e-4, 0.01 * max(width, height)):
        return None
    if ring.area / ring.convex_hull.area < 0.95:
        return None
    center = minimum_bounding_circle(MultiPoint(points)).centroid.coords[0]
    radii = [math.dist(center, point) for point in points]
    radius = max(radii)
    if radius <= 0 or (radius - min(radii)) / radius > 0.12:
        return None
    if ring.area / (math.pi * radius * radius) < 0.8:
        return None
    if scope is not None and not (scope.covers(Point(center)) or ring.intersects(scope)):
        return None
    return {"center": center, "radius": radius, "seqnos": [path["seqno"]]}


def _filled_polygon(path):
    if path.get("fill") is None or path["type"] not in ("f", "fs"):
        return None
    subpaths = _flatten(path)
    if not subpaths or len(subpaths) != 1 or len(subpaths[0]) < 3:
        return None
    polygon = Polygon(subpaths[0])
    if not polygon.is_valid or polygon.area <= 0:
        return None
    return polygon


def _bbox_iou(first, second):
    x0, y0, x1, y1 = first
    a, b, c, d = second
    overlap = max(0.0, min(x1, c) - max(x0, a)) * max(0.0, min(y1, d) - max(y0, b))
    union = (x1 - x0) * (y1 - y0) + (c - a) * (d - b) - overlap
    return overlap / union if union > 0 else 0


def _bars(pieces, center, radius):
    clusters: list[Any] = []
    for seqno, polygon in pieces:
        bounds = polygon.bounds
        for cluster in clusters:
            if _bbox_iou(cluster["bounds"], bounds) >= 0.9:
                cluster["pieces"].append((seqno, polygon))
                break
        else:
            clusters.append({"bounds": bounds, "pieces": [(seqno, polygon)]})
    bars = []
    for cluster in clusters:
        union = unary_union([polygon for _, polygon in cluster["pieces"]])
        if union.geom_type != "Polygon":
            continue
        rectangle = union.minimum_rotated_rectangle
        if rectangle.geom_type != "Polygon" or rectangle.area <= 0:
            continue
        corners = list(rectangle.exterior.coords)[:-1]
        if len(corners) != 4:
            continue
        sides = [math.dist(corners[i], corners[(i + 1) % 4]) for i in range(4)]
        thickness, length = min(sides), max(sides)
        if thickness <= 0 or length / thickness < 3 or union.area / rectangle.area < 0.85:
            continue
        if not 1.5 <= length / radius <= 2.5 or thickness / radius > 0.5:
            continue
        if any(math.dist(center, point) > 1.35 * radius for point in union.exterior.coords):
            continue
        bar_center = rectangle.centroid.coords[0]
        if math.dist(bar_center, center) > 0.25 * radius:
            continue
        long_index = max(range(4), key=sides.__getitem__)
        start, end = corners[long_index], corners[(long_index + 1) % 4]
        angle = math.degrees(math.atan2(end[1] - start[1], end[0] - start[0])) % 180
        if min(angle, 180 - angle) <= 15:
            orientation = "horizontal"
        elif abs(angle - 90) <= 15:
            orientation = "vertical"
        else:
            orientation = "other"
        bars.append({"seqnos": sorted(seqno for seqno, _ in cluster["pieces"]), "center": bar_center,
                     "length": length, "thickness": thickness, "angle": angle, "orientation": orientation})
    merged: list[Any] = []
    for bar in bars:
        duplicate = next((kept for kept in merged
                          if math.dist(bar["center"], kept["center"]) <= 0.08 * radius
                          and abs(bar["length"] - kept["length"]) <= 0.15 * radius
                          and abs(bar["thickness"] - kept["thickness"]) <= 0.08 * radius
                          and min(abs(bar["angle"] - kept["angle"]),
                                  180 - abs(bar["angle"] - kept["angle"])) <= 3), None)
        if duplicate is None:
            merged.append(bar)
        else:
            duplicate["seqnos"] = sorted(set(duplicate["seqnos"]) | set(bar["seqnos"]))
    if len(merged) == 1 and merged[0]["orientation"] == "horizontal":
        symbol = "-"
    elif len(merged) == 2 and sorted(bar["orientation"] for bar in merged) == ["horizontal", "vertical"]:
        symbol = "+"
    else:
        symbol = None
    return symbol, merged


def _circles(paths, bounds):
    scope = box(*bounds)
    circles = []
    for path in paths:
        circle = _circle(path, scope)
        if circle is not None:
            circles.append(circle)
    if not circles:
        return []
    circles.sort(key=lambda item: item["seqnos"][0])
    groups: list[Any] = []
    for circle in circles:
        for group in groups:
            tolerance = 0.05 * min(circle["radius"], group["radius"])
            if (math.dist(circle["center"], group["center"]) <= tolerance
                    and abs(circle["radius"] - group["radius"]) <= tolerance):
                group["seqnos"].extend(circle["seqnos"])
                break
        else:
            groups.append({**circle, "seqnos": list(circle["seqnos"]), "pieces": []})
    max_radius = max(group["radius"] for group in groups)
    candidates = [(path, box(*path["bbox_pt"])) for path in paths
                  if path.get("fill") is not None and path["type"] in ("f", "fs")
                  and max(path["bbox_pt"][2] - path["bbox_pt"][0],
                          path["bbox_pt"][3] - path["bbox_pt"][1]) <= 2.7 * max_radius]
    index = STRtree([candidate_box for _, candidate_box in candidates])
    polygons = {}
    for group in groups:
        cx, cy = group["center"]
        limit = 1.35 * group["radius"]
        scope = box(cx - limit, cy - limit, cx + limit, cy + limit)
        for candidate_index in index.query(scope, predicate="intersects"):
            candidate_index = int(candidate_index)
            path, candidate_box = candidates[candidate_index]
            if not scope.covers(candidate_box):
                continue
            if candidate_index not in polygons:
                polygons[candidate_index] = _filled_polygon(path)
            polygon = polygons[candidate_index]
            if polygon is not None and all(math.dist(group["center"], point) <= limit
                                           for point in polygon.exterior.coords):
                group["pieces"].append((path["seqno"], polygon))
    for group in groups:
        group["seqnos"].sort()
        group["symbol"], group["bars"] = _bars(group.pop("pieces"), group["center"], group["radius"])
    return groups


def _endpoint_hits(points, at_start, circles):
    endpoint = points[0] if at_start else points[-1]
    adjacent = points[1:] if at_start else reversed(points[:-1])
    neighbor = next((point for point in adjacent if math.dist(point, endpoint) > 1e-6), None)
    if neighbor is None:
        return None
    hits = [index for index, circle in enumerate(circles)
            if math.dist(endpoint, circle["center"]) <= 0.8 * circle["radius"]]
    return endpoint, neighbor, hits


def _end_record(sign, endpoint, circle):
    return {
        "polarity": sign,
        "endpoint_pt": [round(endpoint[0], 4), round(endpoint[1], 4)],
        "center_pt": [round(circle["center"][0], 4), round(circle["center"][1], 4)],
        "radius_pt": round(circle["radius"], 4),
        "circle_seqnos": sorted(circle["seqnos"]),
        "bar_seqnos": sorted({seqno for bar in circle["bars"] for seqno in bar["seqnos"]}),
    }


def annotate_polarity(routes, paths, *, page, region_id, bounds):
    """Normalize confirmed PDF routes to positive-to-negative with reproducible endpoint evidence."""
    circles = _circles(paths, bounds)
    if not circles:
        return
    endpoints: list[Any] = []
    owners: Any = defaultdict(set)
    for route_index, route in enumerate(routes):
        points = route.get("source_polyline_pt")
        if not points or len(points) < 2:
            endpoints.append(None)
            continue
        start = _endpoint_hits(points, True, circles)
        end = _endpoint_hits(points, False, circles)
        endpoints.append((start, end))
        for hits in (start, end):
            if hits is not None:
                for circle_index in hits[2]:
                    owners[circle_index].add(route_index)
    for route_index, route in enumerate(routes):
        if route.get("ambiguous_crossings") or not route.get("ordered_module_ids") or endpoints[route_index] is None:
            continue
        start, end = endpoints[route_index]
        if start is None or end is None:
            continue
        start_point, start_neighbor, start_hits = start
        end_point, end_neighbor, end_hits = end
        if len(start_hits) != 1 or len(end_hits) != 1:
            continue
        start_circle_index, end_circle_index = start_hits[0], end_hits[0]
        if (start_circle_index == end_circle_index
                or owners[start_circle_index] != {route_index} or owners[end_circle_index] != {route_index}):
            continue
        start_circle, end_circle = circles[start_circle_index], circles[end_circle_index]
        if (start_circle["symbol"] is None or end_circle["symbol"] is None
                or math.dist(start_neighbor, start_circle["center"]) <= 1.05 * start_circle["radius"]
                or math.dist(end_neighbor, end_circle["center"]) <= 1.05 * end_circle["radius"]
                or {start_circle["symbol"], end_circle["symbol"]} != {"+", "-"}):
            continue
        points = route["source_polyline_pt"]
        ordered = route["ordered_module_ids"]
        reverse = start_circle["symbol"] == "-"
        if reverse:
            route["ordered_module_ids"] = list(reversed(ordered))
            route["source_polyline_pt"] = list(reversed(points))
            if "source_polyline_xy" in route:
                route["source_polyline_xy"] = list(reversed(route["source_polyline_xy"]))
            positive = (end_point, end_circle)
            negative = (start_point, start_circle)
        else:
            positive = (start_point, start_circle)
            negative = (end_point, end_circle)
        route["direction_basis"] = "verified_polarity"
        route["direction_evidence"] = {
            "basis": "PDF endpoint circles with centered straight bars",
            "page": page,
            "region_id": region_id,
            "coordinate_frame": "pdf_display_pt",
            "source_direction": "negative_to_positive" if reverse else "positive_to_negative",
            "ordered_direction": "positive_to_negative",
            "ends": [_end_record("+", *positive), _end_record("-", *negative)],
        }
