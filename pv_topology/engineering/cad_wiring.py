"""Recover conservative string routes from native CAD geometry and labels."""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from itertools import pairwise
from math import dist, floor
import re
from typing import Any, Iterable, Mapping, Sequence
from unicodedata import normalize

from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

from pv_topology.extract.semantics import (
    SemanticProfile,
    is_string_label,
    resolve_profile,
)
from . import geometry, wiring_geometry
from .cad import CadScene


CAD_WIRING_RULES = "cad-wiring/2"
Rect = tuple[float, float, float, float]
Point2 = tuple[float, float]

_COUNT_SUFFIX = re.compile(r"^(?P<code>.+?)\s*\((?P<count>\d+)\s*(?:块)?\)$")
_POSITIVE = {"+", "＋", "正", "正极", "positive", "pos"}
_NEGATIVE = {"-", "−", "－", "负", "负极", "negative", "neg"}


@dataclass(frozen=True)
class CadWiringRoute:
    """One physically located CAD string route."""

    code: str
    bbox: Rect
    panels: list[Rect]
    directed: bool
    seqnos: list[int] = field(default_factory=list)
    label_bbox: Rect | None = None
    polyline: list[Point2] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    @property
    def edges(self) -> list[tuple[Rect, Rect]]:
        return list(zip(self.panels, self.panels[1:]))


@dataclass(frozen=True)
class CadUnresolvedRoute:
    """A route-shaped CAD observation that cannot be confirmed safely."""

    reason: str
    bbox: Rect
    panels: list[Rect]
    seqnos: list[int] = field(default_factory=list)
    code: str | None = None
    label_bboxes: list[Rect] = field(default_factory=list)
    polylines: list[list[Point2]] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class CadWiringObservation:
    routes: list[CadWiringRoute]
    unresolved: list[CadUnresolvedRoute]
    rules: str = CAD_WIRING_RULES
    layout: str = ""


@dataclass(frozen=True)
class _Panel:
    bbox: Rect
    outline: Polygon
    handle: str
    entity_id: str
    instance_id: str
    occurrence_id: str
    view_id: str
    layer: str

    @property
    def physical_id(self) -> tuple[str, str]:
        return self.instance_id, self.entity_id


@dataclass(frozen=True)
class _Fragment:
    points: list[Point2]
    handle: str
    entity_id: str
    instance_id: str
    occurrence_id: str
    layer: str

    @property
    def physical_id(self) -> tuple[str, str]:
        return self.instance_id, self.entity_id


@dataclass(frozen=True)
class _Label:
    code: str
    raw: str
    count: int | None
    bbox: Rect
    anchor: Point2
    handle: str
    entity_id: str
    occurrence_id: str
    height: float


@dataclass
class _Proposal:
    polyline: list[Point2]
    panels: list[_Panel]
    fragments: list[_Fragment]
    view_id: str
    reason: str | None = None
    label: _Label | None = None
    directed: bool = False
    polarity: dict[str, Any] = field(default_factory=lambda: {"status": "not_checked", "signs": []})
    geometry: dict[str, Any] = field(default_factory=dict)

    @property
    def physical_key(self) -> tuple[tuple[str, str], ...]:
        return tuple(sorted({fragment.physical_id for fragment in self.fragments}
                            | {panel.physical_id for panel in self.panels}))

    @property
    def bbox(self) -> Rect:
        return _bbox([*self.polyline, *(point for panel in self.panels for point in (
            (panel.bbox[0], panel.bbox[1]), (panel.bbox[2], panel.bbox[3]),
        ))])


@dataclass
class _BoundCandidate:
    code: str
    proposal: _Proposal


def _clean(value: float) -> float:
    rounded = round(float(value), 9)
    return 0.0 if rounded == 0 else rounded


def _bbox(points: Iterable[Sequence[float]]) -> Rect:
    values = [(float(point[0]), float(point[1])) for point in points]
    if not values:
        return 0.0, 0.0, 0.0, 0.0
    return (
        _clean(min(point[0] for point in values)),
        _clean(min(point[1] for point in values)),
        _clean(max(point[0] for point in values)),
        _clean(max(point[1] for point in values)),
    )


