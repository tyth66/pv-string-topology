"""Identify a rigidly displaced serpentine on a regular, axis-aligned module array."""
from dataclasses import dataclass
from statistics import median

from shapely import LineString, Point, STRtree

from .geometry import PanelIndex


@dataclass(frozen=True)
class RegisteredRoute:
    offset: tuple[float, float]
    points: list[tuple[float, float]]
    indices: list[int]
    max_residual: float


def register_serpentine(points, polygons, count):
    """Fit all corners, including both ends, with one shift smaller than a cell.

    The independently read count constrains a fit. It never generates extra members.
    At least two return bends must exhibit the same offset on successive rows.
    """
    if len(points) < 6 or len(points) % 2 or not polygons:
        return None
    if not LineString(points).is_simple:
        return None
    axis = int(abs(points[1][1] - points[0][1]) > abs(points[1][0] - points[0][0]))
    cross = 1 - axis
    spans = [(b[axis] - a[axis], b[cross] - a[cross]) for a, b in zip(points, points[1:])]
    if any(a * b >= 0 for (a, _), (b, _) in zip(spans[::2], spans[2::2])):
        return None
    if any(a * b <= 0 for (_, a), (_, b) in zip(spans[1::2], spans[3::2])):
        return None
    index = PanelIndex(polygons)
    original = {hit.panel_index for hit in index.intersections(points)}
    if not original or len(original) >= count:
        return None
    cells = [index.panels[i] for i in original]
    width = median(r[2] - r[0] for r in cells)
    height = median(r[3] - r[1] for r in cells)
    tolerance = min(width, height) * .05
    pitch = (width, height)[axis]
    if any(abs(segment[1 - i % 2]) > tolerance for i, segment in enumerate(spans)):
        return None
    centers = [poly.centroid for poly in polygons]
    grid = STRtree(centers)
    fits = []
    for start in grid.query(Point(points[0]), predicate="dwithin", distance=pitch):
        offset = (centers[start].x - points[0][0], centers[start].y - points[0][1])
        if abs(offset[cross]) > tolerance or abs(offset[axis]) <= tolerance:
            continue
        shifted = [(x + offset[0], y + offset[1]) for x, y in points]
        anchors = [grid.query(Point(p), predicate="dwithin", distance=tolerance) for p in shifted]
        if any(len(hits) != 1 for hits in anchors):
            continue
        ids = [hit.panel_index for hit in index.intersections(shifted)]
        if len(ids) != count or len(set(ids)) != count or not original < set(ids):
            continue
        if any(abs(index.panels[i][d + 2] - index.panels[i][d] - extent) > tolerance
               for i in ids for d, extent in enumerate((width, height))):
            continue
        line = LineString(shifted)
        residual = max(line.distance(centers[i]) for i in ids)
        if residual > tolerance:
            continue
        if any(abs(centers[a].x - centers[b].x) > 1.05 * width
               or abs(centers[a].y - centers[b].y) > 1.05 * height for a, b in zip(ids, ids[1:])):
            continue
        fits.append(RegisteredRoute(offset, shifted, ids, residual))
    return fits[0] if len(fits) == 1 else None
