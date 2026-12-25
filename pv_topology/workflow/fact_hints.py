"""Independently verify optional program locator hints against original PDF pages."""
from __future__ import annotations

from collections import defaultdict
from contextlib import ExitStack
from dataclasses import dataclass
import math
from typing import Any
from unicodedata import normalize

import pymupdf
from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.contracts.facts import validate_replay_hints
from pv_topology.engineering import geometry, occurrences, wiring, wiring_geometry
from pv_topology.extract.sources import pdf_page


_TOLERANCE = 0.5
_GAP_REACH = 20.0
_SERIES_FIELDS = {"membership", "order", "edges"}
_ACCESS_FIELDS = {"inverter", "mppt", "terminal", "connection_order"}


@dataclass(frozen=True)
class _HintFailure(Exception):
    code: str
    reason: str
    bbox: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class _Chain:
    fragments: tuple[int, ...]
    points: list[tuple[float, float]]
    seqnos: list[int]


def _normalize_text(value: str) -> str:
    return normalize("NFKC", value).strip()


def _bbox(values) -> tuple[float, float, float, float]:
    x0, y0, x1, y1 = (float(value) for value in values)
    return min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)


def _same_bbox(left, right, tolerance: float = _TOLERANCE) -> bool:
    return all(abs(float(a) - float(b)) <= tolerance for a, b in zip(_bbox(left), _bbox(right), strict=True))


def _same_point(left, right, tolerance: float = _TOLERANCE) -> bool:
    return math.dist((float(left[0]), float(left[1])), (float(right[0]), float(right[1]))) <= tolerance


def _inside(bounds, page_bounds, tolerance: float = _TOLERANCE) -> bool:
    x0, y0, x1, y1 = _bbox(bounds)
    px0, py0, px1, py1 = _bbox(page_bounds)
    return (px0 - tolerance <= x0 < x1 <= px1 + tolerance
            and py0 - tolerance <= y0 < y1 <= py1 + tolerance)


def _union_bbox(values):
    rectangles = [_bbox(value) for value in values]
    return (
        min(value[0] for value in rectangles),
        min(value[1] for value in rectangles),
        max(value[2] for value in rectangles),
        max(value[3] for value in rectangles),
    )


def _issue(report, code, target, *, field=None, unit=None, bbox=None, refs=None, reason=None, **details):
    payload: dict[str, Any] = {}
    if field is not None:
        payload.update(fields=[field], identity=field)
    if unit is not None and bbox is not None:
        payload["locations"] = [dict(unit_id=unit, bbox=list(bbox))]
    if refs:
        payload["refs"] = list(refs)
    if reason:
        payload["reason"] = reason
    payload.update(details)
    report.issue(code, target, **payload)


class _OriginalPages:
    def __init__(self, context, stack: ExitStack):
        self._context = context
        self._stack = stack
        self._files: dict[str, Any] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._roles: dict[str, list[dict[str, Any]]] = {}

    def record(self, unit_id: str):
        if unit_id in self._records:
            return self._records[unit_id]
        unit = self._context.units().get(unit_id)
        if unit is None:
            raise _HintFailure("REPLAY_HINT_PRIMITIVE", f"Unknown original unit {unit_id!r}")
        if "page" not in unit:
            raise _HintFailure("REPLAY_HINT_UNSUPPORTED", "Hint replay currently verifies PDF pages only")
        source_id = unit["source_id"]
        data = self._context.originals.get(source_id)
        if data is None:
            raise _HintFailure("REPLAY_HINT_UNSUPPORTED", f"Original source {source_id!r} is unavailable")
        if source_id not in self._files:
            self._files[source_id] = self._stack.enter_context(
                pymupdf.open(stream=data, filetype="pdf")
            )
        document = self._files[source_id]
        number = unit["page"]
        if isinstance(number, bool) or not isinstance(number, int) or not 1 <= number <= len(document):
            raise _HintFailure("REPLAY_HINT_UNSUPPORTED", f"Original page {number!r} is unavailable")
        record = pdf_page(document[number - 1], True)
        self._records[unit_id] = record
        self._roles[unit_id] = wiring.contour_roles(record)
        return record

    def roles(self, unit_id: str):
        self.record(unit_id)
        return self._roles[unit_id]