def _scene_tolerance(scene: CadScene) -> float:
    x0, y0, x1, y1 = scene.bounds
    return max(1e-7, max(abs(x1 - x0), abs(y1 - y0), 1.0) * 1e-7)


def _overlap(left: Sequence[float], right: Sequence[float], tolerance: float = 0.0) -> bool:
    return not (
        left[2] < right[0] - tolerance or right[2] + tolerance < left[0]
        or left[3] < right[1] - tolerance or right[3] + tolerance < left[1]
    )


def _clean_points(points: Iterable[Sequence[float]], tolerance: float) -> list[Point2]:
    result: list[Point2] = []
    for point in points:
        value = (_clean(point[0]), _clean(point[1]))
        if not result or dist(result[-1], value) > tolerance:
            result.append(value)
    return result


def _panel_metadata(primitive: Mapping[str, Any], outline: Polygon) -> _Panel:
    left, bottom, right, top = primitive["bbox"]
    return _Panel(
        bbox=(left, bottom, right, top),
        outline=outline,
        handle=str(primitive["handle"]),
        entity_id=str(primitive["entity_id"]),
        instance_id=str(primitive["instance_id"]),
        occurrence_id=str(primitive["occurrence_id"]),
        view_id=str(primitive["view_id"]),
        layer=str(primitive.get("layer") or ""),
    )


def _panels(primitives: list[dict[str, Any]], tolerance: float) -> list[_Panel]:
    candidates: dict[str, _Panel] = {}
    for primitive in primitives:
        if not primitive.get("closed") or primitive["entity_type"] not in {"LWPOLYLINE", "POLYLINE"}:
            continue
        points = _clean_points(primitive["points"], tolerance)
        if len(points) not in (4, 5):
            continue
        bbox = tuple(float(value) for value in primitive["bbox"])
        if bbox[2] - bbox[0] <= tolerance or bbox[3] - bbox[1] <= tolerance:
            continue
        outline = Polygon(points)
        if not outline.is_valid or outline.area <= 0:
            continue
        panel = _panel_metadata(primitive, outline)
        candidates.setdefault(panel.occurrence_id, panel)
    values = list(candidates.values())
    shapes = [panel.outline for panel in values]
    tree = STRtree(shapes)
    areas = [shape.area for shape in shapes]
    containers = {
        values[i].occurrence_id for i, outer in enumerate(shapes)
        if any(areas[i] > areas[j] * 1.001 for j in tree.query(outer, predicate="covers"))
    }

    def template(panel):
        edges = pairwise(panel.outline.exterior.coords)
        return panel.layer, tuple(sorted(round(dist(a, b), 6) for a, b in edges))

    # A repeated module outline may enclose an unrelated block symbol. Keep both
    # candidates so a wire actually crossing both cannot acquire a unique owner.
    standalone = {template(panel) for panel in values if panel.occurrence_id not in containers}
    return sorted(
        (panel for panel in values if panel.occurrence_id not in containers or template(panel) in standalone),
        key=lambda panel: (panel.bbox[0], panel.bbox[1], panel.occurrence_id),
    )


def _fragments(primitives: list[dict[str, Any]], tolerance: float) -> list[_Fragment]:
    result: list[_Fragment] = []
    seen: set[str] = set()
    for primitive in primitives:
        if primitive.get("closed") or "path" not in primitive.get("kinds", ()):
            continue
        if primitive.get("kind") == "text" or primitive.get("block_path"):
            continue
        points = _clean_points(primitive.get("points") or (), tolerance)
        if len(points) < 2:
            continue
        occurrence_id = str(primitive["occurrence_id"])
        if occurrence_id in seen:
            continue
        seen.add(occurrence_id)
        result.append(_Fragment(
            points=points,
            handle=str(primitive["handle"]),
            entity_id=str(primitive["entity_id"]),
            instance_id=str(primitive["instance_id"]),
            occurrence_id=occurrence_id,
            layer=str(primitive.get("layer") or ""),
        ))
    return result


