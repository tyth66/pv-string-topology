"""Reconstruct local cable passages through repeated module outlines."""
from typing import Any

from collections import defaultdict
from itertools import pairwise
from math import hypot
from typing import NamedTuple

from shapely import union_all
from shapely.geometry import LineString, box


# Distances to the cable axis are fractions of the module short side.
# Use half the normal outline inset as both the centre band and the
# minimum advantage over another passage before suppressing an edge.
_CENTER_BAND = .075


class _Hit(NamedTuple):
    station: float
    bounds: tuple
    offset: float
    shallow: bool = False
    terminal: bool = False


def _terminal_hit(line, hit, short, neighbors):
    # Extend only the projected station along the terminal tangent. The actual
    # endpoint must already be inside the box, pointing at the module centre.
    start = hit.station == 0
    x, y = line.coords[0 if start else -1][:2]
    for point in (line.coords[1:] if start else line.coords[-2::-1]):
        dx, dy = x - point[0], y - point[1]
        length = hypot(dx, dy)
        if length:
            break
    else:
        return None
    left, top, right, bottom = hit.bounds
    cx, cy = (left + right) / 2 - x, (top + bottom) / 2 - y
    along = (cx * dx + cy * dy) / length
    offset = (cx * dy - cy * dx) / length / short
    lateral = abs(offset)
    if along <= 0:
        return None
    if lateral <= .1 and neighbors[0].offset <= .1:
        return _Hit(hit.station + (-along if start else along), hit.bounds, lateral, terminal=True)
    # A displaced straight leg must show the same signed offset through two interior cells.
    if lateral <= .15:
        for neighbor in neighbors:
            left, top, right, bottom = neighbor.bounds
            u, v = (left + right) / 2 - x, (top + bottom) / 2 - y
            if (neighbor.shallow or not 0 < -(u * dx + v * dy) / length <= length + .01 * short
                    or abs((u * dy - v * dx) / length / short - offset) > .01):
                return None
        return _Hit(hit.station + (-along if start else along), hit.bounds, lateral, terminal=True)


def _return_bend(line, sequence, short):
    # At a U-turn the centre can project onto the crossbar instead of the row.
    # Allow compressed projections only at interior bends in distinct, aligned cells.
    if len(line.coords) != 4 or len(sequence) < 4:
        return False
    a, b, c, d = [point[:2] for point in line.coords]
    axis = int(abs(a[0] - b[0]) < abs(a[1] - b[1]))
    across = 1 - axis
    if (max(abs(a[across] - b[across]), abs(b[axis] - c[axis]), abs(c[across] - d[across])) > .01 * short
            or (b[axis] - a[axis]) * (d[axis] - c[axis]) >= 0):
        return False
    for first, second in pairwise(sequence):
        if second.station - first.station > .75 * short:
            continue
        x, y = first.bounds, second.bounds
        if (max(x[axis], y[axis]) < min(x[axis + 2], y[axis + 2])
                or abs(x[across] - y[across]) > .05 * short):
            return False
        if not any(all(rect[i] + .15 * short < turn[i] < rect[i + 2] - .15 * short for i in (0, 1))
                   for turn in (b, c) for rect in (x, y)):
            return False
    return True


def _terminal_rows(line, sequence, short):
    """A final straight leg through three cell centres can remain measurable despite a distant crossing."""
    for end, step in ((0, 1), (-1, -1)):
        x, y = line.coords[end][:2]
        a, b = line.coords[end + step][:2]
        row = [sequence[end + i * step] for i in range(3)]
        left, top, right, bottom = row[0].bounds
        if hypot((left + right) / 2 - x, (top + bottom) / 2 - y) > .2 * short:
            continue
        offsets = [h.offset for h in row]
        steps = [abs(u.station - v.station) / short for u, v in pairwise(row)]
        if (max(offsets) <= .2 and max(offsets) - min(offsets) <= .05
                and abs(row[2].station - row[0].station) <= hypot(a - x, b - y) + .05 * short
                and min(steps) > .75):
            # A tilted outline's bounding box is wider than its pitch. Only a
            # centred, regularly spaced row measures that pitch independently.
            radius = .5
            if max(offsets) <= _CENTER_BAND and abs(steps[0] - steps[1]) <= .05:
                radius = min(radius, max(steps) / 2)
            yield row[0].bounds, radius