def _endpoint_components(fragments):
    endpoints: list[tuple[float, float]] = []
    for wire in fragments:
        endpoints.extend((tuple(wire.points[0]), tuple(wire.points[-1])))
    parent = list(range(len(endpoints)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    if endpoints:
        tree = STRtree([Point(point) for point in endpoints])
        tolerance = wiring._JOIN_TOLERANCE
        for index, point in enumerate(endpoints):
            query = Point(point).buffer(tolerance)
            for raw_other in tree.query(query):
                other = int(raw_other)
                if other <= index:
                    continue
                if math.dist(point, endpoints[other]) <= tolerance:
                    union(index, other)

    roots: dict[int, int] = {}
    cluster_of = []
    for index in range(len(endpoints)):
        root = find(index)
        roots.setdefault(root, len(roots))
        cluster_of.append(roots[root])
    fragment_clusters = [
        (cluster_of[2 * index], cluster_of[2 * index + 1])
        for index in range(len(fragments))
    ]

    fragment_parent = list(range(len(fragments)))

    def find_fragment(index):
        while fragment_parent[index] != index:
            fragment_parent[index] = fragment_parent[fragment_parent[index]]
            index = fragment_parent[index]
        return index

    def union_fragments(left, right):
        left_root, right_root = find_fragment(left), find_fragment(right)
        if left_root != right_root:
            fragment_parent[right_root] = left_root

    by_cluster = defaultdict(list)
    for index, clusters in enumerate(fragment_clusters):
        for cluster in clusters:
            by_cluster[cluster].append(index)
    for members in by_cluster.values():
        for other in members[1:]:
            union_fragments(members[0], other)

    grouped = defaultdict(list)
    for index in range(len(fragments)):
        grouped[find_fragment(index)].append(index)
    components = list(grouped.values())
    component_of = [0] * len(fragments)
    for component_index, members in enumerate(components):
        for member in members:
            component_of[member] = component_index
    return fragment_clusters, components, component_of


def _interior_contact(component, fragments, fragment_clusters) -> bool:
    if not component:
        return False
    tolerance = wiring._JOIN_TOLERANCE
    lines = [LineString(wire.points) for wire in fragments]
    tree = STRtree(lines)
    members = set(component)
    nearby = set()
    for index in component:
        for raw_other in tree.query(lines[index].buffer(tolerance)):
            nearby.add(int(raw_other))
    for other in nearby:
        other_ends = [
            Point(fragments[other].points[0]),
            Point(fragments[other].points[-1]),
        ]
        if other in members:
            for index in component:
                if index == other:
                    continue
                for endpoint in (fragments[index].points[0], fragments[index].points[-1]):
                    point = Point(endpoint)
                    if (lines[other].distance(point) <= tolerance
                            and min(lines[other].distance(end) for end in other_ends) > tolerance):
                        return True
        else:
            for endpoint in (fragments[other].points[0], fragments[other].points[-1]):
                point = Point(endpoint)
                for index in component:
                    target_ends = [
                        Point(fragments[index].points[0]),
                        Point(fragments[index].points[-1]),
                    ]
                    if (lines[index].distance(point) <= tolerance
                            and min(lines[index].distance(end) for end in target_ends) > tolerance):
                        return True
    return False


def _chain(component, fragments, fragment_clusters) -> _Chain:
    degree: dict[int, int] = defaultdict(int)
    adjacency = defaultdict(list)
    for index in component:
        left, right = fragment_clusters[index]
        if left == right:
            raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "A hinted path forms a closed loop")
        degree[left] += 1
        degree[right] += 1
        adjacency[left].append((index, right))
        adjacency[right].append((index, left))
    if any(value > 2 for value in degree.values()):
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "Hinted paths meet at a branch or shared junction")
    ends = [cluster for cluster, value in degree.items() if value == 1]
    if len(ends) != 2 or any(value != 2 for cluster, value in degree.items() if cluster not in ends):
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "Hinted paths do not form one simple open chain")

    current = ends[0]
    previous = None
    visited = set()
    points: list[tuple[float, float]] = []
    seqnos: list[int] = []
    while True:
        choices = [(index, other) for index, other in adjacency[current] if index != previous and index not in visited]
        if not choices:
            break
        if len(choices) != 1:
            raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "The hinted path has more than one continuation")
        index, other = choices[0]
        wire = fragments[index]
        left, right = fragment_clusters[index]
        if left == current:
            oriented = list(wire.points)
            oriented_seqnos = list(wire.seqnos)
        elif right == current:
            oriented = list(reversed(wire.points))
            oriented_seqnos = list(reversed(wire.seqnos))
        else:
            raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "A hinted fragment does not meet its chain")
        if points:
            if math.dist(points[-1], oriented[0]) > wiring._JOIN_TOLERANCE:
                raise _HintFailure("REPLAY_HINT_INCOMPLETE", "Hinted fragments do not meet continuously")
            points.extend(oriented[1:])
        else:
            points.extend(oriented)
        seqnos.extend(oriented_seqnos)
        visited.add(index)
        previous = index
        current = other
    if len(visited) != len(component) or current != ends[1]:
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "Hinted paths do not form one complete chain")
    issue = geometry.continuity_issue(points)
    if issue is not None:
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", f"Hinted route is not continuous: {issue}")
    return _Chain(tuple(sorted(component)), points, list(dict.fromkeys(seqnos)))