def _endpoint_nodes(fragments: list[_Fragment], tolerance: float) -> tuple[list[Point2], dict[int, list[tuple[int, int]]]]:
    nodes: list[Point2] = []
    buckets: dict[tuple[int, int], list[int]] = defaultdict(list)
    endpoints: dict[int, list[tuple[int, int]]] = defaultdict(list)
    scale = max(tolerance, 1e-12)

    def node_for(point: Point2) -> int:
        cx, cy = floor(point[0] / scale), floor(point[1] / scale)
        nearby: list[int] = []
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                nearby.extend(buckets.get((cx + dx, cy + dy), ()))
        if nearby:
            nearest = min(nearby, key=lambda index: dist(nodes[index], point))
            if dist(nodes[nearest], point) <= tolerance:
                return nearest
        index = len(nodes)
        nodes.append(point)
        buckets[(cx, cy)].append(index)
        return index

    for fragment_index, fragment in enumerate(fragments):
        for side, point in ((0, fragment.points[0]), (-1, fragment.points[-1])):
            node = node_for(point)
            endpoints[node].append((fragment_index, side))
    return nodes, dict(endpoints)


def _trace_component(component: set[int], fragments: list[_Fragment], nodes: list[Point2],
                     endpoint_map: dict[int, list[tuple[int, int]]], tolerance: float) -> tuple[list[Point2], list[_Fragment], str | None]:
    node_fragments: dict[int, list[int]] = defaultdict(list)
    fragment_ends: dict[int, list[int]] = defaultdict(list)
    for node, entries in endpoint_map.items():
        members = [fragment_index for fragment_index, _ in entries if fragment_index in component]
        if not members:
            continue
        node_fragments[node] = members
        for fragment_index in members:
            fragment_ends[fragment_index].append(node)
    first_fragment = fragments[min(component)]
    if any(len(set(members)) > 2 for members in node_fragments.values()):
        return first_fragment.points, [first_fragment], "wire_branch"
    if any(len(ends) != 2 for ends in fragment_ends.values()):
        return first_fragment.points, [first_fragment], "wire_branch"
    free_ends = [
        (fragment_index, node)
        for fragment_index, ends in fragment_ends.items()
        for node in ends if len(node_fragments[node]) == 1
    ]
    if not free_ends:
        return first_fragment.points, [first_fragment], "closed_wire"
    current, entry_node = min(free_ends)
    points: list[Point2] = []
    used: list[_Fragment] = []
    visited: set[int] = set()
    while current not in visited:
        visited.add(current)
        fragment = fragments[current]
        ends = fragment_ends[current]
        exit_node = ends[0] if ends[1] == entry_node else ends[1]
        oriented = list(fragment.points)
        if dist(nodes[entry_node], oriented[-1]) < dist(nodes[entry_node], oriented[0]):
            oriented.reverse()
        points.extend(oriented if not points else oriented[1:])
        used.append(fragment)
        next_items = [item for item in node_fragments[exit_node] if item != current]
        if not next_items:
            break
        if len(next_items) > 1:
            return points, used, "wire_branch"
        current, entry_node = next_items[0], exit_node
    if len(visited) != len(component):
        return points, used, "wire_branch"
    return _clean_points(points, tolerance), used, None


def _chains(fragments: list[_Fragment], tolerance: float) -> list[tuple[list[Point2], list[_Fragment], str | None]]:
    nodes, endpoint_map = _endpoint_nodes(fragments, tolerance)
    adjacency: dict[int, set[int]] = defaultdict(set)
    endpoints: dict[int, list[int]] = defaultdict(list)
    for node, entries in endpoint_map.items():
        for left, _ in entries:
            endpoints[left].append(node)
            for right, _ in entries:
                if left != right:
                    adjacency[left].add(right)
    remaining = set(range(len(fragments)))
    result: list[tuple[list[Point2], list[_Fragment], str | None]] = []
    for start in range(len(fragments)):
        if start not in remaining:
            continue
        component: set[int] = set()
        queue = deque([start])
        while queue:
            current = queue.popleft()
            if current in component:
                continue
            component.add(current)
            queue.extend(adjacency.get(current, ()))
        remaining -= component
        local_nodes = sorted({node for index in component for node in endpoints[index]})
        local_map = {node: endpoint_map[node] for node in local_nodes}
        result.append(_trace_component(component, fragments, nodes, local_map, tolerance))
    return result