def local_sequences(outlines, tree, short):
    """Resolve crossings within one size class using only source geometry."""
    hits = defaultdict(list)
    for outline in outlines:
        center = outline.centroid
        core = outline.buffer(-short * .15)
        for index in tree.query(outline.buffer(-short * .1), predicate="intersects"):
            line = tree.geometries[index]
            hit = _Hit(line.project(center), outline.bounds, line.distance(center) / short, not core.intersects(line))
            if not hit.shallow or (hit.offset <= .4 and hit.station in (0, line.length)):
                hits[index].append(hit)

    def spaced(sequence):
        return all(b.station - a.station > .75 * short for a, b in pairwise(sequence))

    centered: Any = defaultdict(dict)
    terminals: Any = defaultdict(dict)
    edges: set[Any] = set()
    for index, sequence in hits.items():
        sequence.sort()
        if len(sequence) < 2:
            continue
        # Two clipped tips alone can be a text stroke. Require a measured interior hit.
        if len(sequence) >= 3:
            line = tree.geometries[index]
            for end, step in ((0, 1), (-1, -1)):
                hit = sequence[end]
                if .1 < hit.offset <= .4 and hit.station in (0, line.length):
                    tip = _terminal_hit(line, hit, short, (sequence[end + step], sequence[end + 2 * step]))
                    if tip:
                        sequence[end] = tip
        sequence[:] = [h for h in sequence if not h.shallow]
        if len(sequence) >= 3:
            for bounds, radius in _terminal_rows(tree.geometries[index], sequence, short):
                terminals[bounds][index] = radius
        if len(sequence) >= 2 and spaced(sequence) and all(h.offset <= _CENTER_BAND for h in sequence):
            for hit in sequence:
                centered[hit.bounds][index] = hit.offset
            edges.update(frozenset((a.bounds, b.bounds)) for a, b in pairwise(sequence))

    for index, sequence in hits.items():
        if len(sequence) < 2:
            continue
        # Preserve competing centre-to-centre edges, even on a partially offset run.
        alternatives = {}
        for hit in sequence:
            runs = centered[hit.bounds]
            if len(runs) == 1 and index not in runs:
                alternatives[hit.bounds] = hit.offset - next(iter(runs.values()))
        if len(alternatives) == len(sequence) and all(
            max(alternatives[a.bounds], alternatives[b.bounds]) > _CENTER_BAND or frozenset((a.bounds, b.bounds)) in edges
            for a, b in pairwise(sequence)
        ):
            continue
        # A diagonal transfer can clip another string between two centred hits.
        # Remove only interior crossings, then check spacing on the resulting run.
        if sequence[0].offset <= .1 and sequence[-1].offset <= .1:
            grazes = {h.bounds for h in sequence if h.bounds in alternatives and h.offset > .3}
            for prev, hit, nxt in zip(sequence, sequence[1:], sequence[2:]):
                tips = terminals[hit.bounds]
                if (len(tips.keys() | centered[hit.bounds].keys()) != 1
                        or hit.offset <= next(iter(tips.values()), .5)):
                    continue
                if (max(prev.offset, nxt.offset) <= .1 and
                        all(abs(prev.bounds[i] - nxt.bounds[i]) > short / 2 for i in (0, 1))):
                    grazes.add(hit.bounds)
            direct = [h for h in sequence if h.bounds not in grazes]
            if all(h.offset <= .1 for h in direct):
                sequence = direct
        if spaced(sequence) or _return_bend(tree.geometries[index], sequence, short):
            yield (index, [list(h.bounds) for h in sequence],
                   [list(h.bounds) for h in sequence if h.terminal])