def _text_hint(record, hint, page_bounds, target_code=None) -> str:
    bounds = _bbox(hint["bbox"])
    if not _inside(bounds, page_bounds):
        raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Text hint lies outside the original page", bounds)
    requested = _normalize_text(hint["text"]) if "text" in hint else None
    matches = []
    for word in record.get("words", []):
        if not _same_bbox(word["bbox_pt"], bounds):
            continue
        text = _normalize_text(word["text"])
        if requested is None or text == requested:
            matches.append(text)
    if not matches:
        for label in wiring._labels(record):
            if not _same_bbox(label.bbox, bounds):
                continue
            text = _normalize_text(label.text)
            if requested is None or text == requested:
                matches.append(text)
    if not matches:
        raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Hint does not match an original text box", bounds)
    if len(set(matches)) != 1:
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "More than one original text matches the hint", bounds)
    actual = matches[0]
    if target_code is not None:
        parsed = wiring._parse_label(actual)
        if parsed is None or parsed[0].upper() != target_code.upper():
            raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Text hint does not identify the claimed string code", bounds)
    return actual


def _outline_hint(roles, objects, evidence, unit_id, hint, page_bounds):
    bounds = _bbox(hint["bbox"])
    if not _inside(bounds, page_bounds):
        raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Outline hint lies outside the original page", bounds)
    matches = [role for role in roles if _same_bbox(role["bbox"], bounds)]
    if len(matches) != 1:
        raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Outline hint does not match one original contour", bounds)
    role = matches[0]
    if role["role"] not in {"component", "unproven"}:
        raise _HintFailure(
            "REPLAY_HINT_UNSUPPORTED",
            f"Original contour role {role['role']!r} cannot establish a module outline",
            bounds,
        )
    module_id = hint.get("module_id")
    if module_id is not None:
        module = objects.get(module_id)
        if module is None or module.get("kind") != "module":
            raise _HintFailure("REPLAY_HINT_PRIMITIVE", f"Unknown module {module_id!r}", bounds)
        refs = module.get("refs") or []
        if not refs or any(ref not in evidence or evidence[ref]["unit_id"] != unit_id for ref in refs):
            raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Module evidence is not on the hinted page", bounds)
        polygon = Polygon(module["polygon"])
        outline = box(*bounds)
        if (not polygon.is_valid or not polygon.area
                or outline.intersection(polygon).area < 0.95 * max(outline.area, polygon.area)):
            raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Outline hint disagrees with the submitted module polygon", bounds)
    return bounds


def _matches_fragment(hint, wire) -> bool:
    kind = hint["kind"]
    if kind == "segment" and wire.curved:
        return False
    if kind == "curve" and not wire.curved:
        return False
    if "points" not in hint:
        return True
    claimed = [(float(point[0]), float(point[1])) for point in hint["points"]]
    actual = list(wire.points)
    if not (_same_point(claimed[0], actual[0]) and _same_point(claimed[-1], actual[-1])) and not (
            _same_point(claimed[0], actual[-1]) and _same_point(claimed[-1], actual[0])):
        return False
    if kind == "segment":
        return True
    line = LineString(actual)
    return all(line.distance(Point(point)) <= _TOLERANCE for point in claimed[1:-1])


