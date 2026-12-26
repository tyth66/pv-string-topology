"""Pure geometry operations for panel membership, ordering, and path projection."""

from __future__ import annotations

from dataclasses import dataclass
from math import hypot
from typing import Any, Sequence

from shapely import get_parts
from shapely.geometry import LineString, Polygon, box
from shapely.strtree import STRtree


__all__ = [
    "PanelHit",
    "PanelIndex",
    "PanelSequence",
    "continuity_issue",
    "intersections",
    "match_route_outlines",
    "ordered_panels",
    "path_length",
]


Point = tuple[float, float]
Rect = tuple[float, float, float, float]


@dataclass(frozen=True)
class PanelHit:
    """One interior passage of a path through one panel."""

    panel: Rect
    panel_index: int
    entry: float
    exit: float
    order: float


@dataclass(frozen=True)
class PanelSequence:
    """Ordered panel memberships plus a machine-readable ambiguity reason."""

    panels: list[Rect]
    hits: list[PanelHit]
    reason: str | None = None


def _normalize_rect(rect: Sequence[float]) -> Rect:
    if len(rect) != 4:
        raise ValueError("Expected a four-value panel rectangle")
    x0, y0, x1, y1 = (float(value) for value in rect)
    if x0 > x1:
        x0, x1 = x1, x0
    if y0 > y1:
        y0, y1 = y1, y0
    return x0, y0, x1, y1


def _points(path: Sequence[Sequence[float]] | Any) -> list[Point]:
    value = getattr(path, "polyline", path)
    try:
        points = [(float(point[0]), float(point[1])) for point in value]
    except (TypeError, IndexError) as error:
        raise ValueError("Expected a polyline or a route with a polyline attribute") from error
    if len(points) < 2:
        raise ValueError("Expected at least two polyline points")
    return points


def path_length(path: Sequence[Sequence[float]] | Any) -> float:
    """Return cumulative polyline length in the point coordinate system."""
    points = _points(path)
    return sum(hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(points, points[1:]))


def continuity_issue(path: Sequence[Sequence[float]] | Any) -> str | None:
    """Classify a non-simple polyline without turning a crossing into a junction."""
    raw = _points(path)
    points = [raw[0]]
    for point in raw[1:]:
        if hypot(point[0] - points[-1][0], point[1] - points[-1][1]) > 1e-9:
            points.append(point)
    if len(points) < 3:
        return None

    for index, (a, b, c) in enumerate(zip(points, points[1:], points[2:])):
        ab = (b[0] - a[0], b[1] - a[1])
        bc = (c[0] - b[0], c[1] - b[1])
        cross = ab[0] * bc[1] - ab[1] * bc[0]
        dot = ab[0] * bc[0] + ab[1] * bc[1]
        if abs(cross) <= 1e-8 * max(1.0, hypot(*ab) * hypot(*bc)) and dot < 0:
            return "collinear_overlap"

    if not LineString(points).is_simple:
        segments = [LineString((a, b)) for a, b in zip(points, points[1:])]
        for left in range(len(segments)):
            for right in range(left + 1, len(segments)):
                overlap = segments[left].intersection(segments[right])
                if overlap.geom_type in ("LineString", "MultiLineString") and overlap.length > 1e-7:
                    return "collinear_overlap"
        return "jump_or_self_intersection"
    return None


def _merge_intervals(intervals: list[tuple[float, float]]) -> list[tuple[float, float]]:
    merged: list[tuple[float, float]] = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + 1e-7:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


