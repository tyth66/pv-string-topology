"""Reconstructable route geometry, contacts, and competing panel interpretations."""

from __future__ import annotations

from dataclasses import dataclass
from math import hypot, isclose
from typing import Any, Mapping, Sequence

from shapely import get_parts
from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree


Point2 = tuple[float, float]
Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class SeriesGeometryVerdict:
    """Geometry-only decision handed to the original-fact verifier."""

    membership: str
    order: str | None
    reason: str | None
    interpretations: list[dict[str, Any]]
    evidence: dict[str, Any]


def _clean(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0 else rounded


def _rect(values: Sequence[float]) -> Rect:
    x0, y0, x1, y1 = (float(value) for value in values)
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _points(path: Sequence[Sequence[float]]) -> list[Point2]:
    values = [(float(point[0]), float(point[1])) for point in path]
    if len(values) < 2:
        raise ValueError("Expected a polyline with at least two points")
    return values


def _cumulative(points: Sequence[Point2]) -> list[float]:
    distances = [0.0]
    for left, right in zip(points, points[1:]):
        distances.append(distances[-1] + hypot(right[0] - left[0], right[1] - left[1]))
    return distances


def _point_at(points: Sequence[Point2], distances: Sequence[float], distance: float) -> Point2:
    if distance <= 0.0:
        return points[0]
    for index, (start, end) in enumerate(zip(points, points[1:])):
        low, high = distances[index], distances[index + 1]
        if distance <= high or index == len(points) - 2:
            span = high - low
            ratio = 0.0 if span <= 1e-12 else max(0.0, min(1.0, (distance - low) / span))
            return (
                start[0] + (end[0] - start[0]) * ratio,
                start[1] + (end[1] - start[1]) * ratio,
            )
    return points[-1]


def _merge(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if end - start <= 1e-9:
            continue
        if merged and start <= merged[-1][1] + 1e-7:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def _intervals(
    points: Sequence[Point2],
    distances: Sequence[float],
    shape_box: Any,
) -> list[tuple[float, float]]:
    intervals: list[tuple[float, float]] = []
    for index, (start, end) in enumerate(zip(points, points[1:])):
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = hypot(dx, dy)
        denominator = dx * dx + dy * dy
        if length <= 1e-12 or denominator <= 1e-18:
            continue
        overlap = LineString((start, end)).intersection(shape_box)
        for part in get_parts(overlap):
            if part.geom_type != "LineString" or part.length <= 1e-9:
                continue
            coordinates = list(part.coords)
            projections = [
                ((point[0] - start[0]) * dx + (point[1] - start[1]) * dy) / denominator
                for point in (coordinates[0], coordinates[-1])
            ]
            low, high = sorted(max(0.0, min(1.0, value)) for value in projections)
            if (high - low) * length <= 1e-9:
                continue
            intervals.append((distances[index] + low * length, distances[index] + high * length))
    return _merge(intervals)


def _side(point: Point2, rectangle: Rect, tolerance: float) -> str:
    x0, y0, x1, y1 = rectangle
    distances = {
        "left": abs(point[0] - x0),
        "right": abs(point[0] - x1),
        "top": abs(point[1] - y0),
        "bottom": abs(point[1] - y1),
    }
    side, distance = min(distances.items(), key=lambda item: (item[1], item[0]))
    return side if distance <= tolerance else "inside"


def _turns(points: Sequence[Point2], distances: Sequence[float], low: float, high: float, rectangle: Rect) -> int:
    x0, y0, x1, y1 = rectangle
    margin = max(1e-7, min(x1 - x0, y1 - y0) * 1e-5)
    count = 0
    for index in range(1, len(points) - 1):
        if not low + 1e-7 < distances[index] < high - 1e-7:
            continue
        point = points[index]
        if not (x0 + margin < point[0] < x1 - margin and y0 + margin < point[1] < y1 - margin):
            continue
        before, after = points[index - 1], points[index + 1]
        ax, ay = point[0] - before[0], point[1] - before[1]
        bx, by = after[0] - point[0], after[1] - point[1]
        lengths = hypot(ax, ay) * hypot(bx, by)
        if lengths > 1e-12 and abs(ax * by - ay * bx) / lengths > 0.2:
            count += 1
    return count


def _segment_bounds(
    points: Sequence[Point2],
    distances: Sequence[float],
    low: float,
    high: float,
) -> tuple[float, float, float, float]:
    samples = [_point_at(points, distances, low), _point_at(points, distances, high)]
    samples.extend(point for point, distance in zip(points, distances) if low < distance < high)
    return (
        min(point[0] for point in samples),
        min(point[1] for point in samples),
        max(point[0] for point in samples),
        max(point[1] for point in samples),
    )


def _passage_kind(
    entry_side: str,
    exit_side: str,
    x_ratio: float,
    y_ratio: float,
    turns: int,
) -> str:
    opposite = {entry_side, exit_side} in ({"left", "right"}, {"top", "bottom"})
    if opposite:
        ratio = x_ratio if {entry_side, exit_side} == {"left", "right"} else y_ratio
        return "through" if ratio >= 0.5 else "edge_turn"
    if entry_side == exit_side and entry_side not in {"inside", "corner"}:
        return "turn_out"
    if "inside" in {entry_side, exit_side}:
        outer = exit_side if entry_side == "inside" else entry_side
        ratio = x_ratio if outer in {"left", "right"} else y_ratio
        if outer in {"left", "right", "top", "bottom"} and (ratio >= 0.5 or isclose(ratio, 0.5, rel_tol=1e-11)):
            return "terminal_passage"
        return "partial_endpoint"
    return "edge_turn" if turns else "corner"


def _panel_frame(outline, points):
    """A rigid change of axes preserves path distances and the original entry/exit coordinates."""
    x0, y0 = outline.exterior.coords[0]
    x1, y1 = outline.exterior.coords[1]
    length = hypot(x1-x0, y1-y0)
    ux, uy = (x1-x0) / length, (y1-y0) / length

    def local(x, y):
        return ((x-x0)*ux + (y-y0)*uy, (y-y0)*ux - (x-x0)*uy)

    native = Polygon([local(x, y) for x, y in outline.exterior.coords])
    return [local(x, y) for x, y in points], native


def analyze_route(
    polyline: Sequence[Sequence[float]],
    panels: Sequence[Sequence[float]] | STRtree,
) -> dict[str, Any]:
    """Describe actual panel passages and keep competing complete membership sets."""
    points = _points(polyline)
    distances = _cumulative(points)
    line = LineString(points)
    tree = panels if isinstance(panels, STRtree) else STRtree([box(*_rect(panel)) for panel in panels])
    passages: list[dict[str, Any]] = []
    grazing: list[dict[str, Any]] = []
    for panel_index in sorted(int(index) for index in tree.query(line, predicate="intersects")):
        full_box = tree.geometries[panel_index]
        rectangle = _rect(full_box.bounds)
        x0, y0, x1, y1 = rectangle
        if x1 <= x0 or y1 <= y0:
            continue
        local, bounds = points, rectangle
        rectangular = True
        rotated = full_box.area < (x1-x0)*(y1-y0) * (1 - 1e-10)
        if rotated:
            local, native = _panel_frame(full_box, points)
            bounds = native.bounds
            x0, y0, x1, y1 = bounds
            rectangular = native.area >= (x1-x0)*(y1-y0) * (1 - 1e-8)
        margin = min(0.05, min(x1 - x0, y1 - y0) * 0.002)
        interior_box = (full_box.buffer(-margin, join_style="mitre") if rotated else
                        box(x0 + margin, y0 + margin, x1 - margin, y1 - margin))
        full_intervals = _intervals(points, distances, full_box)
        interior_intervals = _intervals(points, distances, interior_box)
        panel_passages: list[dict[str, Any]] = []
        for low, high in full_intervals:
            if not any(min(high, end) - max(low, start) > 1e-7 for start, end in interior_intervals):
                continue
            tolerance = max(1e-5, min(x1 - x0, y1 - y0) * 1e-4)
            entry_point = _point_at(points, distances, low)
            exit_point = _point_at(points, distances, high)
            entry_side = _side(_point_at(local, distances, low) if rotated else entry_point, bounds, tolerance)
            exit_side = _side(_point_at(local, distances, high) if rotated else exit_point, bounds, tolerance)
            left, top, right, bottom = _segment_bounds(local, distances, low, high)
            width, height = x1 - x0, y1 - y0
            turn_count = _turns(local, distances, low, high, bounds)
            x_ratio, y_ratio = (right - left) / width, (bottom - top) / height
            center_x, center_y = (x0 + x1) / 2, (y0 + y1) / 2
            if rotated:
                center_x, center_y = full_box.centroid.coords[0]
            panel_passages.append(
                {
                    "panel_index": panel_index,
                    "panel": list(rectangle),
                    "order": _clean((low + high) / 2),
                    "entry_distance": _clean(low),
                    "exit_distance": _clean(high),
                    "entry": [_clean(v) for v in entry_point],
                    "exit": [_clean(v) for v in exit_point],
                    "entry_side": entry_side,
                    "exit_side": exit_side,
                    "interior_length": _clean(high - low),
                    "span_ratio": _clean(max(x_ratio, y_ratio)),
                    "x_span_ratio": _clean(x_ratio),
                    "y_span_ratio": _clean(y_ratio),
                    "center_distance": _clean(line.distance(Point(center_x, center_y))),
                    "x_center_crossed": left <= center_x <= right,
                    "y_center_crossed": top <= center_y <= bottom,
                    "turns": turn_count,
                    "kind": (_passage_kind(entry_side, exit_side, x_ratio, y_ratio, turn_count)
                             if rectangular else "nonrectangular"),
                }
            )
        if panel_passages:
            if len(panel_passages) > 1:
                for passage in panel_passages:
                    passage["kind"] = "reentered"
            passages.extend(panel_passages)
            continue
        touch = line.intersection(full_box)
        if touch.is_empty:
            continue
        coordinates = []
        for part in get_parts(touch):
            if part.geom_type == "LineString":
                coordinates.extend(part.coords)
            elif part.geom_type == "Point":
                coordinates.append(part.coords[0])
        kind = "edge_overlap" if touch.length > 1e-7 else "point_touch"
        grazing.append(
            {
                "panel_index": panel_index,
                "panel": list(rectangle),
                "kind": kind,
                "points": [[_clean(point[0]), _clean(point[1])] for point in coordinates[:8]],
            }
        )

    passages.sort(key=lambda item: (item["order"], item["panel_index"]))
    interior = [item for item in passages]
    through = [item for item in passages if item["kind"] in {"through", "terminal_passage"}]
    interpretations = [
        {
            "id": "through_passage",
            "panels": [item["panel"] for item in through],
            "panel_indices": [item["panel_index"] for item in through],
            "basis": [
                "opposite boundary entry/exit, or a string terminal inside the panel",
                "at least half the panel span on that axis",
            ],
        },
        {
            "id": "interior_passage",
            "panels": [item["panel"] for item in interior],
            "panel_indices": [item["panel_index"] for item in interior],
            "basis": ["positive interior passage through the panel outline"],
        },
    ]
    return {
        "passages": passages,
        "grazing": grazing,
        "interpretations": interpretations,
        "ambiguous": interpretations[0]["panels"] != interpretations[1]["panels"],
        "center_distance_is_clue_only": True,
    }


def panel_contention(
    routes_panels: Sequence[Sequence[Sequence[float]]],
    route_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Return route pairs whose interior passages compete for the same panel."""
    if route_ids is not None and len(route_ids) != len(routes_panels):
        raise ValueError("route_ids must align with routes_panels")
    identifiers = [str(index) for index in range(len(routes_panels))]
    if route_ids is not None:
        identifiers = [str(value) for value in route_ids]
    keyed = [
        {(round(rect[0], 4), round(rect[1], 4), round(rect[2], 4), round(rect[3], 4)): _rect(rect) for rect in panels}
        for panels in routes_panels
    ]
    result: list[dict[str, Any]] = []
    for left in range(len(keyed)):
        for right in range(left + 1, len(keyed)):
            shared = sorted(keyed[left].keys() & keyed[right].keys())
            if shared:
                result.append(
                    {
                        "left": identifiers[left],
                        "right": identifiers[right],
                        "panels": [list(keyed[left][key]) for key in shared],
                    }
                )
    return result


def wire_relations(
    polylines: Mapping[str, Sequence[Sequence[float]]] | Sequence[Sequence[Sequence[float]]],
    *,
    groups: Sequence[str] | None = None,
    tolerance: float = 0.5,
) -> list[dict[str, Any]]:
    """Classify endpoint junctions, T contacts, overlaps, and non-junction crossings."""
    if isinstance(polylines, Mapping):
        identifiers = [str(key) for key in polylines]
        values = [polylines[key] for key in polylines]
    else:
        values = list(polylines)
        identifiers = [str(v) for v in groups] if groups is not None else [str(i) for i in range(len(values))]
    if len(identifiers) != len(values):
        raise ValueError("groups must align with polylines")
    if any(len(value) < 2 for value in values):
        return []
    paths = [_points(value) for value in values]
    lines = [LineString(path) for path in paths]
    tree = STRtree(lines)
    ends = [(path[0], path[-1]) for path in paths]
    unique: dict[tuple[str, str, str], dict[str, Any]] = {}
    for left, line in enumerate(lines):
        for raw_right in tree.query(line.buffer(max(tolerance, 1e-9)), predicate="intersects"):
            right = int(raw_right)
            if right <= left:
                continue
            a, b = identifiers[left], identifiers[right]
            other = lines[right]
            left_ends, right_ends = ends[left], ends[right]
            distance, nearest = min(
                ((hypot(x[0] - y[0], x[1] - y[1]), x) for x in left_ends for y in right_ends),
                key=lambda pair: pair[0],
            )
            # Keep the first original locator of each kind per pair of groups.
            # Overlap takes precedence over a coincident endpoint.
            overlap_seen = (a, b, "overlapping_wire") in unique
            if distance <= tolerance:
                if overlap_seen and (a, b, "endpoint_junction") in unique:
                    continue
            elif (a, b, "endpoint_on_interior") in unique and not line.intersects(other):
                continue
            intersection = line.intersection(other)
            if intersection.length > 1e-7:
                if overlap_seen:
                    continue
                kind = "overlapping_wire"
                point = intersection.centroid
            else:
                if distance <= tolerance:
                    kind, point = "endpoint_junction", Point(nearest)
                else:
                    for endpoint, target in ((left_ends[0], other), (left_ends[1], other),
                                             (right_ends[0], line), (right_ends[1], line)):
                        if target.distance(Point(endpoint)) <= tolerance:
                            kind, point = "endpoint_on_interior", Point(endpoint)
                            break
                    else:
                        if intersection.is_empty:
                            continue
                        kind, point = "crossing_no_junction", intersection.centroid
            key = (a, b, kind)
            if key not in unique:
                unique[key] = dict(left=a, right=b, kind=kind, point=[_clean(point.x), _clean(point.y)], same_group=a == b)
    return [unique[key] for key in sorted(unique)]


def _route_parts(
    parts: Sequence[tuple[str, Any, Sequence[str | None]]],
) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for unit_id, route, panel_ids in parts:
        panels = [_rect(panel) for panel in route.panels]
        ids = list(panel_ids)
        if len(ids) != len(panels):
            raise ValueError("panel_ids must align with route.panels")
        contours = route.evidence.get("panel_outlines")
        shapes = STRtree([Polygon(p) for p in contours]) if contours else panels
        analysis = analyze_route(route.polyline, shapes)
        # Only the original-page observer can supply the result of a forced array cover.
        # Recheck the passages here. An unsigned cover never supplies polarity.
        cover = route.evidence.get("counted_array")
        if cover and not route.directed and cover["count"] == len(panels):
            walk = list(dict.fromkeys(hit["panel_index"] for hit in analysis["passages"]))
            if walk == list(range(len(panels))):
                analysis["counted_array"] = cover
                analysis["interpretations"] = [dict(
                    id="counted_array", panels=panels, panel_indices=walk,
                    basis=["interior passages, complete array and independently observed per-string counts"],
                )]
        normalized.append(
            {
                "unit_id": str(unit_id),
                "route": route,
                "code": str(getattr(route, "code", "")),
                "seqnos": list(getattr(route, "seqnos", ())),
                "polyline": [[_clean(point[0]), _clean(point[1])] for point in route.polyline],
                "panels": panels,
                "panel_ids": ids,
                "analysis": analysis,
            }
        )
    return normalized


def _combined_interpretations(parts: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    options = []
    for part in parts:
        mapped = []
        for interpretation in part["analysis"]["interpretations"]:
            indices = interpretation["panel_indices"]
            mapped.append(
                {
                    "id": interpretation["id"],
                    "panels": [list(part["panels"][index]) for index in indices],
                    "panel_ids": [part["panel_ids"][index] for index in indices],
                    "basis": list(interpretation["basis"]),
                }
            )
        options.append(mapped)
    if not options:
        return []
    combined: list[dict[str, Any]] = []
    seen: set[tuple[Any, ...]] = set()
    # Each through set is a subset of its interior set. Comparing the two
    # extremes proves consensus without enumerating 2**len(parts) choices.
    for variants in options:
        if len(variants) == 1:
            variants.append(variants[0])
    for choice in zip(*options, strict=True):
        panels = [panel for item in choice for panel in item["panels"]]
        panel_ids = [panel_id for item in choice for panel_id in item["panel_ids"]]
        key = (tuple(tuple(panel) for panel in panels), tuple(panel_ids))
        if key in seen:
            continue
        seen.add(key)
        ordered = all(getattr(part["route"], "directed", False) for part in parts)
        combined.append(
            {
                "panels": panels,
                "panel_ids": panel_ids,
                "ordered_panel_ids": list(panel_ids) if ordered else None,
                "sources": [
                    {
                        "unit_id": part["unit_id"],
                        "code": part["code"],
                        "interpretation": item["id"],
                        "basis": item["basis"],
                    }
                    for part, item in zip(parts, choice)
                ],
            }
        )
    return combined


def verify_series_geometry(
    parts: Sequence[tuple[str, Any, Sequence[str | None]]],
    submitted_members: Sequence[str],
    submitted_order: Sequence[str] | None = None,
    *,
    competitors: Sequence[tuple[str, Any, Sequence[str | None]]] = (),
) -> SeriesGeometryVerdict:
    """Re-read route geometry and report only verifier-admissible states."""
    normalized = _route_parts(parts)
    competitor_parts = _route_parts(competitors)
    interpretations = _combined_interpretations(normalized)
    evidence = {
        "parts": [
            {
                "unit_id": part["unit_id"],
                "code": part["code"],
                "seqnos": part["seqnos"],
                "polyline": part["polyline"],
                "panel_ids": part["panel_ids"],
                "analysis": part["analysis"],
            }
            for part in normalized
        ],
        "competitors": [
            {
                "unit_id": part["unit_id"],
                "code": part["code"],
                "panel_ids": part["panel_ids"],
            }
            for part in competitor_parts
        ],
        "submitted_members": list(submitted_members),
        "submitted_order": None if submitted_order is None else list(submitted_order),
    }

    def verdict(membership: str, reason: str | None, order: str | None = None) -> SeriesGeometryVerdict:
        return SeriesGeometryVerdict(membership, order, reason, interpretations, evidence)

    if not normalized:
        return verdict("insufficient", "no_routes")
    if competitor_parts:
        return verdict("insufficient", "competing_route")
    for part in normalized:
        original = getattr(part["route"], "evidence", None)
        geometry = original.get("geometry", {}) if isinstance(original, Mapping) else {}
        if geometry.get("contention"):
            return verdict("insufficient", "panel_contention")
        if any(panel_id is None for panel_id in part["panel_ids"]):
            return verdict("insufficient", "module_outline_unresolved")
        if len(set(part["panel_ids"])) != len(part["panel_ids"]):
            return verdict("insufficient", "repeated_module")
    for interpretation in interpretations:
        identifiers = [value for value in interpretation["panel_ids"] if value is not None]
        if len(set(identifiers)) != len(identifiers):
            return verdict("insufficient", "panel_contention")

    unique_members = {
        tuple(sorted(str(value) for value in interpretation["panel_ids"] if value is not None))
        for interpretation in interpretations
    }
    if len(unique_members) != 1:
        return verdict("insufficient", "membership_ambiguous")
    expected_members = tuple(sorted(str(value) for value in submitted_members))
    actual_members = next(iter(unique_members))
    if actual_members != expected_members:
        return verdict("contradicted", "membership_conflict", "insufficient" if submitted_order is not None else None)

    if submitted_order is None:
        return verdict("supported", None)
    if any(not getattr(part["route"], "directed", False) for part in normalized):
        return verdict("supported", "direction_unverified", "insufficient")
    ordered_values = {
        tuple(str(value) for value in (interpretation["ordered_panel_ids"] or ())) for interpretation in interpretations
    }
    if len(ordered_values) != 1 or not next(iter(ordered_values)):
        return verdict("supported", "order_ambiguous", "insufficient")
    expected_order = tuple(str(value) for value in submitted_order)
    if next(iter(ordered_values)) != expected_order:
        return verdict("supported", "order_conflict", "contradicted")
    return verdict("supported", None, "supported")


__all__ = [
    "SeriesGeometryVerdict",
    "analyze_route",
    "panel_contention",
    "verify_series_geometry",
    "wire_relations",
]