def _select_fragments(hints, fragments, paths_by_seqno, fragment_clusters):
    selected = set()
    for hint in hints:
        kind = hint["kind"]
        if kind in {"segment", "curve"}:
            seqno = hint["seqno"]
            if seqno not in paths_by_seqno:
                raise _HintFailure("REPLAY_HINT_PRIMITIVE", f"Original path seqno {seqno} does not exist")
            matches = {
                index for index, wire in enumerate(fragments)
                if seqno in wire.seqnos and _matches_fragment(hint, wire)
            }
            if not matches:
                raise _HintFailure(
                    "REPLAY_HINT_PRIMITIVE",
                    f"Seqno {seqno} does not contain the claimed {kind} geometry",
                )
            selected.update(matches)
        elif kind == "junction":
            point = hint["point"]
            seqnos = hint.get("seqnos")
            if seqnos is not None:
                missing = [seqno for seqno in seqnos if seqno not in paths_by_seqno]
                if missing:
                    raise _HintFailure("REPLAY_HINT_PRIMITIVE", f"Original junction path {missing[0]} does not exist")
            matches = set()
            for index, wire in enumerate(fragments):
                if seqnos is not None and not set(seqnos).intersection(wire.seqnos):
                    continue
                if any(_same_point(endpoint, point) for endpoint in (wire.points[0], wire.points[-1])):
                    matches.add(index)
            if seqnos is not None:
                represented = {
                    seqno for index in matches for seqno in fragments[index].seqnos
                    if seqno in set(seqnos)
                }
                if represented != set(seqnos):
                    raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Junction hint does not meet both original paths")
            if len(matches) < 2:
                raise _HintFailure("REPLAY_HINT_PRIMITIVE", "Junction hint does not match a shared original endpoint")
            selected.update(matches)
    return selected


def _label_evidence(record, label, labels, wire, sequence, excluded):
    leader_paths = wiring._leader_paths(record, excluded)
    maximum_side = max([12.0, *(2.0 * (item.bbox[3] - item.bbox[1]) for item in labels)])
    markers = wiring._connector_markers(record, excluded, maximum_side)
    height = label.bbox[3] - label.bbox[1]
    expanded = box(
        label.bbox[0] - max(2.0, 0.25 * height),
        label.bbox[1] - max(2.0, 0.25 * height),
        label.bbox[2] + max(2.0, 0.25 * height),
        label.bbox[3] + max(2.0, 0.25 * height),
    )
    leaders = []
    for seqno, first, second in leader_paths:
        first_gap, second_gap = expanded.distance(Point(first)), expanded.distance(Point(second))
        if min(first_gap, second_gap) <= 1e-6 < max(first_gap, second_gap):
            leaders.append((seqno, second if first_gap <= second_gap else first))
    return wiring._label_pair_evidence(
        0,
        label,
        0,
        wire,
        sequence,
        line=LineString(wire.points),
        leaders=leaders,
        markers=markers,
    )


def _same_route(left, right) -> bool:
    if left.code.upper() != right.code.upper() or set(left.seqnos) != set(right.seqnos):
        return False
    if left.directed != right.directed:
        return False
    left_panels = [tuple(round(value, 3) for value in panel) for panel in left.panels]
    right_panels = [tuple(round(value, 3) for value in panel) for panel in right.panels]
    if left_panels != right_panels and (left.directed or left_panels != list(reversed(right_panels))):
        return False
    return LineString(left.polyline).equals(LineString(right.polyline))


