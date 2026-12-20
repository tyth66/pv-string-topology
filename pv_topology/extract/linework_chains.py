"""Join segment endpoints while keeping geometric crossings separate."""

from shapely import get_parts, line_merge
from shapely.geometry import Point
from shapely.strtree import STRtree


def interior_passages(line, crossing, center):
    """Rank connected interior crossings by their distance to the component center."""
    parts = [crossing] if crossing.geom_type == "LineString" else get_parts(line_merge(crossing))
    passages = []
    for part in parts:
        if part.length > 0:
            start, end = sorted(line.project(Point(part.coords[i])) for i in (0, -1))
            passages.append((part.distance(center), start, end))
    return sorted(passages)


def endpoint_chains(segments, tolerance, *, joinable=None):
    ends = [point for segment in segments for point in segment]
    points = [Point(end) for end in ends]
    tree = STRtree(points)
    joins = [[int(j) for j in tree.query(point, predicate="dwithin", distance=tolerance)
              if j // 2 != i // 2 and (joinable is None or joinable(i, int(j)))]
             for i, point in enumerate(points)]
    remaining = set(range(len(ends)))
    for start in range(len(ends)):
        if start not in remaining:
            continue
        component = set()
        pending = [start]
        while pending:
            end = pending.pop()
            if end in component:
                continue
            component.add(end)
            pending.extend([end ^ 1, *joins[end]])
        remaining.difference_update(component)
        free = sorted(end for end in component if not joins[end])
        if len(free) != 2 or any(len(joins[end]) > 1 for end in component):
            yield None, sorted({end // 2 for end in component})
            continue
        end = free[0]
        path = [ends[end]]
        indices = []
        while True:
            indices.append(end // 2)
            other = end ^ 1
            path.append(ends[other])
            if not joins[other]:
                break
            end, = joins[other]
        yield path, indices