def _parse_label(text: str, profile: SemanticProfile) -> tuple[str, int | None] | None:
    value = normalize("NFKC", text).strip()
    match = _COUNT_SUFFIX.fullmatch(value)
    if match:
        code = match.group("code").strip()
        count: int | None = int(match.group("count"))
    else:
        code, count = value, None
    if not is_string_label(code, profile):
        return None
    return code, count


def _label_bbox(point: Point2, text: str, height: float) -> Rect:
    effective = max(height, 1e-6)
    width = max(effective, effective * max(1, len(text)) * 0.6)
    return _bbox(((point[0], point[1]), (point[0] + width, point[1] + effective)))


def _labels(primitives: list[dict[str, Any]], profile: SemanticProfile) -> list[_Label]:
    result: list[_Label] = []
    for primitive in primitives:
        if "text" not in primitive:
            continue
        raw = str(primitive.get("text") or "")
        parsed = _parse_label(raw, profile)
        if parsed is None:
            continue
        code, count = parsed
        point = primitive["points"][0]
        anchor = (float(point[0]), float(point[1]))
        height = float(primitive.get("height") or 0.0)
        result.append(_Label(
            code=code,
            raw=raw,
            count=count,
            bbox=_label_bbox(anchor, raw, height),
            anchor=anchor,
            handle=str(primitive["handle"]),
            entity_id=str(primitive["entity_id"]),
            occurrence_id=str(primitive["occurrence_id"]),
            height=height,
        ))
    return result