def adjacent_labels(route, labels, *, use_center=False):
    """Find labels next to the actual cable and its cells, including labels in array gaps."""
    axis = LineString(route["axis"])
    x, y, u, v = route["outlines"][0]
    short = min(u - x, v - y)
    # Keep competitors a quarter cell beyond the acceptance radius as well.
    for i in labels.query(axis, predicate="dwithin", distance=1.25 * short):
        label = labels.geometries[i]
        anchor = label.centroid if use_center else label
        if any(box(*r).distance(anchor) <= short / 2 for r in route["outlines"]):
            yield label.bounds, axis.distance(anchor), short


def repeated_caption(label, member_ids, units, observed, passages):
    """Verify a caption outside the array against the same complete cable in two measured views."""
    if label["count"] != len(member_ids) or not label.get("mppt") or len(units) < 2:
        return False
    for uid in units:
        copies = [item for item in observed[uid]["labels"] if item["code"] == label["code"]]
        if len(copies) != 1 or any(copies[0].get(k) != label[k] for k in ("count", "mppt")):
            return False
        caption = box(*copies[0]["bbox"])
        distances: dict[Any, Any] = {}
        for route, group in passages[uid]:
            distance = LineString(route["axis"]).distance(caption)
            if group not in distances or distance < distances[group][0]:
                x, y, u, v = route["outlines"][0]
                distances[group] = distance, min(u - x, v - y)
        distance, short = distances[member_ids]
        if distance > 1.25 * short or any(
                d <= distance + short / 4 for key, (d, _) in distances.items() if key != member_ids):
            return False
    return True


def label_binding(label_ref, member_ids, nearby, expected, sid, issues, *, counted):
    """Compare the claimed members with the distinct source paths beside a printed label."""
    ranked = sorted(nearby.items(), key=lambda item: item[1][0])
    refs = [label_ref, *expected.values()]
    if ranked:
        observed, (distance, short, ref, outlines) = ranked[0]
        separated = len(ranked) == 1 or ranked[1][1][0] - distance > short / 4
        if counted and not separated and distance < ranked[1][1][0]:
            # A long caption may graze the neighbouring U-turn. Only corroborate the
            # nearest axis when its original cells cover almost the entire caption.
            caption = box(*label_ref["bbox"])

            def coverage(cells):
                return union_all([box(*r) for r in cells]).intersection(caption).area / caption.area

            separated = coverage(outlines) >= .9 and all(coverage(row[3]) <= .1 for _, row in ranked[1:])
        # A rotated caption can span neighbouring runs. Verify its centre against
        # the original cells and require most of the ink to lie on that run.
        within = distance <= short
        if len(ranked) == 1 and short < distance <= 1.25 * short:
            # A caption between the two legs can be fully enclosed by a single traced run.
            cells = union_all([box(*r) for r in outlines])
            caption = box(*label_ref["bbox"])
            within = cells.envelope.covers(caption) and cells.intersection(caption).area >= .9 * caption.area
        if "layout" in label_ref and short < distance <= 1.25 * short:
            caption = box(*label_ref["bbox"])
            within = union_all([box(*r) for r in outlines]).intersection(caption).area > caption.area / 2
        if within and separated and None not in observed:
            if observed == member_ids:
                return "supported"
            issues.append(dict(type="original_label_binding_conflict", string_id=sid,
                               source_ref=label_ref, source_refs=[*refs, ref],
                               description="原图串号旁的走线与当前组串的组件集合不同，核对编号与路径。"))
            return "conflict"
    refs.extend(ref for _, (_, _, ref, _) in ranked[:2] if ref not in refs)
    issues.append(dict(type="original_label_review", reason="label_path_ambiguous", string_id=sid,
                       source_ref=label_ref, source_refs=refs,
                       description="无法从串号位置唯一确定对应走线，请核对原图的引线和相邻组串。"))
    return "insufficient"