class PanelIndex:
    """Spatial index shared by every path analyzed on one page."""

    __slots__ = ("panels", "interior_boxes", "full_boxes", "tree")

    def __init__(self, panels: Sequence[Sequence[float] | Polygon], *, interior_margin: float | None = None) -> None:
        self.panels = [panel.bounds if isinstance(panel, Polygon) else _normalize_rect(panel) for panel in panels]
        self.interior_boxes = []
        self.full_boxes = []
        for panel, (x0, y0, x1, y1) in zip(panels, self.panels, strict=True):
            if x0 >= x1 or y0 >= y1:
                self.interior_boxes.append(box(0, 0, 0, 0))
                self.full_boxes.append(box(0, 0, 0, 0))
                continue
            margin = (
                min(0.05, min(x1 - x0, y1 - y0) * 0.002)
                if interior_margin is None
                else max(0.0, float(interior_margin))
            )
            if isinstance(panel, Polygon):
                self.interior_boxes.append(panel.buffer(-margin, join_style="mitre"))
                self.full_boxes.append(panel)
                continue
            if margin * 2 >= min(x1 - x0, y1 - y0):
                self.interior_boxes.append(box(0, 0, 0, 0))
            else:
                self.interior_boxes.append(box(x0 + margin, y0 + margin, x1 - margin, y1 - margin))
            self.full_boxes.append(box(x0, y0, x1, y1))
        self.tree = STRtree(self.interior_boxes) if self.panels else None

    def intersections(self, path: Sequence[Sequence[float]] | Any) -> list[PanelHit]:
        """Return interior passages of a polyline through indexed panels in path order."""
        points = _points(path)
        cumulative = 0.0
        passages: dict[int, list[tuple[float, float]]] = {}
        for start_point, end_point in zip(points, points[1:]):
            dx = end_point[0] - start_point[0]
            dy = end_point[1] - start_point[1]
            segment_length = hypot(dx, dy)
            if segment_length == 0:
                continue
            segment = LineString([start_point, end_point])
            denominator = dx * dx + dy * dy
            if self.tree is None:
                cumulative += segment_length
                continue
            for raw_index in self.tree.query(segment, predicate="intersects"):
                panel_index = int(raw_index)
                interior = self.interior_boxes[panel_index]
                inside = segment.intersection(interior)
                if not any(part.geom_type == "LineString" and part.length > 1e-9 for part in get_parts(inside)):
                    continue
                overlap = segment.intersection(self.full_boxes[panel_index])
                for part in get_parts(overlap):
                    if part.geom_type != "LineString" or part.length <= 1e-9:
                        continue
                    coordinates = list(part.coords)
                    projections = [
                        ((point[0] - start_point[0]) * dx + (point[1] - start_point[1]) * dy) / denominator
                        for point in (coordinates[0], coordinates[-1])
                    ]
                    low, high = sorted(max(0.0, min(1.0, value)) for value in projections)
                    entry = cumulative + low * segment_length
                    exit = cumulative + high * segment_length
                    if exit - entry > 1e-7:
                        passages.setdefault(panel_index, []).append((entry, exit))
            cumulative += segment_length

        hits = []
        for panel_index, intervals in passages.items():
            panel = self.panels[panel_index]
            for entry, exit in _merge_intervals(intervals):
                hits.append(PanelHit(panel, panel_index, entry, exit, (entry + exit) / 2))
        hits.sort(key=lambda hit: (hit.order, hit.entry, hit.panel_index))
        return hits

    def ordered_panels(
        self,
        path: Sequence[Sequence[float]] | Any,
        *,
        tie_tolerance: float = 0.25,
    ) -> "PanelSequence":
        """Return a unique path-ordered panel sequence, or an ambiguity reason."""
        hits = self.intersections(path)
        ordered = [hit.panel for hit in hits]
        if not hits:
            return PanelSequence(ordered, hits, "no_panels")

        seen: set[int] = set()
        for hit in hits:
            if hit.panel_index in seen:
                return PanelSequence(ordered, hits, "repeated_panel")
            seen.add(hit.panel_index)

        for index, left in enumerate(hits):
            ax, ay, bx, by = left.panel
            left_box = self.full_boxes[left.panel_index]
            for right in hits[index + 1 :]:
                cx, cy, dx, dy = right.panel
                if bx <= cx or dx <= ax or by <= cy or dy <= ay:
                    continue
                right_box = self.full_boxes[right.panel_index]
                overlap = left_box.intersection(right_box).area
                tolerance = max(1e-6, 1e-4 * min(left_box.area, right_box.area))
                if overlap > tolerance:
                    return PanelSequence(ordered, hits, "overlapping_panels")

        for left, right in zip(hits, hits[1:]):
            if right.order - left.order <= tie_tolerance:
                return PanelSequence(ordered, hits, "ambiguous_order")
        return PanelSequence(ordered, hits)


def intersections(
    path: Sequence[Sequence[float]] | Any,
    panels: Sequence[Sequence[float]],
    *,
    interior_margin: float | None = None,
) -> list[PanelHit]:
    """Return interior passages of a polyline through rectangular panels in path order."""
    return PanelIndex(panels, interior_margin=interior_margin).intersections(path)


def ordered_panels(
    path: Sequence[Sequence[float]] | Any,
    panels: Sequence[Sequence[float]],
    *,
    interior_margin: float | None = None,
    tie_tolerance: float = 0.25,
) -> PanelSequence:
    """Return a unique path-ordered panel sequence, or an ambiguity reason."""
    return PanelIndex(panels, interior_margin=interior_margin).ordered_panels(
        path,
        tie_tolerance=tie_tolerance,
    )


def match_route_outlines(routes: Sequence[dict[str, Any]], objects: Sequence[tuple[Any, Sequence[float]]]) -> list[list[Any]]:
    """Match ordered route outlines to uniquely covered original object rectangles."""
    shapes = [box(*bounds) for _, bounds in objects]
    tree = STRtree(shapes)
    matched = []
    for route in routes:
        sequence = []
        for bounds in route["outlines"]:
            shape = box(*bounds)
            matches = {
                objects[index][0]
                for index in tree.query(shape.centroid, predicate="within")
                if shape.intersection(shapes[int(index)]).area >= 0.9 * max(shape.area, shapes[int(index)].area)
            }
            sequence.append(next(iter(matches)) if len(matches) == 1 else None)
        left, top, right, bottom = zip(*route["outlines"])
        matched.append([sequence, [min(left), min(top), max(right), max(bottom)]])
    return matched
