"""Observe string routes, ordered panels, and polarity directly from one PDF page."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
import math
from statistics import median
import re
from typing import Any, Iterable, Sequence
from unicodedata import normalize

import pymupdf
from shapely import linestrings, points as point_array
from shapely.geometry import LineString, MultiPoint, Point, Polygon, box
from shapely.strtree import STRtree

from pv_topology.engineering import geometry, wiring_geometry
from pv_topology.extract.glyph.recognition import original_labels
from pv_topology.extract.linework_chains import endpoint_chains
from pv_topology.extract.pdf.linework import filled_cables, join_strips, ribbon_axes
from pv_topology.extract.pdf.polarity import annotate_polarity
from pv_topology.extract.pdf.split_shapes import rectangle_outlines
from pv_topology.extract.sources import pdf_page


__all__ = [
    "Route",
    "UnresolvedRoute",
    "WiringObservation",
    "contour_roles",
    "endpoint_polarity",
    "inspect",
    "inspect_record",
    "observe",
]


Rect = tuple[float, float, float, float]
Point2 = tuple[float, float]

_CODE = re.compile(r"[A-Za-z0-9#()._-]+")
_TRAILING_COUNT = re.compile(r"\((\d+)(?:块)?\)$")
_LEGEND_WORD = re.compile(r"图例|legend|光伏组件|组件符号", re.IGNORECASE)
_POSITIVE = {"+", "＋", "正", "正极"}
_NEGATIVE = {"-", "−", "－", "负", "负极"}
_JOIN_TOLERANCE = 0.35


@dataclass
class Route:
    """One observed string path with panel members and explicit polarity evidence."""

    code: str
    bbox: Rect
    panels: list[Rect]
    directed: bool
    seqnos: list[int]
    label_bbox: Rect | None = None
    polyline: list[Point2] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def edges(self) -> list[tuple[Rect, Rect]]:
        return list(zip(self.panels, self.panels[1:]))


@dataclass
class UnresolvedRoute:
    """A route-shaped observation whose identity, order, continuity, or direction is ambiguous."""

    reason: str
    bbox: Rect
    panels: list[Rect]
    seqnos: list[int]
    code: str | None = None
    label_bboxes: list[Rect] = field(default_factory=list)
    polylines: list[list[Point2]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class WiringObservation:
    routes: list[Route]
    unresolved: list[UnresolvedRoute]


@dataclass(frozen=True)
class _Label:
    code: str
    text: str
    bbox: Rect
    seqnos: tuple[int, ...] = ()
    count: int | None = None
    source: str = "word"
    corroborated: bool = False

    @property
    def text_size(self) -> float:
        x, y, right, bottom = self.bbox
        return min(right - x, bottom - y)

    @property
    def strong_threshold(self) -> float:
        return max(6.0, 1.5 * self.text_size)


@dataclass(slots=True)
class _Wire:
    points: list[Point2]
    seqnos: list[int]
    style: tuple[Any, ...]
    curved: bool = False
    reason: str | None = None
    polylines: Sequence[list[Point2]] = ()


@dataclass
class _Panel:
    rect: Rect
    seqnos: list[int]
    outline: Polygon | None = None


@dataclass
class _Contour:
    bbox: Rect
    seqnos: list[int]
    evidence: list[str] = field(default_factory=list)
    role: str = "candidate"
    reason: str | None = None
    support_seqnos: list[int] = field(default_factory=list)
    outline: Polygon | None = None


@dataclass(frozen=True)
class _LabelEvidence:
    label_index: int
    wire_index: int
    distance: float
    tier: int | None
    evidence: tuple[str, ...]
    reason: str | None = None


def _clean(value: float) -> float:
    rounded = round(float(value), 6)
    return 0.0 if rounded == 0 else rounded


def _rect(values: Iterable[float]) -> Rect:
    x0, y0, x1, y1 = values
    return _clean(min(x0, x1)), _clean(min(y0, y1)), _clean(max(x0, x1)), _clean(max(y0, y1))


def _rect_key(rectangle: Rect) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = rectangle
    return round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2)


def _union_rects(rectangles: Iterable[Rect]) -> Rect:
    rects = list(rectangles)
    if not rects:
        return 0.0, 0.0, 0.0, 0.0
    return (
        _clean(min(rect[0] for rect in rects)),
        _clean(min(rect[1] for rect in rects)),
        _clean(max(rect[2] for rect in rects)),
        _clean(max(rect[3] for rect in rects)),
    )


def _distance(left: Rect, right: Rect) -> float:
    dx = max(right[0] - left[2], left[0] - right[2], 0.0)
    dy = max(right[1] - left[3], left[1] - right[3], 0.0)
    return math.hypot(dx, dy)


def _path_bbox(points: Iterable[Point2]) -> Rect:
    values = list(points)
    return (
        _clean(min(point[0] for point in values)),
        _clean(min(point[1] for point in values)),
        _clean(max(point[0] for point in values)),
        _clean(max(point[1] for point in values)),
    )


def _is_legend_word(text: str) -> bool:
    return bool(_LEGEND_WORD.search(normalize("NFKC", text)))


def _area(rectangle: Rect) -> float:
    return max(0.0, rectangle[2] - rectangle[0]) * max(0.0, rectangle[3] - rectangle[1])


def _contains(outer: Rect, inner: Rect, tolerance: float = 0.05) -> bool:
    return (
        outer[0] <= inner[0] + tolerance
        and outer[1] <= inner[1] + tolerance
        and outer[2] >= inner[2] - tolerance
        and outer[3] >= inner[3] - tolerance
    )


def _legend_rectangles(panels: list[_Panel], words: list[dict[str, Any]]) -> set[Rect]:
    excluded: set[Rect] = set()
    for word in words:
        if not _is_legend_word(word["text"]):
            continue
        word_box = _rect(word["bbox_pt"])
        height = max(word_box[3] - word_box[1], 1.0)
        reach = max(8.0, 2.5 * height)
        nearby = [
            panel
            for panel in panels
            if panel.rect not in excluded
            and min(word_box[3], panel.rect[3]) - max(word_box[1], panel.rect[1]) >= 0.4 * min(
                height, panel.rect[3] - panel.rect[1]
            )
            and _distance(word_box, panel.rect) <= reach
        ]
        if len(nearby) != 1:
            continue
        candidate = nearby[0]
        width = candidate.rect[2] - candidate.rect[0]
        panel_height = candidate.rect[3] - candidate.rect[1]
        separation = min(
            (_distance(candidate.rect, other.rect) for other in panels if other.rect != candidate.rect),
            default=math.inf,
        )
        if separation > max(width, panel_height):
            excluded.add(candidate.rect)
    return excluded


def _direct_rectangles(path: dict[str, Any], oblique: bool) -> list[tuple[Rect, Polygon | None, int]]:
    items = path.get("items") or []
    if len(items) != 1 or path.get("type") not in ("s", "f", "fs"):
        return []
    operation, *args = items[0]
    if operation == "re" and args:
        rectangle = _rect(args[0])
        return [(rectangle, None, path["seqno"])]
    if operation == "qu" and len(args) == 4:
        xs = [point[0] for point in args]
        ys = [point[1] for point in args]
        rectangle = _rect((min(xs), min(ys), max(xs), max(ys)))
        if (not oblique or min(rectangle[2]-rectangle[0], rectangle[3]-rectangle[1]) < 3
                or len(set(xs)) == len(set(ys)) == 2):
            return [(rectangle, None, path["seqno"])]
        outline = Polygon(args)
        return [(rectangle, outline if outline.is_valid else None, path["seqno"])]
    return []


def _collect_contours(record: dict[str, Any], oblique: bool) -> list[_Contour]:
    bounds = _rect(record["display_bbox_pt"])
    page_area = _area(bounds)
    paths = {path["seqno"]: path for path in record["paths"]}
    contours: dict[tuple[float, float, float, float], _Contour] = {}
    for path in record["paths"]:
        for rectangle, outline, seqno in _direct_rectangles(path, oblique):
            key = _rect_key(rectangle)
            contour = contours.get(key)
            if contour is None:
                contour = contours[key] = _Contour(
                    rectangle, [], evidence=["direct_rectangle"], outline=outline
                )
            if seqno not in contour.seqnos:
                contour.seqnos.append(seqno)
            if path.get("type") == "f":
                contour.evidence.append("filled_rectangle")
    for rectangle, seqnos in rectangle_outlines(record["paths"], record["display_bbox_pt"]):
        rounded = _rect(rectangle)
        key = _rect_key(rounded)
        contour = contours.get(key)
        if contour is None:
            contour = contours[key] = _Contour(rounded, [], evidence=["reconstructed_outline"])
        for seqno in seqnos:
            if seqno not in contour.seqnos:
                contour.seqnos.append(seqno)

    collected = sorted(contours.values(), key=lambda item: (item.bbox[1], item.bbox[0], item.bbox))
    active: list[_Contour] = []
    excluded: list[_Contour] = []
    for contour in collected:
        contour.seqnos.sort()
        width = contour.bbox[2] - contour.bbox[0]
        height = contour.bbox[3] - contour.bbox[1]
        if width < 1.0 or height < 1.0:
            contour.role, contour.reason = "line_or_fill", "degenerate_contour"
            excluded.append(contour)
        elif max(width, height) / min(width, height) > 6.0:
            contour.role, contour.reason = "line_or_fill", "thin_contour"
            excluded.append(contour)
        elif _area(contour.bbox) >= 0.85 * page_area:
            contour.role, contour.reason = "drawing_frame", "page_frame"
            excluded.append(contour)
        else:
            if any(paths.get(seqno, {}).get("type") == "f" for seqno in contour.seqnos):
                contour.evidence.append("filled_source")
            active.append(contour)

    parent = list(range(len(active)))

    def find(index: int) -> int:
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def merge(left: int, right: int) -> None:
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    if active:
        shapes = [box(*contour.bbox) for contour in active]
        tree = STRtree(shapes)
        for index, contour in enumerate(active):
            # Merging requires strict containment on all four sides.
            for raw_other in tree.query(shapes[index]):
                other_index = int(raw_other)
                if other_index <= index:
                    continue
                outer, inner = sorted(
                    (contour, active[other_index]), key=lambda item: _area(item.bbox), reverse=True
                )
                outer_area, inner_area = _area(outer.bbox), _area(inner.bbox)
                if outer_area <= 0.0 or inner_area / outer_area < 0.52:
                    continue
                outer_width, outer_height = outer.bbox[2] - outer.bbox[0], outer.bbox[3] - outer.bbox[1]
                inner_width, inner_height = inner.bbox[2] - inner.bbox[0], inner.bbox[3] - inner.bbox[1]
                if abs(outer_width / outer_height - inner_width / inner_height) > max(
                    0.08, 0.15 * outer_width / outer_height
                ):
                    continue
                if not (
                    inner.bbox[0] >= outer.bbox[0] + 0.02
                    and inner.bbox[1] >= outer.bbox[1] + 0.02
                    and inner.bbox[2] <= outer.bbox[2] - 0.02
                    and inner.bbox[3] <= outer.bbox[3] - 0.02
                ):
                    continue
                margins = (
                    inner.bbox[0] - outer.bbox[0],
                    inner.bbox[1] - outer.bbox[1],
                    outer.bbox[2] - inner.bbox[2],
                    outer.bbox[3] - inner.bbox[3],
                )
                short = min(outer_width, outer_height)
                if max(margins) > 0.25 * short:
                    continue
                outer_center = ((outer.bbox[0] + outer.bbox[2]) / 2, (outer.bbox[1] + outer.bbox[3]) / 2)
                inner_center = ((inner.bbox[0] + inner.bbox[2]) / 2, (inner.bbox[1] + inner.bbox[3]) / 2)
                if math.dist(outer_center, inner_center) > 0.08 * math.hypot(outer_width, outer_height):
                    continue
                merge(index, other_index)

    clusters: dict[int, list[_Contour]] = defaultdict(list)
    for index, contour in enumerate(active):
        clusters[find(index)].append(contour)
    logical: list[_Contour] = []
    for cluster in clusters.values():
        if len(cluster) == 1:
            logical.append(cluster[0])
            continue
        merged = _Contour(
            _union_rects(contour.bbox for contour in cluster),
            sorted({seqno for contour in cluster for seqno in contour.seqnos}),
            ["double_outline_merged"],
        )
        for contour in cluster:
            for evidence in contour.evidence:
                if evidence not in merged.evidence:
                    merged.evidence.append(evidence)
        logical.append(merged)
    return [*excluded, *logical]


def _shape_group_id(contour: _Contour) -> tuple[float, float]:
    width = contour.bbox[2] - contour.bbox[0]
    height = contour.bbox[3] - contour.bbox[1]
    ordered = sorted((round(width, 3), round(height, 3)))
    return ordered[0], ordered[1]


def _partition_contours(
    record: dict[str, Any],
    *,
    labels: Sequence[_Label] | None = None,
) -> tuple[list[_Panel], list[_Contour], list[_Wire]]:
    """Classify raw contours once and retain handles for excluded source shapes."""
    if labels is None:
        labels = ()
    raw = _collect_contours(record, any(label.source == "rotated" or label.count for label in labels))
    excluded = [item for item in raw if item.role != "candidate"]
    active = [item for item in raw if item.role == "candidate"]

    groups: list[dict[str, Any]] = []
    shape_ids = {id(contour): _shape_group_id(contour) for contour in active}
    for contour in active:
        short, long = shape_ids[id(contour)]
        group = next(
            (
                item
                for item in groups
                if abs(short - item["short"]) <= item["short"] * 0.05
                and abs(long - item["long"]) <= item["long"] * 0.05
            ),
            None,
        )
        if group is None:
            group = {"short": short, "long": long, "contours": []}
            groups.append(group)
        group["contours"].append(contour)
    for group in groups:
        if len(group["contours"]) >= 2:
            for contour in group["contours"]:
                contour.evidence.append("repeated_shape")

    protected = {seqno for contour in active for seqno in contour.seqnos}
    protected.update(seqno for label in labels if label.source == "rotated" for seqno in label.seqnos)
    components = _wire_components(_wire_fragments(record, protected))
    if active:
        panel_index = geometry.PanelIndex([contour.outline or contour.bbox for contour in active])
        paths = [path for wire in components for path in (wire.polylines or (wire.points,)) if len(path) >= 2]
        # Contour classification needs one passage per panel. Check the original
        # segments until a passage is proved, even when the first hit only touches.
        if paths and panel_index.tree is not None:
            crossed: set[int] = set()
            for start in range(0, len(paths), 4096):
                batch = paths[start:start + 4096]
                lines = linestrings([p for path in batch for p in path],
                                    indices=[i for i, path in enumerate(batch) for _ in path])
                rows, cells = panel_index.tree.query(lines, predicate="intersects")
                checked: set[int] = set()
                for i, cell in zip(rows.tolist(), cells.tolist()):
                    if i in checked or cell in crossed:
                        continue
                    checked.add(i)
                    crossed.update(hit.panel_index for hit in panel_index.intersections(batch[i]))
                if len(crossed) == len(active):
                    break
            for cell in crossed:
                active[cell].evidence.append("wire_passage")

    group_has_wire = {
        (group["short"], group["long"]): any("wire_passage" in item.evidence for item in group["contours"])
        for group in groups
    }

    def substantive(contour: _Contour) -> bool:
        return "repeated_shape" in contour.evidence or "wire_passage" in contour.evidence

    def active_child(contour: _Contour) -> bool:
        if "repeated_shape" not in contour.evidence:
            return False
        short, long = shape_ids[id(contour)]
        nearest = min(
            (
                (abs(short - item[0]) + abs(long - item[1]), value)
                for item, value in group_has_wire.items()
            ),
            default=(math.inf, False),
        )
        return nearest[1] and nearest[0] <= max(1.0, 0.05 * max(short, long))

    supported = [(c, _area(c.bbox)) for c in active if substantive(c)]
    active_children = [(c, area) for c, area in supported if active_child(c)]
    smallest_child = min((area for _, area in active_children), default=math.inf)

    def group_size(contour: _Contour) -> int:
        short, long = shape_ids[id(contour)]
        return max(
            (
                len(group["contours"])
                for group in groups
                if abs(short - group["short"]) <= group["short"] * 0.05
                and abs(long - group["long"]) <= group["long"] * 0.05
            ),
            default=1,
        )

    for container, container_area in supported:
        limit = container_area / 2.5
        if limit < smallest_child:
            continue
        children = [
            (child, child_area)
            for child, child_area in active_children
            if child is not container
            and child_area <= limit
            and _contains(container.bbox, child.bbox)
        ]
        if len(children) < 2 or sum(child_area for _, child_area in children) < 0.06 * container_area:
            continue
        container.role = "container_frame"
        container.reason = "contains_component_grid"
        container.evidence.append("contains_component_grid")
        container.support_seqnos = sorted(seqno for child, _ in children for seqno in child.seqnos)

    core_entries = [
        (contour, area)
        for contour, area in supported
        if "repeated_shape" in contour.evidence and "wire_passage" in contour.evidence
    ]
    for frame, frame_area in supported:
        if frame.reason is not None or group_size(frame) > 2:
            continue
        width = frame.bbox[2] - frame.bbox[0]
        height = frame.bbox[3] - frame.bbox[1]
        reach = 2.5 * max(width, height)
        nearby = [
            (contour, area)
            for contour, area in core_entries
            if contour is not frame
            and area <= frame_area / 8.0
            and _distance(frame.bbox, contour.bbox) <= reach
        ]
        if len(nearby) < 8:
            continue
        nearby_areas = sorted(area for _, area in nearby)
        if frame_area < 8.0 * nearby_areas[len(nearby_areas) // 2]:
            continue
        frame.role = "equipment_frame"
        frame.reason = "local_scale_and_grid"
        frame.evidence.append("local_scale_and_grid")
        frame.support_seqnos = sorted(seqno for contour, _ in nearby for seqno in contour.seqnos)

    # A lone small symbol or annotation cannot define a second module scale.
    arrays = [(g["short"], g["long"]) for g in groups
              if len(g["contours"]) >= 4 and group_has_wire[g["short"], g["long"]]]
    if arrays:
        for outline in active:
            if outline.reason or "repeated_shape" in outline.evidence:
                continue
            short, long = shape_ids[id(outline)]
            if all(short <= 0.75 * w and long <= 0.75 * h for w, h in arrays):
                outline.role, outline.reason = "line_or_fill", "inconsistent_component_size"

    # Removing members of a smaller grid can turn its internal symbol strokes
    # into a fictitious wire between the larger panels underneath.
    grid_members = {seq for frame, _ in supported if frame.role == "container_frame" for seq in frame.support_seqnos}
    panels = [(c, area) for c, area in supported if c.reason is None and "repeated_shape" in c.evidence]
    largest = max((area for _, area in panels), default=0)
    for child, child_area in panels:
        if 2.5 * child_area > largest or grid_members.intersection(child.seqnos):
            continue
        for container, container_area in panels:
            if container.reason is not None or container_area < 2.5 * child_area:
                continue
            if _rect_overlap_area(child.bbox, container.bbox) >= 0.75 * child_area:
                child.role = "annotation"
                child.reason = "embedded_in_panel"
                child.evidence.append("embedded_in_panel")
                break

    candidates = [
        _Panel(contour.bbox, list(contour.seqnos), contour.outline)
        for contour, _ in supported
        if contour.reason is None
    ]
    legend = _legend_rectangles(candidates, record.get("words", []))
    for contour in active:
        if contour.reason is not None:
            continue
        if contour.bbox in legend:
            contour.role, contour.reason = "legend", "adjacent_legend_word"
        elif substantive(contour):
            contour.role = "component"
        else:
            contour.role, contour.reason = "unproven", "insufficient_structure"

    selected = [
        _Panel(contour.bbox, list(contour.seqnos), contour.outline)
        for contour in active
        if contour.role == "component"
    ]
    selected.sort(key=lambda panel: (panel.rect[1], panel.rect[0], panel.rect))
    return selected, [*excluded, *active], components


def _page_panels(record: dict[str, Any]) -> list[_Panel]:
    return _partition_contours(record)[0]


def contour_roles(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Return source rectangle roles, handles, support, and exclusion reasons."""
    _, contours, _ = _partition_contours(record)
    return [
        {
            "bbox": list(contour.bbox),
            "seqnos": list(contour.seqnos),
            "role": contour.role,
            "reason": contour.reason,
            "evidence": sorted(set(contour.evidence)),
            "support_seqnos": list(contour.support_seqnos),
        }
        for contour in sorted(contours, key=lambda item: (item.bbox[1], item.bbox[0], item.bbox, item.seqnos))
    ]


