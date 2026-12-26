"""Join segment endpoints while keeping geometric crossings separate."""

from shapely import points
from shapely.strtree import STRtree

from pv_topology.contracts.geometry import interior_passages as interior_passages


def endpoint_chains(segments, tolerance, *, joinable=None):
    ends = [point for segment in segments for point in segment]
    if not ends:
        return
    if len(ends) == 2:
        yield ends, [0]
        return
    vertices = points(ends)
    tree = STRtree(vertices)
    joins: list[list[int]] = [[] for _ in ends]
    for start in range(0, len(ends), 1024):
        rows, matches = tree.query(vertices[start:start + 1024], predicate="dwithin", distance=tolerance)
        for row, match in zip(rows.tolist(), matches.tolist()):
            i = row + start
            if match // 2 != i // 2 and (joinable is None or joinable(i, match)):
                joins[i].append(match)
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
