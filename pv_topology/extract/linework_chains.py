"""Join segment endpoints while keeping geometric crossings separate."""

import numpy as np
from shapely import points
from shapely.strtree import STRtree

from pv_topology.contracts.geometry import interior_passages as interior_passages


def endpoint_chains(segments, tolerance, *, joinable=None, blocked=()):
    ends = [point for segment in segments for point in segment]
    if not ends:
        return
    if len(ends) == 2:
        yield ends, [0]
        return
    # Packed strokes may rule out joining most endpoints. Preserve segment
    # order and both ends in the graph, but index only eligible junctions.
    active = None
    if blocked:
        active = np.fromiter((i for i, p in enumerate(ends) if p not in blocked), dtype=np.intp)
        if not len(active):
            for i in range(0, len(ends), 2):
                yield ends[i:i+2], [i // 2]
            return
    vertices = points(ends if active is None else [ends[i] for i in active])
    tree = STRtree(vertices)
    # Each batched spatial query returns matches grouped by input row. Store
    # just the offsets and neighbour indices, including caller-specific exclusions.
    offsets: np.ndarray = np.zeros(len(ends) + 1, dtype=np.int64)
    chunks = []
    for start in range(0, len(vertices), 1024):
        chunk = vertices[start:start + 1024]
        rows, matches = tree.query(chunk, predicate="dwithin", distance=tolerance)
        source = rows + start if active is None else active[rows + start]
        if active is not None:
            matches = active[matches]
        mask = source // 2 != matches // 2
        rows, matches = rows[mask], matches[mask]
        if joinable is not None:
            keep = [bool(joinable(i, j)) for i, j in zip(source[mask].tolist(), matches.tolist())]
            rows, matches = rows[keep], matches[keep]
        counts = np.bincount(rows, minlength=len(chunk))
        if active is None:
            offsets[start + 1:start + 1 + len(chunk)] = counts
        else:
            offsets[active[start:start + len(chunk)] + 1] = counts
        chunks.append(matches)
    np.cumsum(offsets, out=offsets)
    joins = np.concatenate(chunks)
    del chunks, vertices, tree
    seen = bytearray(len(ends))
    for start in range(len(ends)):
        if seen[start]:
            continue
        free = []
        component = []
        pending = [start]
        branched = False
        seen[start] = 1
        while pending:
            end = pending.pop()
            component.append(end)
            partner = end ^ 1
            if not seen[partner]:
                seen[partner] = 1
                pending.append(partner)
            first, stop = int(offsets[end]), int(offsets[end + 1])
            if first == stop:
                free.append(end)
            elif first + 1 == stop:
                other = int(joins[first])
                if not seen[other]:
                    seen[other] = 1
                    pending.append(other)
            else:
                branched = True
                for other in joins[first:stop].tolist():
                    if not seen[other]:
                        seen[other] = 1
                        pending.append(other)
        if len(free) != 2 or branched:
            yield None, sorted({end // 2 for end in component})
            continue
        end = min(free)
        path = [ends[end]]
        indices = []
        while True:
            indices.append(end // 2)
            other = end ^ 1
            path.append(ends[other])
            if offsets[other] == offsets[other + 1]:
                break
            end = int(joins[offsets[other]])
        yield path, indices