def _flatten_cubic(start: Point2, controls: tuple[Point2, Point2, Point2], steps: int = 8) -> list[Point2]:
    p1, p2, p3 = controls
    points = []
    for step in range(1, steps + 1):
        t = step / steps
        u = 1 - t
        points.append(
            (
                u**3 * start[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t**3 * p3[0],
                u**3 * start[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t**3 * p3[1],
            )
        )
    return points


def _stroke_subpaths(path: dict[str, Any], *, include_closed=False) -> list[tuple[list[Point2], bool]]:
    subpaths: list[tuple[list[Point2], bool]] = []
    points: list[Point2] = []
    curved = False

    def flush() -> None:
        nonlocal points, curved
        if len(points) >= 2 and (include_closed or math.dist(points[0], points[-1]) > 1e-5):
            subpaths.append((points, curved))
        points = []
        curved = False

    for item in path.get("items") or []:
        if item[0] == "l" and len(item) >= 3:
            start, end = tuple(item[1]), tuple(item[2])
            if points and math.dist(points[-1], start) > 1e-4:
                flush()
            if not points:
                points = [start]
            points.append(end)
        elif item[0] == "c" and len(item) >= 5:
            args = item[1:]
            start = (float(args[0][0]), float(args[0][1]))
            p1 = (float(args[1][0]), float(args[1][1]))
            p2 = (float(args[2][0]), float(args[2][1]))
            p3 = (float(args[3][0]), float(args[3][1]))
            if points and math.dist(points[-1], start) > 1e-4:
                flush()
            if not points:
                points = [start]
            points.extend(_flatten_cubic(start, (p1, p2, p3)))
            curved = True
        else:
            flush()
    flush()
    return subpaths


def _style(path: dict[str, Any]) -> tuple[Any, ...]:
    color = tuple(round(float(value), 4) for value in path.get("stroke") or ())
    return color, round(float(path.get("width_pt") or 0.0), 3), path.get("dashes"), path.get("layer")


def _wire_fragments(record: dict[str, Any], panel_seqnos: set[int]) -> list[_Wire]:
    bounds = _rect(record["display_bbox_pt"])
    page_area = (bounds[2] - bounds[0]) * (bounds[3] - bounds[1])
    fragments: list[_Wire] = []
    paths_by_seqno = None
    for path in record["paths"]:
        if path["seqno"] in panel_seqnos or path.get("type") not in ("s", "fs"):
            continue
        if path.get("stroke") and (path.get("width_pt") or 0) > 0:
            path_bounds = _rect(path["bbox_pt"])
            if (path_bounds[2] - path_bounds[0]) * (path_bounds[3] - path_bounds[1]) >= 0.85 * page_area:
                continue
            style = _style(path)
            for points, curved in _stroke_subpaths(path):
                fragments.append(
                    _Wire(points, [path["seqno"]], style, curved=curved)
                )
        if path.get("type") == "fs" and (path.get("width_pt") or 0) == 0:
            axes = ribbon_axes(path.get("items") or [])
            if axes:
                points = join_strips([ends for ends, _ in axes], 1e-6)
                if points and len(points) >= 2:
                    fill = tuple(round(float(value), 4) for value in path.get("fill") or ())
                    fragments.append(_Wire([(float(x), float(y)) for x, y in points], [path["seqno"]], ("fill", fill)))
    for cable in filled_cables(record["paths"]):
        seqnos = list(cable["seqnos"])
        if any(seqno in panel_seqnos for seqno in seqnos):
            continue
        points = [(float(point[0]), float(point[1])) for point in cable["points"]]
        if len(points) >= 2:
            if paths_by_seqno is None:
                paths_by_seqno = {path["seqno"]: path for path in record["paths"]}
            first_path = paths_by_seqno.get(seqnos[0])
            fill = tuple(round(float(value), 4) for value in (first_path or {}).get("fill") or ())
            fragments.append(_Wire(points, seqnos, ("fill", fill)))
    return fragments


def _join_group(wires: list[_Wire], endpoints: list[Point2], indices: list[int]) -> _Wire:
    first = wires[indices[0]]
    if math.dist(first.points[-1], endpoints[0]) < math.dist(first.points[0], endpoints[0]):
        joined = list(reversed(first.points))
        seqnos = list(reversed(first.seqnos))
    else:
        joined = list(first.points)
        seqnos = list(first.seqnos)
    for index in indices[1:]:
        wire = wires[index]
        if math.dist(wire.points[-1], joined[-1]) < math.dist(wire.points[0], joined[-1]):
            points = list(reversed(wire.points))
            order = list(reversed(wire.seqnos))
        else:
            points = list(wire.points)
            order = list(wire.seqnos)
        joined.extend(points[1:])
        seqnos.extend(order)
    return _Wire(joined, seqnos, wires[indices[0]].style)


def _wire_components(fragments: list[_Wire]) -> list[_Wire]:
    components: list[_Wire] = []
    grouped: dict[tuple[Any, ...], list[_Wire]] = defaultdict(list)
    for fragment in fragments:
        if fragment.curved:
            components.append(
                _Wire(
                    fragment.points,
                    fragment.seqnos,
                    fragment.style,
                    curved=True,
                    reason="jump_or_curve",
                    polylines=[fragment.points],
                )
            )
        else:
            grouped[fragment.style].append(fragment)

    for style, wires in grouped.items():
        endpoints = [(wire.points[0], wire.points[-1]) for wire in wires]
        for endpoints_path, indices in endpoint_chains(endpoints, _JOIN_TOLERANCE):
            if endpoints_path is None:
                polylines = [wires[index].points for index in indices]
                seqnos = sorted({seqno for index in indices for seqno in wires[index].seqnos})
                components.append(
                    _Wire(
                        [],
                        seqnos,
                        style,
                        reason="branch_or_jump",
                        polylines=polylines,
                    )
                )
                continue
            joined = _join_group(wires, endpoints_path, indices)
            issue = geometry.continuity_issue(joined.points)
            if issue is not None:
                joined.reason = issue
                joined.polylines = [joined.points]
            components.append(joined)
    return components


def _parse_label(text: str) -> tuple[str, int | None] | None:
    normalized = normalize("NFKC", text).strip()
    if normalized in _POSITIVE or normalized in _NEGATIVE:
        return None
    if re.search(r"\(\s*[0-9]+(?:\.[0-9]+)?\s*kW\s*\)$", normalized, re.IGNORECASE):
        return None
    count_match = _TRAILING_COUNT.search(normalized)
    count = int(count_match.group(1)) if count_match is not None else None
    normalized = _TRAILING_COUNT.sub("", normalized)
    if not normalized or not _CODE.fullmatch(normalized):
        return None
    if not any(character.isalpha() for character in normalized) or not any(
        character.isdigit() for character in normalized
    ):
        return None
    upper = normalized.upper()
    if upper.startswith(("MPPT", "DC", "AC")) and "-" not in normalized:
        return None
    if upper.startswith("INV") and "-" not in normalized:
        return None
    if re.fullmatch(r"\d*QF\d+|SC\(?B\)?\d+-\d+KVA", upper):
        return None
    return normalized, count


def _parse_code(text: str) -> str | None:
    parsed = _parse_label(text)
    return parsed[0] if parsed is not None else None


def _certificate_code(word, words):
    """Recognize the certificate cell beside the design review and date cells."""
    if not re.fullmatch(r"[A-Z]\d{8,}", word["text"]):
        return False
    x, y, right, bottom = word["bbox_pt"]
    height = bottom - y
    review = []
    date = False
    for other in words:
        a, b, c, d = other["bbox_pt"]
        if right <= a <= right + 3 * height and y <= (b+d)/2 <= bottom:
            review.append((a, other["text"]))
        if x <= (a+c)/2 <= right and bottom <= b < bottom + height and re.fullmatch(r"\d{4}年", other["text"]):
            date = True
    return date and "".join(text for _, text in sorted(review)) in ("校核", "审核")


def _labels(record: dict[str, Any]) -> list[_Label]:
    found: list[_Label] = []
    for word in record.get("words", []):
        parsed = _parse_label(word["text"])
        if parsed is None or _certificate_code(word, record["words"]):
            continue
        code, count = parsed
        found.append(_Label(code, word["text"], _rect(word["bbox_pt"]), count=count))
    vector_labels = list(original_labels(record))
    for item in vector_labels:
        text = item.get("text") or item["code"]
        parsed = _parse_label(text)
        count = item.get("count")
        if count is None and parsed is not None:
            count = parsed[1]
        found.append(
            _Label(
                item["code"],
                text,
                _rect(item["bbox"]),
                tuple(item.get("seqnos") or ()),
                int(count) if count is not None else None,
                "rotated" if item.get("rotated") else "vector",
            )
        )

    unique: list[_Label] = []
    for label in found:
        duplicate = next(
            (
                existing
                for existing in unique
                if existing.code == label.code and _distance(existing.bbox, label.bbox) <= 2.0
            ),
            None,
        )
        if duplicate is None:
            unique.append(label)
        else:
            index = unique.index(duplicate)
            seqnos = tuple(sorted({*duplicate.seqnos, *label.seqnos}))
            count = duplicate.count if duplicate.count is not None else label.count
            sources = "+".join(sorted({*duplicate.source.split("+"), *label.source.split("+")}))
            unique[index] = _Label(
                duplicate.code,
                duplicate.text,
                _union_rects((duplicate.bbox, label.bbox)),
                seqnos,
                count,
                sources,
                corroborated=True,
            )
    return unique


def _label_threshold(label: _Label) -> float:
    return max(10.0, 2.5 * label.text_size)


def _native_signs(record: dict[str, Any]) -> list[tuple[str, Rect]]:
    signs = []
    for word in record.get("words", []):
        text = normalize("NFKC", word["text"]).strip()
        if text in _POSITIVE:
            signs.append(("+", _rect(word["bbox_pt"])))
        elif text in _NEGATIVE:
            signs.append(("-", _rect(word["bbox_pt"])))
    return signs


def _text_direction_details(
    record: dict[str, Any],
    wires: list[_Wire],
) -> dict[int, dict[str, Any]]:
    return endpoint_polarity(record, [wire.points for wire in wires])


def endpoint_polarity(
    record: dict[str, Any],
    polylines: Sequence[Sequence[Point2]],
) -> dict[int, dict[str, Any]]:
    """Assign printed signs to unique endpoints, including competing paths on this page."""
    endpoints = []
    for wire_index, points in enumerate(polylines):
        endpoints.append((wire_index, 0, points[0]))
        endpoints.append((wire_index, 1, points[-1]))
    assigned: dict[int, dict[int, set[str]]] = defaultdict(lambda: defaultdict(set))
    signs_by_endpoint: dict[int, dict[int, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    ambiguous_signs: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for sign, sign_bbox in _native_signs(record):
        height = sign_bbox[3] - sign_bbox[1]
        threshold = max(6.0, 1.5 * height)
        ranked = sorted(
            (
                (box(*sign_bbox).distance(Point(point)), wire_index, endpoint_index)
                for wire_index, endpoint_index, point in endpoints
            ),
            key=lambda item: item[0],
        )
        ranked = [item for item in ranked if item[0] <= threshold]
        if not ranked:
            continue
        best = ranked[0][0]
        tied = [item for item in ranked if item[0] - best <= max(1.5, 0.2 * best)]
        if len(tied) != 1:
            for distance, wire_index, _ in tied:
                ambiguous_signs[wire_index].append(
                    {
                        "value": sign,
                        "bbox": list(sign_bbox),
                        "distance": _clean(distance),
                    }
                )
            continue
        distance, wire_index, endpoint_index = tied[0]
        assigned[wire_index][endpoint_index].add(sign)
        signs_by_endpoint[wire_index][endpoint_index].append(
            {
                "value": sign,
                "bbox": list(sign_bbox),
                "distance": _clean(distance),
                "endpoint": "start" if endpoint_index == 0 else "end",
            }
        )

    details: dict[int, dict[str, Any]] = {}
    for wire_index in range(len(polylines)):
        left = assigned[wire_index].get(0, set())
        right = assigned[wire_index].get(1, set())
        ambiguous = list(ambiguous_signs[wire_index])
        conflicting_signs = any(len(values) > 1 for values in (left, right))
        if ambiguous or conflicting_signs:
            direction = None
            status = "conflict"
        elif left == {"+"} and right == {"-"}:
            direction = "forward"
            status = "supported"
        elif left == {"-"} and right == {"+"}:
            direction = "reverse"
            status = "supported"
        else:
            direction = None
            status = "not_checked"
        details[wire_index] = {
            "direction": direction,
            "status": status,
            "signs": [*signs_by_endpoint[wire_index].get(0, []), *signs_by_endpoint[wire_index].get(1, [])],
            "ambiguous": ambiguous,
        }
    return details


def _text_direction(
    record: dict[str, Any],
    wires: list[_Wire],
) -> dict[int, str | None]:
    return {index: item["direction"] for index, item in _text_direction_details(record, wires).items()}


def _vector_direction_details(
    record: dict[str, Any],
    page_number: int,
    wires: list[_Wire],
    panels: list[list[Rect]],
) -> dict[int, dict[str, Any]]:
    if not wires:
        return {}
    routes: list[dict[str, Any]] = []
    for wire, members in zip(wires, panels, strict=True):
        routes.append(
            {
                "source_polyline_pt": [[point[0], point[1]] for point in wire.points],
                "ordered_module_ids": list(range(len(members))),
            }
        )
    annotate_polarity(
        routes,
        record["paths"],
        page=page_number,
        region_id="",
        bounds=record["display_bbox_pt"],
    )
    details: dict[int, dict[str, Any]] = {}
    for index, route in enumerate(routes):
        if route.get("direction_basis") != "verified_polarity":
            details[index] = {
                "direction": None,
                "status": "not_checked",
                "basis": route.get("direction_basis"),
                "evidence": route.get("direction_evidence"),
            }
            continue
        original = wires[index].points
        current = [(float(x), float(y)) for x, y in route["source_polyline_pt"]]
        details[index] = {
            "direction": "reverse" if math.dist(original[0], current[0]) > 1e-5 else "forward",
            "status": "supported",
            "basis": route.get("direction_basis"),
            "evidence": route.get("direction_evidence"),
        }
    return details


def _vector_directions(
    record: dict[str, Any],
    page_number: int,
    wires: list[_Wire],
    panels: list[list[Rect]],
) -> dict[int, str | None]:
    return {
        index: item["direction"]
        for index, item in _vector_direction_details(record, page_number, wires, panels).items()
    }


def _polarity_evidence(
    text: dict[str, Any] | None,
    vector: dict[str, Any] | None,
) -> dict[str, Any]:
    sources: dict[str, dict[str, Any]] = {}
    if text is not None and (text["status"] != "not_checked" or text["signs"] or text["ambiguous"]):
        sources["text_signs"] = text
    if vector is not None and (vector["status"] != "not_checked" or vector["evidence"]):
        sources["vector_terminals"] = vector
    directions = {item["direction"] for item in sources.values() if item["direction"] is not None}
    if any(item["status"] == "conflict" or item.get("ambiguous") for item in sources.values()):
        status, direction = "conflict", None
    elif len(directions) == 1:
        status, direction = "supported", next(iter(directions))
    elif len(directions) > 1:
        status, direction = "conflict", None
    else:
        status, direction = "not_checked", None
    return {"status": status, "direction": direction, "sources": sources}


def _leader_paths(
    record: dict[str, Any],
    excluded: set[int],
) -> list[tuple[int, Point2, Point2]]:
    leaders: list[tuple[int, Point2, Point2]] = []
    for path in record["paths"]:
        if (
            path["seqno"] in excluded
            or path.get("type") != "s"
            or path.get("stroke") is None
            or (path.get("width_pt") or 0.0) <= 0.0
        ):
            continue
        subpaths = _stroke_subpaths(path)
        if len(subpaths) != 1:
            continue
        points, curved = subpaths[0]
        if curved or len(points) != 2 or math.dist(points[0], points[1]) <= 1e-6:
            continue
        leaders.append((path["seqno"], points[0], points[1]))
    return leaders


def _connector_markers(
    record: dict[str, Any],
    excluded: set[int],
    maximum_side: float,
) -> list[tuple[tuple[int, ...], Rect]]:
    markers: list[tuple[tuple[int, ...], Rect]] = [((), bbox) for _, bbox in _native_signs(record)]
    triangles: dict[int, Any] = {}
    for path in record["paths"]:
        if path["seqno"] in excluded:
            continue
        items = path.get("items") or []
        if (
            path.get("type") == "f"
            and not path.get("stroke")
            and path.get("fill") is not None
            and len(items) >= 12
            and all(item and item[0] == "l" for item in items)
        ):
            continue
        bounds = _rect(path["bbox_pt"])
        width, height = bounds[2] - bounds[0], bounds[3] - bounds[1]
        if not 0.0 < max(width, height) <= maximum_side:
            continue
        if (path.get("type") in ("f", "fs") and path.get("fill") is not None and len(items) == 3
                and all(item and item[0] == "l" and len(item) >= 3 for item in items)
                and math.dist(items[0][1], items[-1][2]) <= .05 and min(width, height) > 0
                and max(width, height) / min(width, height) >= 1.5):
            triangles[len(markers)] = box(*bounds).buffer(.05)
        markers.append(((path["seqno"],), bounds))

    # Only a narrow filled triangle touching a stroke end is an arrowhead.
    # Index those rare candidates instead of building a tree of every endpoint.
    if not triangles:
        return markers
    tree = STRtree(list(triangles.values()))
    attached: set[int] = set()
    endpoints: list[Point2] = []
    for path in record["paths"]:
        if (path.get("type") not in ("s", "fs") or path.get("stroke") is None
                or (path.get("width_pt") or 0.0) <= 0.0):
            continue
        for line, _ in _stroke_subpaths(path):
            endpoints.extend((line[0], line[-1]))
            if len(endpoints) >= 4096:
                attached.update(tree.query(point_array(endpoints), predicate="intersects")[1])
                endpoints.clear()
        if len(attached) == len(triangles):
            break
    if endpoints:
        attached.update(tree.query(point_array(endpoints), predicate="intersects")[1])
    drop = {index for i, index in enumerate(triangles) if i in attached}
    return [marker for i, marker in enumerate(markers) if i not in drop]


def _terminal_association(
    label_box: Rect,
    wire: _Wire,
    sequence: geometry.PanelSequence,
    threshold: float,
) -> tuple[bool, float]:
    if not wire.points:
        return False, math.inf
    anchor = box(*label_box)
    endpoints = (Point(wire.points[0]), Point(wire.points[-1]))
    endpoint_distance = min(anchor.distance(point) for point in endpoints)
    if len(sequence.panels) >= 2:
        endpoint_distance = min(
            endpoint_distance,
            box(*sequence.panels[0]).distance(anchor),
            box(*sequence.panels[-1]).distance(anchor),
        )
    if endpoint_distance > threshold:
        return False, endpoint_distance
    line = LineString(wire.points)
    total = line.length
    if total <= 1e-9:
        return True, endpoint_distance
    station = line.project(anchor.centroid)
    terminal_reach = max(1.25 * threshold, 0.2 * total)
    return min(station, total - station) <= terminal_reach, endpoint_distance


def _centered_axis_association(
    label_box: Rect,
    wire: _Wire,
    maximum_distance: float,
) -> tuple[bool, bool]:
    width, height = label_box[2] - label_box[0], label_box[3] - label_box[1]
    if width >= 1.15 * height:
        axis = 0
    elif height >= 1.15 * width:
        axis = 1
    else:
        return False, False
    center = ((label_box[0] + label_box[2]) / 2, (label_box[1] + label_box[3]) / 2)
    route_min = min(point[axis] for point in wire.points)
    route_max = max(point[axis] for point in wire.points)
    box_min, box_max = label_box[axis], label_box[axis + 2]
    aligned = False
    centered = False
    caption = box(*label_box)
    for start, end in zip(wire.points, wire.points[1:]):
        dx, dy = end[0] - start[0], end[1] - start[1]
        length = math.hypot(dx, dy)
        if length <= 1e-9:
            continue
        angle = abs(math.degrees(math.atan2(dy, dx))) % 180.0
        horizontal = angle <= 15.0 or angle >= 165.0
        vertical = abs(angle - 90.0) <= 15.0
        if (axis == 0 and not horizontal) or (axis == 1 and not vertical):
            continue
        if LineString((start, end)).distance(caption) > maximum_distance:
            continue
        aligned = True
        segment_min = min(start[axis], end[axis])
        segment_max = max(start[axis], end[axis])
        overlap = max(0.0, min(segment_max, box_max) - max(segment_min, box_min))
        if (
            overlap >= 0.35 * (box_max - box_min)
            and route_min <= center[axis] <= route_max
        ):
            centered = True
    return centered, aligned


def _label_pair_evidence(
    label_index: int,
    label: _Label,
    wire_index: int,
    wire: _Wire,
    sequence: geometry.PanelSequence,
    *,
    line: LineString,
    leaders: list[tuple[int, Point2]],
    markers: list[tuple[tuple[int, ...], Rect]],
) -> _LabelEvidence | None:
    threshold = _label_threshold(label)
    strong_threshold = label.strong_threshold
    caption = box(*label.bbox)
    distance = line.distance(caption)
    if distance > threshold and not leaders:
        return None

    declared_count = label.count
    evidence: list[str] = []
    leader_seqnos = [
        seqno
        for seqno, target in leaders
        if Point(target).distance(line) <= threshold
        or min(Point(target).distance(Point(point)) for point in (wire.points[0], wire.points[-1])) <= threshold
    ]
    if leader_seqnos:
        evidence.append("direct_leader")

    terminal, _ = _terminal_association(label.bbox, wire, sequence, strong_threshold)
    if terminal:
        evidence.append("terminal_endpoint")

    hull = line.convex_hull
    enclosed = (
        hull.geom_type == "Polygon"
        and hull.buffer(1e-6).covers(caption.centroid)
        and distance <= strong_threshold
    )
    if enclosed:
        evidence.append("fold_enclosure")

    centered, axis_aligned = _centered_axis_association(label.bbox, wire, strong_threshold)
    if axis_aligned:
        evidence.append("text_axis")
    if centered:
        evidence.append("centered_axis_span")

    endpoint_marker = False
    if wire.points and markers:
        extremes: list[Any] = [Point(wire.points[0]), Point(wire.points[-1])]
        if len(sequence.panels) >= 2:
            extremes.extend((box(*sequence.panels[0]), box(*sequence.panels[-1])))
        for _, marker in markers:
            if box(*marker).distance(caption) > strong_threshold:
                continue
            if any(box(*marker).distance(extreme) <= strong_threshold for extreme in extremes):
                endpoint_marker = True
                evidence.append("endpoint_symbol_or_connector")
                break

    if leader_seqnos:
        tier = 0
    elif endpoint_marker:
        tier = 1
    elif centered:
        tier = 2
    elif enclosed:
        tier = 3
    elif terminal:
        tier = 4
    else:
        tier = None
    if declared_count is not None and declared_count != len(sequence.panels):
        return _LabelEvidence(
            label_index,
            wire_index,
            distance,
            tier,
            tuple(evidence + ["declared_count_mismatch"]),
            "count_conflict",
        )
    return _LabelEvidence(label_index, wire_index, distance, tier, tuple(evidence), None)


def _injective_solutions(edges: dict[int, list[int]], limit: int = 2) -> list[dict[int, int]]:
    order = sorted(edges, key=lambda label: (len(edges[label]), label))
    if not order or any(not edges[label] for label in order):
        return []
    solutions: list[dict[int, int]] = []
    assignment: dict[int, int] = {}

    def search(position: int, used: set[int]) -> None:
        if len(solutions) >= limit:
            return
        if position == len(order):
            solutions.append(dict(assignment))
            return
        label_index = order[position]
        for wire_index in edges[label_index]:
            if wire_index in used:
                continue
            used.add(wire_index)
            assignment[label_index] = wire_index
            search(position + 1, used)
            assignment.pop(label_index)
            used.remove(wire_index)
            if len(solutions) >= limit:
                return

    search(0, set())
    return solutions


def _rect_overlap_area(left: Rect, right: Rect) -> float:
    width = min(left[2], right[2]) - max(left[0], right[0])
    height = min(left[3], right[3]) - max(left[1], right[1])
    return max(0.0, width) * max(0.0, height)


def _relax_same_code_segments(
    labels: list[_Label],
    valid: list[tuple[int, _Wire, geometry.PanelSequence]],
    evidence_by_label: dict[int, list[_LabelEvidence]],
) -> tuple[dict[int, list[_LabelEvidence]], dict[int, list[_LabelEvidence]]] | None:
    """Relax a count only when same-code labels cover independent total segments."""
    panels_by_wire = {wire_index: sequence.panels for wire_index, _, sequence in valid}
    grouped: dict[tuple[str, int], list[int]] = defaultdict(list)
    for label_index, label in enumerate(labels):
        if label.count is not None:
            grouped[(label.code, label.count)].append(label_index)

    allowed: set[tuple[int, int]] = set()
    for (_, declared_count), label_indices in grouped.items():
        if len(label_indices) < 2:
            continue
        edges: dict[int, list[int]] = {}
        for label_index in label_indices:
            wire_indices = sorted(
                {
                    evidence.wire_index
                    for evidence in evidence_by_label.get(label_index, [])
                    if evidence.tier is not None
                    and evidence.reason in (None, "count_conflict")
                }
            )
            if wire_indices:
                edges[label_index] = wire_indices
        if len(edges) != len(label_indices):
            continue
        for solution in _injective_solutions(edges, limit=64):
            wires = list(solution.values())
            if sum(len(panels_by_wire[wire_index]) for wire_index in wires) != declared_count:
                continue
            independent = all(
                _rect_overlap_area(left, right) <= 1e-6
                for index, left_wire in enumerate(wires)
                for right_wire in wires[index + 1 :]
                for left in panels_by_wire[left_wire]
                for right in panels_by_wire[right_wire]
            )
            if not independent:
                continue
            has_mismatch = any(
                evidence.reason == "count_conflict"
                for label_index, wire_index in solution.items()
                for evidence in evidence_by_label[label_index]
                if evidence.wire_index == wire_index
            )
            if has_mismatch:
                allowed.update(solution.items())

    if not allowed:
        return None
    relaxed_by_label: dict[int, list[_LabelEvidence]] = defaultdict(list)
    relaxed_by_wire: dict[int, list[_LabelEvidence]] = defaultdict(list)
    for label_index, rows in evidence_by_label.items():
        for evidence in rows:
            if (label_index, evidence.wire_index) in allowed and evidence.reason == "count_conflict":
                evidence = replace(
                    evidence,
                    evidence=tuple(evidence.evidence + ("same_code_segment_total",)),
                    reason=None,
                )
            relaxed_by_label[label_index].append(evidence)
            relaxed_by_wire[evidence.wire_index].append(evidence)
    return relaxed_by_label, relaxed_by_wire


def _unresolved(
    reason: str,
    wire: _Wire,
    panels: list[Rect],
    labels: Sequence[_Label] = (),
    *,
    code: str | None = None,
    details: dict[str, Any] | None = None,
) -> UnresolvedRoute:
    label_items = list(labels)
    details = dict(details or {})
    if label_items and "label_candidates" not in details:
        details["label_candidates"] = [
            {
                "code": label.code,
                "text": label.text,
                "bbox": list(label.bbox),
                "seqnos": list(label.seqnos),
            }
            for label in label_items
        ]
    polylines = list(wire.polylines) or ([wire.points] if wire.points else [])
    rectangles = [panel for panel in panels if panel != (0.0, 0.0, 0.0, 0.0)]
    rectangles.extend(rect for path in polylines for rect in [_path_bbox(path)])
    rectangles.extend(label.bbox for label in label_items)
    return UnresolvedRoute(
        reason=reason,
        bbox=_union_rects(rectangles),
        panels=list(panels),
        seqnos=list(wire.seqnos),
        code=code,
        label_bboxes=[label.bbox for label in label_items],
        polylines=polylines,
        details=details,
    )


def _empty_geometry() -> dict[str, Any]:
    return {
        "passages": [],
        "grazing": [],
        "interpretations": [],
        "ambiguous": False,
        "center_distance_is_clue_only": True,
    }


def _wire_geometry(wire: _Wire, panels: STRtree) -> dict[str, Any]:
    if wire.points:
        return wiring_geometry.analyze_route(wire.points, panels)
    analyses = [wiring_geometry.analyze_route(path, panels) for path in wire.polylines if len(path) >= 2]
    if not analyses:
        return _empty_geometry()
    if len(analyses) == 1:
        return analyses[0]
    passages = [
        {**passage, "branch_index": branch_index}
        for branch_index, analysis in enumerate(analyses)
        for passage in analysis["passages"]
    ]
    grazing = [
        {**touch, "branch_index": branch_index}
        for branch_index, analysis in enumerate(analyses)
        for touch in analysis["grazing"]
    ]
    interpretations = [
        {
            **interpretation,
            "id": f"branch_{branch_index}:{interpretation['id']}",
            "branch_index": branch_index,
        }
        for branch_index, analysis in enumerate(analyses)
        for interpretation in analysis["interpretations"]
    ]
    return {
        "passages": passages,
        "grazing": grazing,
        "interpretations": interpretations,
        "ambiguous": True,
        "center_distance_is_clue_only": True,
        "branches": analyses,
    }


def _add_wire_relations(wires: Sequence[_Wire], retained: dict[int, dict[str, Any]]) -> None:
    if not retained:
        return
    flat: list[list[Point2]] = []
    groups: list[str] = []
    for wire_index, wire in enumerate(wires):
        paths = [wire.points] if wire.points else wire.polylines
        for path in paths:
            if len(path) >= 2:
                flat.append(path)
                groups.append(str(wire_index))
    relations = wiring_geometry.wire_relations(
        flat, groups=groups, tolerance=_JOIN_TOLERANCE, focus={str(k) for k in retained},
    )
    for item in relations:
        for index in {int(item["left"]), int(item["right"])}:
            if index in retained:
                retained[index]["relations"].append(item)


def _wire_contention(
    valid: list[tuple[int, _Wire, geometry.PanelSequence]],
) -> dict[int, list[dict[str, Any]]]:
    identifiers = [str(wire_index) for wire_index, _, _ in valid]
    conflicts = wiring_geometry.panel_contention(
        [sequence.panels for _, _, sequence in valid],
        route_ids=identifiers,
    )
    result: dict[int, list[dict[str, Any]]] = {wire_index: [] for wire_index, _, _ in valid}
    for conflict in conflicts:
        result[int(conflict["left"])].append(conflict)
        result[int(conflict["right"])].append(conflict)
    return result


def _is_filled_route(wire: _Wire) -> bool:
    return bool(wire.style) and wire.style[0] == "fill"


def _is_simple_straight_stroke(wire: _Wire) -> bool:
    return len(wire.points) == 2 and bool(wire.style) and wire.style[0] != "fill"


def _mostly_outside_panels(wire: _Wire, sequence: geometry.PanelSequence) -> bool:
    if len(sequence.panels) < 2 or not sequence.hits:
        return False
    length = geometry.path_length(wire.points)
    covered = sum(max(0.0, hit.exit - hit.entry) for hit in sequence.hits)
    uncovered = max(0.0, length - covered)
    longest_side = max(max(rect[2] - rect[0], rect[3] - rect[1]) for rect in sequence.panels)
    return uncovered > covered and uncovered > 8.0 * longest_side


def _centered_panel_passages(
    wire: _Wire,
    sequence: geometry.PanelSequence,
    outlines: STRtree,
) -> bool:
    line = LineString(wire.points)
    centered = 0
    for hit in sequence.hits:
        shape = outlines.geometries[hit.panel_index]
        if shape.geom_type != "Polygon":
            continue
        exterior = list(shape.exterior.coords)
        minor = min(Point(left).distance(Point(right)) for left, right in zip(exterior, exterior[1:]))
        if line.distance(shape.centroid) <= max(0.5, 0.3 * minor):
            centered += 1
    return centered >= min(2, len(sequence.hits))


def inspect_record(record: dict[str, Any], page_number: int, *, identified_only: bool = False) -> WiringObservation:
    """The verifier only consumes unresolved candidates with both a code and panel geometry."""
    if isinstance(page_number, bool) or not isinstance(page_number, int) or page_number < 1:
        raise ValueError("page_number must be a positive 1-based integer")
    labels = _labels(record)
    if identified_only and not labels:
        return WiringObservation([], [])
    if labels and labels[0].count:
        from .printed_array import observe as original_grid
        observation = original_grid(record, labels)
        if observation is not None:
            return observation
    tilted = any(label.source == "rotated" for label in labels)
    panels, _, components = _partition_contours(record, labels=labels)
    if identified_only and not panels:
        return WiringObservation([], [])
    if tilted and panels:
        areas = [panel.outline.area if panel.outline is not None else _area(panel.rect) for panel in panels]
        typical = median(areas)
        panels = [panel for panel, area in zip(panels, areas) if typical * .75 <= area <= typical * 1.25]
    panel_rects = [panel.rect for panel in panels]
    panel_index = geometry.PanelIndex([panel.outline or panel.rect for panel in panels])
    has_oblique = any(p.outline is not None for p in panels)
    panel_by_bounds = {
        bounds: panel for bounds, panel in zip(panel_index.panels, panels, strict=True)
    }

    def panel_outlines(members: Sequence[Rect]) -> list[list[list[float]]] | None:
        result = []
        for member in members:
            panel = panel_by_bounds[member]
            outline = panel.outline
            if outline is None:
                return None
            result.append([[float(x), float(y)] for x, y in outline.exterior.coords[:-1]])
        return result

    panel_seqnos = {seqno for panel in panels for seqno in panel.seqnos}
    outlines = STRtree(panel_index.full_boxes)
    topology_by_wire: dict[int, dict[str, Any]] = {}

    def wire_topology(index):
        wire = components[index]
        return topology_by_wire.setdefault(index, {
            "joined_sequences": list(wire.seqnos) if wire.reason is None and len(wire.seqnos) > 1 else [],
            "relations": [],
        })

    captions = [box(*label.bbox) for label in labels]
    label_index_tree = STRtree(captions)
    reach = max(map(_label_threshold, labels), default=0.0)

    def nearby_labels(points):
        if not points:
            return []
        line = LineString(points)
        candidates = sorted(label_index_tree.query(line, predicate="dwithin", distance=reach))
        distances = [(line.distance(captions[i]), labels[i]) for i in candidates]
        return sorted(((d, label) for d, label in distances if d <= _label_threshold(label)),
                      key=lambda pair: pair[0])

    unresolved: list[UnresolvedRoute] = []
    topology: list[tuple[int, _Wire, geometry.PanelSequence]] = []
    for wire_index, wire in enumerate(components):
        sequence = (
            panel_index.ordered_panels(wire.points)
            if wire.points
            else geometry.PanelSequence([], [], "no_panels")
        )
        if tilted and wire.reason is None and sequence.reason is None and _mostly_outside_panels(wire, sequence):
            continue
        if (
            tilted and wire.reason is None
            and sequence.reason is None
            and not _centered_panel_passages(wire, sequence, outlines)
        ):
            continue
        if wire.reason is not None:
            close = nearby_labels(wire.points)
            if identified_only and (not sequence.panels or len(close) != 1):
                continue
            unresolved.append(
                _unresolved(
                    wire.reason,
                    wire,
                    sequence.panels,
                    [label for _, label in close],
                    code=close[0][1].code if len(close) == 1 else None,
                    details={
                        "geometry": _wire_geometry(wire, outlines),
                        "wire_topology": wire_topology(wire_index),
                    },
                )
            )
            continue
        if sequence.reason is not None and sequence.reason != "no_panels":
            close = nearby_labels(wire.points)
            if identified_only and (not sequence.panels or len(close) != 1):
                continue
            unresolved.append(
                _unresolved(
                    sequence.reason,
                    wire,
                    sequence.panels,
                    [label for _, label in close],
                    code=close[0][1].code if len(close) == 1 else None,
                    details={
                        **{f"order_{index}": hit.order for index, hit in enumerate(sequence.hits)},
                        "geometry": _wire_geometry(wire, outlines),
                        "wire_topology": wire_topology(wire_index),
                    },
                )
            )
            continue
        topology.append((wire_index, wire, sequence))

    valid = [(wire_index, wire, sequence) for wire_index, wire, sequence in topology if len(sequence.panels) >= 2]
    incomplete = [(wire_index, wire, sequence) for wire_index, wire, sequence in topology if len(sequence.panels) < 2]

    label_seqnos = {seqno for label in labels for seqno in label.seqnos}
    excluded_paths = panel_seqnos | label_seqnos | {
        seqno for wire in components for seqno in wire.seqnos
    }
    leader_paths = _leader_paths(record, excluded_paths) if valid and labels else []
    leader_tree = STRtree([MultiPoint([a, b]) for _, a, b in leader_paths])
    maximum_side = max([12.0, *(2.0 * label.text_size for label in labels)])
    markers = _connector_markers(record, excluded_paths, maximum_side) if valid and labels else []
    if tilted:
        # A narrow filled dash surrounded by a retraced outline is a mark on the
        # cable, not two independent endpoint symbols beside a different label.
        multiplicity = Counter(b for _, b in markers)
        markers = [(seqs, b) for seqs, b in markers
                   if not seqs or multiplicity[b] == 1 or min(b[2] - b[0], b[3] - b[1]) >= 1]
    marker_tree = STRtree([box(*bounds) for _, bounds in markers])
    wire_lines = {wire_index: LineString(wire.points) for wire_index, wire, _ in valid}

    wire_tree = STRtree(list(wire_lines.values()))
    evidence_by_label: dict[int, list[_LabelEvidence]] = defaultdict(list)
    evidence_by_wire: dict[int, list[_LabelEvidence]] = defaultdict(list)
    for label_index, label in enumerate(labels):
        height = label.text_size
        expanded = box(
            label.bbox[0] - max(2.0, 0.25 * height),
            label.bbox[1] - max(2.0, 0.25 * height),
            label.bbox[2] + max(2.0, 0.25 * height),
            label.bbox[3] + max(2.0, 0.25 * height),
        )
        label_leaders: list[tuple[int, Point2]] = []
        for idx in sorted(leader_tree.query(expanded, predicate="dwithin", distance=1e-6)):
            seqno, first, second = leader_paths[idx]
            first_gap, second_gap = expanded.distance(Point(first)), expanded.distance(Point(second))
            if min(first_gap, second_gap) <= 1e-6 < max(first_gap, second_gap):
                target = second if first_gap <= second_gap else first
                label_leaders.append((seqno, target))
        near_markers = [
            markers[i]
            for i in sorted(marker_tree.query(captions[label_index], predicate="dwithin", distance=label.strong_threshold))
        ]
        # Distant captions are eligible only via an explicit leader. Keep original wire order.
        candidates = range(len(valid)) if label_leaders else sorted(
            wire_tree.query(captions[label_index], predicate="dwithin", distance=_label_threshold(label)))
        for i in candidates:
            wire_index, wire, sequence = valid[i]
            evidence = _label_pair_evidence(
                label_index,
                label,
                wire_index,
                wire,
                sequence,
                line=wire_lines[wire_index],
                leaders=label_leaders,
                markers=near_markers,
            )
            if evidence is not None:
                evidence_by_label[label_index].append(evidence)
                evidence_by_wire[wire_index].append(evidence)

    relaxed = _relax_same_code_segments(labels, valid, evidence_by_label)
    if relaxed is not None:
        evidence_by_label, evidence_by_wire = relaxed

    graph: dict[int, list[int]] = {}
    panels_by_wire = {wire_index: len(sequence.panels) for wire_index, _, sequence in valid}
    for label_index, rows in evidence_by_label.items():
        tiered = [item for item in rows if item.reason is None and item.tier is not None]
        if not tiered:
            continue
        best_tier = min(item.tier for item in tiered if item.tier is not None)
        best = [item for item in tiered if item.tier == best_tier]
        if len(best) > 1 and labels[label_index].source == "rotated" and best_tier in (1, 2):
            crossing = [item for item in best if item.distance == 0 and "centered_axis_span" in item.evidence]
            if len(crossing) == 1:
                best = crossing
        if len(best) > 1 and best_tier == 2 and all("centered_axis_span" in item.evidence for item in best):
            best_distance = min(item.distance for item in best)
            tolerance = max(0.1, 0.1 * best_distance)
            closest = [item for item in best if item.distance <= best_distance + tolerance]
            closest_ids = {item.wire_index for item in closest}
            other_ids = {item.wire_index for item in best} - closest_ids
            closest_counts = {panels_by_wire[wire_index] for wire_index in closest_ids}
            other_counts = {panels_by_wire[wire_index] for wire_index in other_ids}
            if (
                len(closest) < len(best)
                and len(closest_counts) == 1
                and len(other_counts) == 1
                and min(closest_counts) > max(other_counts)
            ):
                best = closest
        graph[label_index] = [item.wire_index for item in best]

    adjacency: dict[tuple[str, int], set[tuple[str, int]]] = defaultdict(set)
    for label_index, wire_indices in graph.items():
        for wire_index in wire_indices:
            adjacency[("label", label_index)].add(("wire", wire_index))
            adjacency[("wire", wire_index)].add(("label", label_index))

    selected_labels: dict[int, _Label]
    selected_labels = {}
    selected_label_wires: dict[int, int] = {}
    ambiguity_by_wire: dict[int, dict[str, Any]] = {}
    seen: set[tuple[str, int]] = set()
    for label_index in sorted(graph):
        root = ("label", label_index)
        if root in seen:
            continue
        pending = [root]
        nodes: set[tuple[str, int]] = set()
        while pending:
            node = pending.pop()
            if node in nodes:
                continue
            nodes.add(node)
            pending.extend(adjacency[node] - nodes)
        seen.update(nodes)
        component_labels = sorted(node[1] for node in nodes if node[0] == "label")
        component_wires = sorted(node[1] for node in nodes if node[0] == "wire")
        edges = {
            li: [wi for wi in graph[li] if wi in component_wires]
            for li in component_labels
        }
        solutions = _injective_solutions(edges)
        if len(solutions) == 1:
            for li, wi in solutions[0].items():
                selected_labels[wi] = labels[li]
                selected_label_wires[li] = wi
            continue
        group = {
            "labels": component_labels,
            "wires": component_wires,
            "solution_count": len(solutions),
            "constraint": "one_to_one_with_confirming_evidence",
        }
        for wire_index in component_wires:
            ambiguity_by_wire[wire_index] = group

    def label_payload(evidence: _LabelEvidence) -> dict[str, Any]:
        label = labels[evidence.label_index]
        return {
            "code": label.code,
            "text": label.text,
            "bbox": list(label.bbox),
            "seqnos": list(label.seqnos),
            "declared_count": label.count,
            "distance": round(evidence.distance, 6),
            "tier": evidence.tier,
            "evidence": list(evidence.evidence),
            "reason": evidence.reason,
        }

    contention_by_wire = _wire_contention(
        [item for item in valid if item[0] in selected_labels or item[0] in ambiguity_by_wire]
    )

    def wire_payload(wire_index: int) -> dict[str, Any]:
        wire = components[wire_index]
        return {
            "seqnos": list(wire.seqnos),
            "bbox": list(_path_bbox(wire.points) if wire.points else _union_rects(
                _path_bbox(path) for path in wire.polylines
            )),
            "layout": list(wire.style),
        }

    valid_for_direction = [
        (wire_index, wire, sequence)
        for wire_index, wire, sequence in valid
        if wire_index in selected_labels
    ]
    wire_slots = {wire_index: index for index, (wire_index, _, _) in enumerate(valid_for_direction)}
    text_details = _text_direction_details(
        record,
        [wire for _, wire, _ in valid_for_direction],
    )
    vector_details = _vector_direction_details(
        record,
        page_number,
        [wire for _, wire, _ in valid_for_direction],
        [sequence.panels for _, _, sequence in valid_for_direction],
    )

    routes: list[Route] = []
    for wire_index, wire, sequence in valid_for_direction:
        label = selected_labels[wire_index]
        slot = wire_slots[wire_index]
        polarity = _polarity_evidence(text_details.get(slot), vector_details.get(slot))
        direction = polarity["direction"]
        points = list(wire.points)
        members = list(sequence.panels)
        seqnos = list(wire.seqnos)
        directed = direction is not None
        if direction == "reverse":
            points.reverse()
            members.reverse()
            seqnos.reverse()
        route_geometry = wiring_geometry.analyze_route(points, outlines)
        counted_array = None
        if not directed and route_geometry.get("ambiguous"):
            proof_geometry = wiring_geometry.analyze_route(points, members)
            counted_array = wiring_geometry.counted_array_proof(
                proof_geometry, members, panel_rects, points
            )
        bbox = _union_rects([label.bbox, _path_bbox(points), *members])
        route_evidence: dict[str, Any] = {
            "label_text": label.text,
            "geometry": {
                **route_geometry,
                "contention": list(contention_by_wire.get(wire_index, [])),
                "wire_topology": wire_topology(wire_index),
            },
            "polarity": polarity,
        }
        outlines_payload = panel_outlines(members) if has_oblique else None
        if outlines_payload is not None:
            route_evidence["panel_outlines"] = outlines_payload
        if counted_array is not None:
            route_evidence["counted_array"] = counted_array
        routes.append(
            Route(
                code=label.code,
                bbox=bbox,
                panels=members,
                directed=directed,
                seqnos=seqnos,
                label_bbox=label.bbox,
                polyline=points,
                evidence=route_evidence,
            )
        )

    wire_by_index = {wire_index: wire for wire_index, wire, _ in valid}
    sequence_by_wire = {wire_index: sequence for wire_index, _, sequence in valid}
    for wire_index, wire, sequence in valid:
        if wire_index in selected_labels:
            continue
        wire_evidence = sorted(evidence_by_wire.get(wire_index, []), key=lambda item: item.label_index)
        if (
            _is_simple_straight_stroke(wire)
            and wire_evidence
            and all(
                item.label_index in selected_label_wires
                and _is_filled_route(wire_by_index[selected_label_wires[item.label_index]])
                and len(sequence.panels)
                < len(sequence_by_wire[selected_label_wires[item.label_index]].panels)
                for item in wire_evidence
            )
        ):
            continue
        ambiguous = ambiguity_by_wire.get(wire_index)
        if ambiguous is not None:
            reason = "ambiguous_label"
        elif any(item.reason == "count_conflict" for item in wire_evidence):
            reason = "count_conflict"
        elif any(item.tier is None and item.reason is None for item in wire_evidence):
            reason = "unbound_label"
        elif wire_evidence:
            reason = "ambiguous_label"
        else:
            reason = "missing_label"
        labels_here = [labels[item.label_index] for item in wire_evidence]
        codes = {label.code for label in labels_here}
        if identified_only and len(codes) != 1:
            strong = {
                labels[item.label_index].code
                for item in wire_evidence
                if {"fold_enclosure", "centered_axis_span"} <= set(item.evidence)
            }
            if len(sequence.panels) < 2 or len(strong) != 1:
                continue
        details: dict[str, Any] = {
            "label_candidates": [label_payload(item) for item in wire_evidence],
            "competing_routes": [],
            "geometry": {
                **_wire_geometry(wire, outlines),
                "contention": list(contention_by_wire.get(wire_index, [])),
                "wire_topology": wire_topology(wire_index),
            },
        }
        if ambiguous is not None:
            details.update(
                {
                    "constraint": ambiguous["constraint"],
                    "solution_count": ambiguous["solution_count"],
                    "competing_routes": [
                        wire_payload(other)
                        for other in ambiguous["wires"]
                        if other != wire_index
                    ],
                }
            )
        unresolved.append(
            _unresolved(
                reason,
                wire,
                sequence.panels,
                labels_here,
                code=next(iter(codes)) if len(codes) == 1 else None,
                details=details,
            )
        )

    endpoints = [MultiPoint([part.points[0], part.points[-1]]) for _, part, _ in incomplete]
    endpoint_tree = STRtree(endpoints)
    for slot, (wire_index, wire, sequence) in enumerate(incomplete):
        if identified_only and not sequence.panels:
            continue
        near_labels = nearby_labels(wire.points)
        if identified_only and not near_labels:
            continue
        neighbours = endpoint_tree.query(endpoints[slot], predicate="dwithin", distance=20.0)
        paired_routes = [list(incomplete[i][1].seqnos) for i in sorted(neighbours)
                         if i != slot and incomplete[i][1].style == wire.style]
        if not near_labels and not paired_routes:
            continue
        unresolved.append(
            _unresolved(
                "jump_or_gap" if paired_routes else "jump_or_incomplete",
                wire,
                sequence.panels,
                [label for _, label in near_labels],
                code=near_labels[0][1].code if near_labels else None,
                details={
                    "label_candidates": [
                        {
                            "code": label.code,
                            "text": label.text,
                            "bbox": list(label.bbox),
                            "seqnos": list(label.seqnos),
                            "distance": round(distance, 6),
                        }
                        for distance, label in near_labels
                    ],
                    "competing_routes": paired_routes,
                    "geometry": _wire_geometry(wire, outlines),
                    "wire_topology": wire_topology(wire_index),
                },
            )
        )

    _add_wire_relations(components, topology_by_wire)
    routes.sort(key=lambda route: (min(route.seqnos, default=-1), route.bbox[1], route.bbox[0], route.code))
    unresolved.sort(
        key=lambda item: (min(item.seqnos, default=-1), item.bbox[1], item.bbox[0], item.reason)
    )
    return WiringObservation(routes, unresolved)


def inspect(page: pymupdf.Page) -> WiringObservation:
    """Return unique routes and separate unresolved route candidates for one PDF page."""
    if not isinstance(page, pymupdf.Page):
        raise TypeError("wiring.inspect expects a pymupdf.Page")
    return inspect_record(pdf_page(page, True), page.number + 1)


def observe(page: pymupdf.Page) -> list[Route]:
    """Return uniquely observed routes for one PDF page."""
    return inspect(page).routes
