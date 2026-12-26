"""Cross-sheet identity using native callouts, route shape and a common drawing scale."""
from collections import defaultdict
import re
from statistics import median

from shapely import LineString, Point, box


def _frame(route):
    x, y, right, bottom = route.panels[0]
    return x, y, min(right - x, bottom - y)


def _matches(left, right, a, b):
    if not left.panels or not right.panels or len(left.panels) != len(right.panels):
        return False
    if left.directed != right.directed or not left.polyline or not right.polyline:
        return False

    def normalized(points, frame):
        x, y, size = frame
        return [((i-x)/size, (j-y)/size) for i, j in points]

    def panels(route, frame):
        return normalized([corner for p in route.panels for corner in (p[:2], p[2:])], frame)

    if any(abs(x-y) > .2 for p, q in zip(panels(left, a), panels(right, b)) for x, y in zip(p, q)):
        return False
    return LineString(normalized(left.polyline, a)).hausdorff_distance(
        LineString(normalized(right.polyline, b))) <= .2


def _route_polyline(route):
    polyline = getattr(route, "polyline", None)
    if polyline:
        return [(float(point[0]), float(point[1])) for point in polyline]
    paths = [
        [(float(point[0]), float(point[1])) for point in path]
        for path in (getattr(route, "polylines", None) or ())
        if len(path) >= 2
    ]
    return paths[0] if len(paths) == 1 else None


def _unique_panels(route):
    panels = []
    seen = set()
    for panel in getattr(route, "panels", ()):
        rect = tuple(float(value) for value in panel)
        key = tuple(round(value, 4) for value in rect)
        if key in seen:
            continue
        seen.add(key)
        panels.append(rect)
    return panels


def same_view_geometry(left, right, transform):
    """Compare two route observations after one independently established transform."""
    scale, offset = transform
    if scale <= 0:
        return False
    left_panels = _unique_panels(left)
    right_panels = _unique_panels(right)
    left_polyline = _route_polyline(left)
    right_polyline = _route_polyline(right)
    if not left_panels or len(left_panels) != len(right_panels) or left_polyline is None or right_polyline is None:
        return False
    sizes = [min(panel[2] - panel[0], panel[3] - panel[1]) for panel in right_panels]
    tolerance = 0.2 * median(sizes)
    transformed = [
        (scale * panel[0] + offset[0], scale * panel[1] + offset[1],
         scale * panel[2] + offset[0], scale * panel[3] + offset[1])
        for panel in left_panels
    ]
    remaining = list(range(len(right_panels)))
    for panel in transformed:
        if not remaining:
            return False
        index = min(
            remaining,
            key=lambda candidate: max(
                abs(panel[corner] - right_panels[candidate][corner]) for corner in range(4)
            ),
        )
        if max(abs(panel[corner] - right_panels[index][corner]) for corner in range(4)) > tolerance:
            return False
        remaining.remove(index)
    transformed_line = LineString([
        (scale * point[0] + offset[0], scale * point[1] + offset[1])
        for point in left_polyline
    ])
    return transformed_line.hausdorff_distance(LineString(right_polyline)) <= tolerance


def same_view_route(left, right):
    return same_view_geometry(left, right, (1.0, (0.0, 0.0)))


def route_fragment_of(fragment, container):
    """Return whether a same-view route is a geometric subpath of a larger route."""
    fragment_panels = _unique_panels(fragment)
    container_panels = _unique_panels(container)
    fragment_line = _route_polyline(fragment)
    container_line = _route_polyline(container)
    if not fragment_panels or not container_panels or fragment_line is None or container_line is None:
        return False
    if len(fragment_panels) >= len(container_panels):
        return False
    sizes = [min(panel[2] - panel[0], panel[3] - panel[1]) for panel in container_panels]
    tolerance = 0.2 * median(sizes)
    for panel in fragment_panels:
        if min(
            max(abs(panel[corner] - candidate[corner]) for corner in range(4))
            for candidate in container_panels
        ) > tolerance:
            return False
    return LineString(fragment_line).difference(LineString(container_line).buffer(tolerance)).is_empty


def duplicate_routes(details, originals):
    """An entire declared detail must fit one transform, including all of its neighbours."""
    by_code = defaultdict(list)
    for original in originals:
        by_code[original.code].append(original)
    frames = None
    for detail in details:
        matches = by_code.pop(detail.code, [])
        if len(matches) != 1 or not detail.panels or not matches[0].panels:
            return False
        original = matches[0]
        if frames is None:
            frames = _frame(detail), _frame(original)
        if not _matches(detail, original, *frames):
            return False
    return bool(frames)