def _series_route(
    record,
    page_number,
    unit_id,
    target_code,
    hints,
    roles,
    objects,
    evidence,
):
    page_bounds = record["display_bbox_pt"]
    panels = [tuple(role["bbox"]) for role in roles if role["role"] == "component"]
    for hint in hints:
        if hint["kind"] == "outline":
            bounds = _outline_hint(roles, objects, evidence, unit_id, hint, page_bounds)
            if not any(_same_bbox(existing, bounds, tolerance=1e-6) for existing in panels):
                panels.append(bounds)
        elif hint["kind"] == "text":
            _text_hint(record, hint, page_bounds, target_code)
        elif hint["kind"] == "terminal":
            raise _HintFailure("REPLAY_HINT_UNSUPPORTED", "Terminal hints are supported for access tables only")

    if not any(hint["kind"] in {"segment", "curve", "junction"} for hint in hints):
        raise _HintFailure("REPLAY_HINT_INCOMPLETE", "Series hints do not locate any original path fragment")

    labels = wiring._labels(record)
    contour_seqnos = {seqno for role in roles for seqno in role.get("seqnos", [])}
    label_seqnos = {seqno for label in labels for seqno in label.seqnos}
    protected = contour_seqnos | label_seqnos
    fragments = wiring._wire_fragments(record, protected)
    paths_by_seqno = {path["seqno"]: path for path in record["paths"]}
    fragment_clusters, components, component_of = _endpoint_components(fragments)
    selected = _select_fragments(hints, fragments, paths_by_seqno, fragment_clusters)
    if not selected:
        raise _HintFailure("REPLAY_HINT_INCOMPLETE", "Series hints do not locate any original path fragment")
    selected_components = {component_of[index] for index in selected}
    if len(selected_components) != 1:
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "Series hints select disconnected original paths")
    component_index = next(iter(selected_components))
    component = components[component_index]
    if _interior_contact(component, fragments, fragment_clusters):
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "A hinted path endpoint touches another path interior")
    chain = _chain(component, fragments, fragment_clusters)

    panel_index = geometry.PanelIndex(panels)
    sequence = panel_index.ordered_panels(chain.points)
    if sequence.reason is not None:
        code = "REPLAY_HINT_INCOMPLETE" if sequence.reason == "no_panels" else "REPLAY_HINT_AMBIGUOUS"
        raise _HintFailure(code, f"Original panel sequence is unresolved: {sequence.reason}")
    if len(sequence.panels) < 2:
        raise _HintFailure("REPLAY_HINT_INCOMPLETE", "The original path crosses fewer than two panels")

    matching_labels = [
        (index, label) for index, label in enumerate(labels) if label.code.upper() == target_code.upper()
    ]
    if not matching_labels:
        raise _HintFailure("REPLAY_HINT_INCOMPLETE", "No original label identifies the claimed string")
    if len(matching_labels) != 1:
        raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "More than one original label has the claimed string code")
    target_index, label = matching_labels[0]

    excluded = protected | {seqno for wire in fragments for seqno in wire.seqnos}
    wire = wiring._Wire(chain.points, chain.seqnos, ("hint",))
    target_evidence = _label_evidence(record, label, labels, wire, sequence, excluded)
    if target_evidence is None or target_evidence.tier is None:
        reason = target_evidence.reason if target_evidence is not None else "no_label_evidence"
        raise _HintFailure("REPLAY_HINT_INCOMPLETE", f"Original label does not bind to the hinted route: {reason}")

    threshold = wiring._label_threshold(label)
    for other_index, other_label in enumerate(labels):
        if other_index == target_index:
            continue
        evidence_item = _label_evidence(record, other_label, labels, wire, sequence, excluded)
        if (evidence_item is not None and evidence_item.reason is None and evidence_item.tier is not None
                and evidence_item.tier <= target_evidence.tier):
            raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "Another original label competes for the hinted route")

    target_box = box(*label.bbox)
    for other_component_index, other_component in enumerate(components):
        if other_component_index == component_index:
            continue
        other_lines = [LineString(fragments[index].points) for index in other_component]
        if min(line.distance(target_box) for line in other_lines) <= threshold:
            raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "A competing original path is near the claimed label")
        if any(line.intersects(box(*panel)) for line in other_lines for panel in sequence.panels):
            other_ends = [
                fragments[index].points[endpoint]
                for index in other_component
                for endpoint in (0, -1)
            ]
            target_ends = [chain.points[0], chain.points[-1]]
            if min(math.dist(left, right) for left in other_ends for right in target_ends) <= _GAP_REACH:
                raise _HintFailure("REPLAY_HINT_AMBIGUOUS", "A nearby original fragment competes with the hinted route")

    text_detail = wiring._text_direction_details(record, [wire]).get(0)
    vector_detail = wiring._vector_direction_details(
        record,
        page_number,
        [wire],
        [sequence.panels],
    ).get(0)
    polarity = wiring._polarity_evidence(text_detail, vector_detail)
    direction = polarity["direction"]

    flat = [fragment.points for fragment in fragments]
    groups = [str(component_of[index]) for index in range(len(fragments))]
    relations = wiring_geometry.wire_relations(
        flat,
        groups=groups,
        tolerance=wiring._JOIN_TOLERANCE,
    )
    target_group = str(component_index)
    wire_topology = {
        "joined_sequences": (
            sorted({seqno for index in component for seqno in fragments[index].seqnos})
            if len(component) > 1 else []
        ),
        "relations": [
            item for item in relations if target_group in {item["left"], item["right"]}
        ],
    }

    points = list(chain.points)
    members = list(sequence.panels)
    seqnos = list(chain.seqnos)
    if direction == "reverse":
        points.reverse()
        members.reverse()
        seqnos.reverse()
    route_geometry = wiring_geometry.analyze_route(points, panels)
    path_bounds = (
        min(point[0] for point in points),
        min(point[1] for point in points),
        max(point[0] for point in points),
        max(point[1] for point in points),
    )
    bbox = _union_bbox([label.bbox, path_bounds, *members])
    return wiring.Route(
        code=label.code,
        bbox=bbox,
        panels=members,
        directed=direction is not None,
        seqnos=seqnos,
        label_bbox=label.bbox,
        polyline=points,
        evidence={
            "geometry": {**route_geometry, "wire_topology": wire_topology},
            "polarity": polarity,
        },
    )