def _join_tolerance(panels: list[_Panel], tolerance: float) -> float:
    median_min = sorted(min(panel.bbox[2] - panel.bbox[0], panel.bbox[3] - panel.bbox[1])
                        for panel in panels)[len(panels) // 2]
    return max(tolerance * 4, median_min * 1e-3, 1e-7)


def _proposals(primitives: list[dict[str, Any]], panels: list[_Panel], tolerance: float,
               bounds: Sequence[float] | None) -> list[_Proposal]:
    fragments = _fragments(primitives, tolerance)
    if not fragments or not panels:
        return []
    join_tolerance = _join_tolerance(panels, tolerance)
    index = geometry.PanelIndex([panel.outline for panel in panels])
    result: list[_Proposal] = []
    for polyline, used, chain_issue in _chains(fragments, join_tolerance):
        if bounds is not None and not _overlap(_bbox(polyline), bounds, tolerance):
            continue
        ordered = index.ordered_panels(polyline)
        if ordered.reason == "no_panels":
            continue
        members = [panels[hit.panel_index] for hit in ordered.hits]
        reason = chain_issue or geometry.continuity_issue(polyline) or ordered.reason
        result.append(_Proposal(
            polyline=polyline,
            panels=members,
            fragments=used,
            view_id=str(primitives[0]["view_id"]),
            reason=reason,
        ))
    return result


def _attach_geometry(
    proposals: list[_Proposal],
    panels: list[_Panel],
    tolerance: float,
    contenders: Sequence[int] | None = None,
) -> None:
    if not proposals:
        return
    outlines = STRtree([panel.outline for panel in panels])
    flat: list[list[Point2]] = []
    groups: list[str] = []
    for index, proposal in enumerate(proposals):
        for fragment in proposal.fragments:
            if len(fragment.points) >= 2:
                flat.append(fragment.points)
                groups.append(str(index))
    relations = wiring_geometry.wire_relations(flat, groups=groups, tolerance=tolerance)
    active = list(range(len(proposals))) if contenders is None else sorted(set(contenders))
    conflicts = wiring_geometry.panel_contention(
        [[panel.bbox for panel in proposals[index].panels] for index in active],
        route_ids=[str(index) for index in active],
    )
    for index, proposal in enumerate(proposals):
        key = str(index)
        proposal.geometry = {
            **wiring_geometry.analyze_route(proposal.polyline, outlines),
            "contention": [
                item for item in conflicts if key in {item["left"], item["right"]}
            ],
            "wire_topology": {
                "joined_sequences": [fragment.handle for fragment in proposal.fragments]
                if len(proposal.fragments) > 1 else [],
                "relations": [
                    item for item in relations if key in {item["left"], item["right"]}
                ],
            },
        }


def _bind_labels(proposals: list[_Proposal], labels: list[_Label],
                 tolerance: float) -> tuple[list[_Proposal], list[CadUnresolvedRoute]]:
    if not proposals or not labels:
        return [], []
    lines = [LineString(proposal.polyline) for proposal in proposals]
    tree = STRtree(lines)
    choices: dict[int, list[tuple[float, int]]] = defaultdict(list)
    for label_index, label in enumerate(labels):
        radius = max(label.height * 6.0, tolerance * 100.0)
        query = box(label.anchor[0] - radius, label.anchor[1] - radius,
                    label.anchor[0] + radius, label.anchor[1] + radius)
        point = Point(label.anchor)
        nearby = []
        for raw_index in tree.query(query):
            index = int(raw_index)
            distance = float(lines[index].distance(point))
            if distance <= radius:
                nearby.append((distance, index))
        if not nearby:
            continue
        nearby.sort(key=lambda item: (item[0], item[1]))
        first_distance, first_index = nearby[0]
        unambiguous = True
        if len(nearby) > 1:
            second_distance = nearby[1][0]
            margin = max(label.height * 0.2, tolerance * 10)
            if second_distance - first_distance <= margin or (
                first_distance > tolerance * 10 and second_distance <= first_distance * 1.2
            ):
                unambiguous = False
        if unambiguous:
            choices[first_index].append((first_distance, label_index))

    assigned_proposals: list[_Proposal] = []
    unresolved: list[CadUnresolvedRoute] = []
    for proposal_index, selected in sorted(choices.items()):
        proposal = proposals[proposal_index]
        labels_for_proposal = sorted({label_index for _, label_index in selected})
        if len(labels_for_proposal) != 1:
            unresolved.append(_unresolved(
                proposal, "shared_wire_label", code=labels[labels_for_proposal[0]].code,
                label_bboxes=[labels[index].bbox for index in labels_for_proposal],
            ))
            continue
        label = labels[labels_for_proposal[0]]
        proposal.label = label
        assigned_proposals.append(proposal)
    return assigned_proposals, unresolved


def _sign_kind(text: str) -> str | None:
    value = normalize("NFKC", text).strip().casefold()
    if value in _POSITIVE:
        return "positive"
    if value in _NEGATIVE:
        return "negative"
    return None


def _polarity(proposals: list[_Proposal], primitives: list[dict[str, Any]], tolerance: float) -> None:
    if not proposals:
        return
    endpoints = [(i, end, proposal.polyline[end]) for i, proposal in enumerate(proposals) for end in (0, -1)]
    tree = STRtree([Point(p) for _, _, p in endpoints])
    attached: dict[int, list[tuple[str, int, dict[str, Any]]]] = defaultdict(list)
    ambiguous: dict[int, list[dict[str, Any]]] = defaultdict(list)
    for primitive in primitives:
        circle = primitive["entity_type"] == "CIRCLE" and primitive["block_path"]
        if circle:
            raw = primitive["block_path"][-1]
        elif "text" in primitive:
            raw = primitive["text"]
        else:
            continue
        kind = _sign_kind(raw)
        if kind is None:
            continue
        if circle:
            x0, y0, x1, y1 = primitive["bbox"]
            point = ((x0 + x1) / 2, (y0 + y1) / 2)
            radius = (x1 - x0) / 2
            limit = max(tolerance, radius * .02)
            if abs(x1 - x0 - (y1 - y0)) > limit:
                continue
            # A wire must touch the rim of this particular terminal instance.
            hits = tree.query(Point(point), predicate="dwithin", distance=radius + limit)
            indices = [j for j in hits if abs(dist(point, endpoints[j][2]) - radius) <= limit]
        else:
            point = primitive["points"][0]
            nearest = tree.nearest(Point(point))
            distance = dist(point, endpoints[nearest][2])
            indices = list(tree.query(Point(point), predicate="dwithin", distance=distance + tolerance * 10))
        if len(indices) != 1:
            for endpoint_index in indices:
                proposal_index, end, endpoint = endpoints[endpoint_index]
                ambiguous[proposal_index].append(
                    {
                        "kind": kind,
                        "handle": primitive["handle"],
                        "occurrence_id": primitive["occurrence_id"],
                        "text": raw,
                        "endpoint": "start" if end == 0 else "end",
                        "distance": _clean(dist(point, endpoint)),
                    }
                )
            continue
        index, end, endpoint = endpoints[indices[0]]
        label = proposals[index].label
        distance = dist(point, endpoint)
        if not circle and distance > max(label.height if label else 0, primitive["height"], tolerance * 20) * 6:
            continue
        attached[index].append((kind, end, dict(
            kind=kind, handle=primitive["handle"], occurrence_id=primitive["occurrence_id"],
            text=raw, distance=_clean(distance),
        )))

    for proposal_index, proposal in enumerate(proposals):
        items = attached.get(proposal_index, [])
        ambiguous_items = ambiguous.get(proposal_index, [])
        by_endpoint: dict[int, set[str]] = defaultdict(set)
        for kind, endpoint, _ in items:
            by_endpoint[endpoint].add(kind)
        conflict = bool(ambiguous_items) or any(len(kinds) > 1 for kinds in by_endpoint.values())
        positive = [endpoint for endpoint, kinds in by_endpoint.items() if kinds == {"positive"}]
        negative = [endpoint for endpoint, kinds in by_endpoint.items() if kinds == {"negative"}]
        status: str
        if conflict or len(positive) > 1 or len(negative) > 1:
            status = "conflict"
        elif len(positive) == 1 and len(negative) == 1 and positive[0] != negative[0]:
            status = "supported"
        elif not items:
            status = "not_checked"
        else:
            status = "not_checked"
        proposal.polarity = dict(
            status=status,
            signs=[dict(item, endpoint="start" if endpoint == 0 else "end")
                   for kind, endpoint, item in items],
            ambiguous=ambiguous_items,
        )
        if status == "supported" and positive[0] == -1:
            proposal.polyline = list(reversed(proposal.polyline))
            proposal.panels = list(reversed(proposal.panels))
        proposal.directed = status == "supported"


def _unresolved(proposal: _Proposal, reason: str, *, code: str | None = None,
                label_bboxes: list[Rect] | None = None,
                details: dict[str, Any] | None = None) -> CadUnresolvedRoute:
    label_boxes = list(label_bboxes or ([] if proposal.label is None else [proposal.label.bbox]))
    payload = dict(details or {})
    payload["panel_outlines"] = [list(panel.outline.exterior.coords) for panel in proposal.panels]
    if proposal.geometry:
        payload.setdefault("geometry", dict(proposal.geometry))
    return CadUnresolvedRoute(
        reason=reason,
        bbox=proposal.bbox,
        panels=[panel.bbox for panel in proposal.panels],
        code=code if code is not None else (proposal.label.code if proposal.label is not None else None),
        label_bboxes=label_boxes,
        polylines=[list(proposal.polyline)],
        details=payload,
    )


def _route_evidence(proposal: _Proposal, views: list[dict[str, Any]]) -> dict[str, Any]:
    primary = proposal.fragments[0] if proposal.fragments else None
    return dict(
        panel_outlines=[list(panel.outline.exterior.coords) for panel in proposal.panels],
        wire=dict(
            handle=primary.handle if primary else "",
            entity_id=primary.entity_id if primary else "",
            handles=[fragment.handle for fragment in proposal.fragments],
            entity_ids=[fragment.entity_id for fragment in proposal.fragments],
        ),
        panels=[dict(
            bbox=list(panel.bbox), handle=panel.handle, entity_id=panel.entity_id,
            instance_id=panel.instance_id, occurrence_id=panel.occurrence_id,
            view_id=panel.view_id, layer=panel.layer,
        ) for panel in proposal.panels],
        label=dict(
            handle=proposal.label.handle, entity_id=proposal.label.entity_id,
            text=proposal.label.raw, code=proposal.label.code, count=proposal.label.count,
            bbox=list(proposal.label.bbox), occurrence_id=proposal.label.occurrence_id,
        ) if proposal.label is not None else None,
        polarity=dict(proposal.polarity),
        geometry=dict(proposal.geometry),
        views=views,
    )


def _view_evidence(proposal: _Proposal) -> dict[str, Any]:
    return dict(
        view_id=proposal.view_id,
        polyline=[list(point) for point in proposal.polyline],
        bbox=list(proposal.bbox),
        label_bbox=list(proposal.label.bbox) if proposal.label is not None else None,
        wire_handles=[fragment.handle for fragment in proposal.fragments],
        panel_handles=[panel.handle for panel in proposal.panels],
        polarity=dict(proposal.polarity),
    )


def observe_wiring(
    scene: CadScene,
    *,
    bounds: Sequence[float] | None = None,
    semantics: SemanticProfile | Mapping[str, Any] | None = None,
) -> CadWiringObservation:
    """Recover only CAD routes supported by native outlines, wires and labels."""
    profile = resolve_profile(semantics)
    tolerance = _scene_tolerance(scene)
    selected = tuple(float(value) for value in bounds) if bounds is not None else None
    by_view: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for primitive in scene.primitives:
        if selected is not None and not _overlap(primitive["bbox"], selected, tolerance):
            continue
        by_view[str(primitive["view_id"])].append(primitive)

    candidates: dict[tuple[str, tuple[tuple[str, str], ...]], list[_BoundCandidate]] = defaultdict(list)
    unresolved: list[CadUnresolvedRoute] = []
    for view_id, primitives in sorted(by_view.items()):
        panels = _panels(primitives, tolerance)
        join_tolerance = _join_tolerance(panels, tolerance) if panels else 0.0
        proposals = _proposals(primitives, panels, tolerance, selected)
        _attach_geometry(proposals, panels, join_tolerance)
        labels = _labels(primitives, profile)
        bound, binding_issues = _bind_labels(proposals, labels, tolerance)
        unresolved.extend(binding_issues)
        _polarity(bound, primitives, tolerance)
        bound_ids = {id(proposal) for proposal in bound}
        _attach_geometry(
            proposals,
            panels,
            join_tolerance,
            contenders=[index for index, proposal in enumerate(proposals) if id(proposal) in bound_ids],
        )
        for proposal in bound:
            assert proposal.label is not None
            proposal.view_id = view_id
            if proposal.reason is not None:
                unresolved.append(_unresolved(proposal, proposal.reason))
                continue
            candidates[(proposal.label.code.casefold(), proposal.physical_key)].append(
                _BoundCandidate(proposal.label.code, proposal)
            )

    grouped_by_code: dict[str, list[tuple[tuple[tuple[str, str], ...], list[_BoundCandidate]]]] = defaultdict(list)
    for (_, physical_key), items in sorted(candidates.items()):
        code = items[0].code
        grouped_by_code[code.casefold()].append((physical_key, items))

    routes: list[CadWiringRoute] = []
    for code_key, subjects in sorted(grouped_by_code.items()):
        visible_code = subjects[0][1][0].code
        if len(subjects) > 1:
            for _, items in subjects:
                proposal = items[0].proposal
                unresolved.append(_unresolved(
                    proposal, "duplicate_subject", code=visible_code,
                    details=dict(subjects=len(subjects)),
                ))
            continue
        items = subjects[0][1]
        items.sort(key=lambda item: item.proposal.view_id)
        proposal = items[0].proposal
        label = proposal.label
        assert label is not None
        if label.count is not None and label.count != len(proposal.panels):
            unresolved.append(_unresolved(
                proposal, "count_mismatch", code=label.code,
                details=dict(declared=label.count, observed=len(proposal.panels)),
            ))
            continue
        views = [_view_evidence(item.proposal) for item in items]
        routes.append(CadWiringRoute(
            code=label.code,
            bbox=proposal.bbox,
            panels=[panel.bbox for panel in proposal.panels],
            directed=proposal.directed,
            seqnos=[],
            label_bbox=label.bbox,
            polyline=list(proposal.polyline),
            evidence=_route_evidence(proposal, views),
        ))
    routes.sort(key=lambda route: (route.code.casefold(), route.bbox[1], route.bbox[0]))
    return CadWiringObservation(
        routes=routes,
        unresolved=unresolved,
        layout=scene.layout,
    )