def _markers(words, pattern):
    found = defaultdict(list)
    for unit, entries in words.items():
        for word in entries:
            match = re.fullmatch(pattern, word["text"].strip().upper())
            if match:
                found[match[2]].append((unit, match[1], box(*word["bbox_pt"])))
    return found.values()


def shared_detail(selected, routes, words):
    """Two local detail references need a paired drawing identifier and a second landmark."""
    if len(selected) != 2:
        return False
    (u, first), (v, second) = selected
    if u == v or not duplicate_routes([first], [second]):
        return False
    # A page name or a repeated array alone cannot distinguish different roofs.
    pattern = r"(详图|DETAIL|局部放大)[:：-]([A-Z0-9_-]+)"
    if not any(len(pair) == 2 and {p[0] for p in pair} == {u, v}
               and all(rect.distance(box(*route.bbox)) <= 4 * _frame(route)[2]
                       for page, _, rect in pair for unit, route in selected if unit == page)
               for pair in _markers(words, pattern)):
        return False
    for unit, route in selected:
        if sum(other.code == route.code for other in routes[unit]) != 1:
            return False
    for neighbour in routes[u]:
        if neighbour.code == first.code or sum(r.code == neighbour.code for r in routes[u]) != 1:
            continue
        matches = [r for r in routes[v] if r.code == neighbour.code]
        if len(matches) == 1 and _matches(neighbour, matches[0], _frame(first), _frame(second)):
            return True
    return False


def continuation(selected, routes, words):
    """Return the directed pair only for a unique outgoing/incoming reference at the two ends."""
    if len(selected) != 2 or selected[0][0] == selected[1][0] or not all(r.directed for _, r in selected):
        return None
    pattern = r"(TO|FROM|接至|接自)[:：-]([A-Z0-9_-]+)"
    pairs = []
    for pair in _markers(words, pattern):
        if len(pair) != 2 or {p[0] for p in pair} != {p[0] for p in selected}:
            continue
        slots = {}
        for unit, kind, rect in pair:
            end = -1 if kind in ("TO", "接至") else 0
            hits = [(r, i) for r in routes[unit] for i in (0, -1)
                    if r.polyline and rect.distance(Point(r.polyline[i])) <= .75 * _frame(r)[2]]
            if len(hits) == 1 and hits[0][1] == end and (unit, hits[0][0]) in selected:
                slots[end] = unit, hits[0][0]
        if len(slots) == 2:
            pairs.append([slots[-1], slots[0]])
    return pairs[0] if len(pairs) == 1 else None


def aligned_views(wires, cells):
    """Find repeated regions corroborated by a single access row per physical label.

    A common positive homothety needs three non-collinear labelled anchors. Only
    the routes that agree in *all* contours and bends are eligible, never a page.
    Return both the aligned codes and reversible coordinate transforms.
    """
    groups: dict[tuple[str, str], dict] = defaultdict(dict)
    for label, pairs in wires.items():
        if len(pairs) != 2 or len(cells.get(label, ())) != 1:
            continue
        (u, left), (v, right) = sorted(pairs, key=lambda pair: pair[0])
        if u != v and left.panels and right.panels and left.directed == right.directed:
            groups[u, v][label] = left, right
    matched: set[str] = set()
    transforms: dict[tuple[str, str], tuple[float, tuple[float, float]]] = {}
    for (source, target), group in groups.items():
        if len(group) < 3:
            continue
        pairs = list(group.values())
        anchors = [(_frame(a), _frame(b)) for a, b in pairs]
        size = median(a[2] for a, _ in anchors)
        # Bound the pairwise slope estimate, then verify every actual route.
        sample = anchors[::max(1, len(anchors) // 64)]
        slopes = [(b[j]-d[j]) / (a[j]-c[j]) for i, (a, b) in enumerate(sample)
                  for c, d in sample[:i] for j in (0, 1) if abs(a[j]-c[j]) >= 3*size]
        if not slopes or (scale := median(slopes)) <= 0:
            continue
        x, y = [median(b[j]-a[j]*scale for a, b in anchors) for j in (0, 1)]
        valid = {label: _frame(a)[:2] for label, (a, b) in group.items()
                 if _matches(a, b, (0, 0, size), (x, y, scale*size))}
        if len(valid) < 3:
            continue
        a, b, *others = valid.values()
        if any(abs((b[0]-a[0])*(c[1]-a[1]) - (b[1]-a[1])*(c[0]-a[0])) > size**2 for c in others):
            matched.update(valid)
            scale_float = float(scale)
            offset = (float(x), float(y))
            transforms[source, target] = (scale_float, offset)
            transforms[target, source] = (
                1.0 / scale_float,
                (-offset[0] / scale_float, -offset[1] / scale_float),
            )
    return matched, transforms


def aligned_details(wires, cells):
    return aligned_views(wires, cells)[0]