def _apply_series_hints(sources, pages, relation, field, hints, objects, evidence, report):
    subject = relation["subject"]
    obj = objects.get(subject)
    if obj is None or obj.get("kind") != "string":
        raise _HintFailure("REPLAY_HINT_UNSUPPORTED", "Series hints require a submitted string subject")
    target_code = (obj.get("inferred_code") or obj.get("original_code") or "").strip().upper()
    if not target_code:
        raise _HintFailure("REPLAY_HINT_INCOMPLETE", "The submitted string has no code to locate")
    continuations = [hint for hint in hints if hint["kind"] == "continuation"]
    if continuations:
        if len(hints) != 1:
            raise _HintFailure("REPLAY_HINT_INVALID", "A continuation locates exactly two existing paths")
        hint = continuations[0]
        selected = [(u, r) for u, routes in sources.routes.items() for r in routes
                    if r.code.upper() == target_code]
        joined = occurrences.continuation(selected, sources.routes, sources.words)
        if (not joined or hint["unit_ids"] != [u for u, _ in joined]
                or math.dist(hint["points"][0], joined[0][1].polyline[-1]) > _TOLERANCE
                or math.dist(hint["points"][1], joined[1][1].polyline[0]) > _TOLERANCE):
            raise _HintFailure("REPLAY_HINT_CONTINUATION", "Missing or competing paired endpoint references")
        return
    units = {hint["unit_id"] for hint in hints if "unit_id" in hint}
    if len(units) != 1:
        raise _HintFailure("REPLAY_HINT_UNSUPPORTED", "Series hints must locate one original page")
    unit_id = next(iter(units))
    record = pages.record(unit_id)
    page_number = pages._context.units()[unit_id]["page"]
    route = _series_route(
        record,
        page_number,
        unit_id,
        target_code,
        hints,
        pages.roles(unit_id),
        objects,
        evidence,
    )
    existing = sources.routes.setdefault(unit_id, [])
    if not any(_same_route(route, item) for item in existing):
        existing.append(route)


def _row_matches_text(row, text: str) -> bool:
    value = _normalize_text(text).upper()
    code = _normalize_text(row.code).upper()
    return value in {
        _normalize_text(row.terminal).upper(),
        _normalize_text(row.mppt).upper(),
        code,
    } or code.endswith("-" + value)


