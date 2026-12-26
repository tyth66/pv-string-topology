"""Group touching vector strokes without rasterizing an entire sheet."""
from collections import defaultdict

import numpy as np
from shapely import STRtree, box


def spatial_groups(items, shapes, searches, **kwargs):
    parent = list(range(len(items)))

    def find(index):
        while parent[index] != index:
            parent[index] = parent[parent[index]]
            index = parent[index]
        return index

    tree = STRtree(shapes)
    for start in range(0, len(items), 256):
        rows, hits = tree.query(searches[start:start + 256], **kwargs)
        rows += start
        mask = rows < hits
        for i, j in zip(rows[mask].tolist(), hits[mask].tolist()):
            left, right = find(i), find(j)
            if left != right:
                parent[right] = left
    groups = defaultdict(list)
    for i, item in enumerate(items):
        groups[find(i)].append(item)
    return groups.values()


def stroke_components(paths, tolerance):
    if not paths:
        return []
    # Retraced strokes share one spatial query. Keep every original sequence number.
    by_bounds = defaultdict(list)
    for path in paths:
        by_bounds[tuple(path["bbox_pt"])].append(path)
    boxes = list(by_bounds)
    components = []
    for group in nearby_boxes(boxes, tolerance):
        items = [p for b in group for p in by_bounds[b]]
        bbox = [min(v[0] for v in group), min(v[1] for v in group),
                max(v[2] for v in group), max(v[3] for v in group)]
        components.append({"paths": items, "bbox": bbox,
                           "center": ((bbox[0] + bbox[2]) / 2, (bbox[1] + bbox[3]) / 2),
                           "span": max(bbox[2] - bbox[0], bbox[3] - bbox[1])})
    return components


def nearby_boxes(boxes, tolerance):
    x, y, u, v = np.array(boxes).T
    return spatial_groups(boxes, box(x, y, u, v), box(x-tolerance, y-tolerance, u+tolerance, v+tolerance))