def _apply_access_hints(sources, pages, relation, hints, objects, report):
    subject = relation["subject"]
    obj = objects.get(subject)
    if obj is None or obj.get("kind") != "string":
        raise _HintFailure("REPLAY_HINT_UNSUPPORTED", "Access hints require a submitted string subject")
    target_code = (obj.get("inferred_code") or obj.get("original_code") or "").strip().upper()
    if not target_code:
        raise _HintFailure("REPLAY_HINT_INCOMPLETE", "The submitted string has no code to locate")
    if any(hint["kind"] == "continuation" for hint in hints):
        raise _HintFailure("REPLAY_HINT_UNSUPPORTED", "Cross-page continuation hints are not supported yet")
    unsupported = sorted({hint["kind"] for hint in hints} - {"text", "terminal"})
    if unsupported:
        raise _HintFailure("REPLAY_HINT_UNSUPPORTED", f"Unsupported access hint kind: {unsupported[0]}")
    units = {hint["unit_id"] for hint in hints}
    if len(units) != 1:
        raise _HintFailure("REPLAY_HINT_UNSUPPORTED", "Access hints must locate one original page")
    unit_id = next(iter(units))
    record = pages.record(unit_id)
    rows = sources.tables.get(unit_id, [])
    for hint in hints:
        text = _text_hint(record, hint, record["display_bbox_pt"])
        cell = box(*hint["bbox"])
        candidates = []
        for row in rows:
            row_box = box(*row.bbox)
            if row_box.intersection(cell).area < 0.95 * cell.area:
                continue
            if _normalize_text(row.code).upper() != target_code:
                continue
            if hint["kind"] == "terminal":
                if _normalize_text(text).upper() != _normalize_text(row.terminal).upper():
                    continue
            elif not _row_matches_text(row, text):
                continue
            candidates.append(row)
        if not candidates:
            raise _HintFailure(
                "REPLAY_HINT_INCOMPLETE",
                "No independently observed access row matches the hinted cell",
                _bbox(hint["bbox"]),
            )
        if len(candidates) != 1:
            raise _HintFailure(
                "REPLAY_HINT_AMBIGUOUS",
                "More than one independently observed access row matches the hinted cell",
                _bbox(hint["bbox"]),
            )


def _relation_path(doc, path):
    parts = path.split("/")
    if len(parts) != 4 or parts[0] or parts[1] != "relations" or not parts[3]:
        return None, None
    row_id = parts[2].replace("~1", "/").replace("~0", "~")
    relation = next((row for row in doc["relations"] if row["id"] == row_id), None)
    return relation, parts[3]


def apply_program_hints(
    sources,
    *,
    context,
    doc,
    objects,
    evidence,
    replay,
    report,
    focus=None,
) -> None:
    """Validate program locator hints against originals and merge independently rebuilt routes.

    The caller invokes this after replay binding has been checked and before the normal
    relation verification runs. ``sources.routes`` and ``sources.tables`` retain their
    existing public shapes. Supported hints never bypass the existing relation checks.
    """
    if replay is None:
        return
    if replay.inventory_id != report.inventory_id or replay.facts_digest != report.facts_digest:
        return
    scope = report.focus if focus is None else focus
    seen = set()
    with ExitStack() as stack:
        pages = _OriginalPages(context, stack)
        for job_id in sorted(replay.results):
            fields = replay.results[job_id]
            if not isinstance(fields, dict):
                continue
            for path in sorted(fields):
                result = fields[path]
                if not isinstance(result, dict) or "hints" not in result:
                    continue
                relation, field = _relation_path(doc, path)
                target = relation["subject"] if relation is not None else job_id
                try:
                    validate_replay_hints(result)
                except ValueError as exc:
                    _issue(report, "REPLAY_HINT_INVALID", target, field=path, reason=str(exc))
                    continue
                if relation is None:
                    _issue(
                        report,
                        "REPLAY_HINT_UNSUPPORTED",
                        target,
                        field=path,
                        reason="Hints must locate a submitted relation field",
                    )
                    continue
                if scope is not None and relation["subject"] != scope:
                    continue
                hints = result["hints"]
                bundle = (relation["kind"], relation["subject"], fingerprint(hints))
                if bundle in seen:
                    continue
                seen.add(bundle)
                try:
                    if relation["kind"] == "series" and field in _SERIES_FIELDS:
                        _apply_series_hints(sources, pages, relation, field, hints, objects, evidence, report)
                    elif relation["kind"] == "string_connections" and field in _ACCESS_FIELDS:
                        _apply_access_hints(sources, pages, relation, hints, objects, report)
                    else:
                        raise _HintFailure(
                            "REPLAY_HINT_UNSUPPORTED",
                            f"Hints are not supported for {relation['kind']} field {field}",
                        )
                except _HintFailure as exc:
                    _issue(
                        report,
                        exc.code,
                        relation["subject"],
                        field=path,
                        unit=(hints[0].get("unit_id") if hints and "unit_id" in hints[0] else None),
                        bbox=exc.bbox,
                        reason=exc.reason,
                    )
