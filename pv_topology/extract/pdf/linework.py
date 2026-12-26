#!/usr/bin/env python3
"""Recover candidate centerlines from filled or stroked vector PDF cable styles."""
from typing import Any
import argparse
import json
from collections import Counter, defaultdict
from itertools import pairwise
from math import dist, isfinite
from pathlib import Path
import sys

from shapely.geometry import LineString, MultiLineString, MultiPoint, Polygon, box

from pv_topology.extract.sources import inspect_pdf, source_info
from pv_topology.extract.linework_chains import endpoint_chains


ENCODINGS = ("filled-triangles", "filled-stroked-ribbons", "stroked-polylines")
COLOR_TOLERANCE = 0.002


def color_in(color, palette):
    """Match a PDF-measured colour against a calibrated palette without exposing float noise."""
    return any(len(color) == len(target) and all(abs(a - b) <= COLOR_TOLERANCE for a, b in zip(color, target))
               for target in palette)


def midpoint(a, b):
    return tuple((x + y) / 2 for x, y in zip(a, b))


def triangle(items, digits):
    if len(items) != 3 or any(item[0] != "l" for item in items):
        return None
    def point(v):
        return round(v[0], digits), round(v[1], digits)

    (_, a, b), (_, c, d), (_, e, f) = items
    x, y, z = point(a), point(b), point(d)
    if b == c and d == e and f == a:
        return {x, y, z} if x != y and y != z and x != z else None
    edges = [frozenset((x, y)), frozenset((point(c), z)), frozenset((point(e), point(f)))]
    vertices = set().union(*edges)
    if len(vertices) == 3 and len(set(edges)) == 3 and all(len(edge) == 2 for edge in edges):
        return vertices
    return None


def strip_outline(first, second):
    if not first or not second or len(first & second) != 2:
        return None
    outline = Polygon(sorted(first)).union(Polygon(sorted(second)))
    if outline.geom_type == "Polygon" and len(outline.exterior.coords) == 5:
        return outline
    return None


def strip_axis(outline):
    return _axis(list(outline.exterior.coords))


def _axis(corners):
    sizes = [dist(a, b) for a, b in zip(corners, corners[1:])]
    pair = min((0, 1), key=lambda i: sizes[i] + sizes[i + 2])
    ends = tuple(midpoint(corners[i], corners[i + 1]) for i in (pair, pair + 2))
    length = dist(*ends)
    dx, dy = ((b - a) / length for a, b in zip(*ends))
    width = max(abs(dx * (corners[i + 1][1] - corners[i][1]) - dy * (corners[i + 1][0] - corners[i][0]))
                for i in (pair, pair + 2))
    return ends, width


def hull_width(corners):
    """Smallest distance between two parallel support lines of a convex point set."""
    hull = MultiPoint(corners).convex_hull
    if hull.geom_type != "Polygon":
        return None
    corners = list(hull.exterior.coords)[:-1]
    return min(max(abs((b[0] - a[0]) * (y - a[1]) - (b[1] - a[1]) * (x - a[0])) / dist(a, b)
                   for x, y in corners)
               for a, b in pairwise(corners + corners[:1]))


def cable_widths(path):
    """Perpendicular widths across the axis of each filled cable strip, not its bounding box.

    A diagonal strip has a large bounding box, so its short side is not its width. Straight single
    triangles and ribbon paths of whole two-triangle strips are measured across their parallel long
    edges. Anything else is not cable-shaped and falls back to the caller's bounding-box test.
    """
    items = path["items"]
    if not items or any(item[0] != "l" for item in items):
        return []
    if len(items) == 3:
        width = hull_width([tuple(point) for item in items for point in item[1:]])
        return [] if width is None else [width]
    if len(items) % 6 == 0:
        return [width for _, width in ribbon_axes(items)]
    return []


def join_strips(strips, tolerance):
    points = list(strips[0])
    if len(strips) > 1:
        nearest = [min(dist(point, end) for end in (strips[1][0], strips[1][-1]))
                   for point in (points[0], points[-1])]
        if nearest[0] == nearest[1]:
            return None
        if nearest[0] < nearest[1]:
            points.reverse()
    for strip in strips[1:]:
        start, end = dist(points[-1], strip[0]), dist(points[-1], strip[-1])
        if min(start, end) > tolerance or start == end:
            return None
        segment = strip if start < end else strip[::-1]
        points[-1] = midpoint(points[-1], segment[0])
        points.extend(segment[1:])
    return points


def _ribbon_axis(first, second):
    if not first or not second or len(first & second) != 2:
        return None
    # Each strip consists of triangles sharing a diagonal. Opposite tips
    # give its four boundary edges directly; keep the union's clockwise order.
    a, b, c = sorted(first)
    tip, = first - second
    opposite, = second - first
    u, v = (c, b) if tip == a else (a, c) if tip == b else (b, a)
    dx, dy = v[0] - u[0], v[1] - u[1]
    left = dx * (tip[1] - u[1]) - dy * (tip[0] - u[0])
    right = dx * (opposite[1] - u[1]) - dy * (opposite[0] - u[0])
    if left * right >= 0:
        outline = strip_outline(first, second)
        return strip_axis(outline) if outline is not None else None
    if left < 0:
        return _axis((tip, u, opposite, v, tip))
    if tip == a:
        return _axis((v, opposite, u, tip, v))
    return _axis((tip, v, opposite, u, tip))


def ribbon_axes(items):
    if not items or len(items) % 6:
        return []
    axes = []
    for i in range(0, len(items), 6):
        axis = _ribbon_axis(triangle(items[i:i + 3], 4), triangle(items[i + 3:i + 6], 4))
        if axis is None:
            return []
        axes.append(axis)
    return axes


def _drawing_frames(paths, bounds):
    """Identify the four outer edges on the full sheet, including a retraced title block edge."""
    x0, y0, x1, y1 = bounds
    for path in paths:
        if path["type"] != "fs" or path["width_pt"] or len(path["items"]) != 24:
            continue
        a, b, c, d = path["bbox_pt"]
        if c - a < .9 * (x1 - x0) or d - b < .9 * (y1 - y0):
            continue
        axes = ribbon_axes(path["items"])
        if not axes:
            continue
        widths = [w for _, w in axes]
        tolerance = min(widths) / 4
        if max(widths) - min(widths) > tolerance:
            continue
        xs, ys = zip(*(point for edge, _ in axes for point in edge))
        left, right, top, bottom = min(xs), max(xs), min(ys), max(ys)
        corners = [(left, top), (right, top), (right, bottom), (left, bottom), (left, top)]
        if not all(any(min(max(dist(p, a), dist(q, b)), max(dist(q, a), dist(p, b))) <= tolerance
                       for (a, b), _ in axes) for p, q in pairwise(corners)):
            continue
        seqnos = [path["seqno"]]
        border = LineString(corners).buffer(tolerance)
        for other in paths:
            if (other["type"] != "fs" or other["width_pt"] or len(other["items"]) != 6
                    or other["fill"] != path["fill"]):
                continue
            for edge, width in ribbon_axes(other["items"]):
                if width <= max(widths) + tolerance and border.covers(LineString(edge)):
                    seqnos.append(other["seqno"])
        yield {"seqnos": seqnos, "bbox_pt": path["bbox_pt"]}


def dedupe_ribbon_runs(ribbons, tolerance):
    """Fold a run whose axis repeats part of a longer same-fill ribbon into that ribbon."""
    kept: list[Any] = []
    for points, seqnos in sorted(ribbons, key=lambda item: -LineString(item[0]).length):
        line = LineString(points)
        for longer, owner, _ in kept:
            if line.length <= longer.length + tolerance and longer.buffer(tolerance).covers(line):
                owner.extend(seqnos)
                break
        else:
            kept.append((line, list(seqnos), points))
    return [(points, seqnos) for _, seqnos, points in kept]


def ribbon_paths(paths, args):
    tolerance = getattr(args, "ribbon_join_tolerance", None)
    unique: Any = defaultdict(dict)
    for path in paths:
        if path["type"] != "fs" or path["width_pt"] != 0:
            continue
        x0, y0, x1, y1 = path["bbox_pt"]
        if max(x1 - x0, y1 - y0) < args.min_span:
            continue
        axes = ribbon_axes(path["items"])
        if not axes or not all(args.width_range[0] <= width <= args.width_range[1] for _, width in axes):
            continue
        points = join_strips([ends for ends, _ in axes], args.join_tolerance)
        line = LineString(points) if points else None
        if line is None or not line.is_simple:
            yield path["fill"], [path["seqno"]], points, "ribbon_seam"
        elif (len(axes) == 4 and line.is_ring
              and line.hausdorff_distance(box(*line.bounds).boundary) <= min(width for _, width in axes) / 4):
            yield path["fill"], [path["seqno"]], points, "closed_rectangle"
        else:
            axis = tuple(tuple(round(value, 3) for value in point) for point in points)
            key = min(axis, axis[::-1])
            _, seqnos = unique[path["fill"]].setdefault(key, (points, []))
            seqnos.append(path["seqno"])
    for fill, by_axis in unique.items():
        ribbons = dedupe_ribbon_runs(list(by_axis.values()), tolerance or args.join_tolerance)
        if tolerance is None:
            for points, seqnos in ribbons:
                yield fill, seqnos, points, "ribbon_seam"
            continue
        endpoints = [(points[0], points[-1]) for points, _ in ribbons]
        for chain, indices in endpoint_chains(endpoints, tolerance):
            seqnos = [seq for i in indices for seq in ribbons[i][1]]
            if chain is None:
                yield fill, seqnos, None, "endpoint_branch_or_loop"
            else:
                points = join_strips([ribbons[i][0] for i in indices], tolerance)
                yield fill, seqnos, points, "ribbon_seam"


def triangle_strips(paths, *, footprints=None):
    triangles = {}
    for path in paths:
        if path["type"] == "f" and (vertices := triangle(path["items"], 2)):
            triangles[path["seqno"]] = (path["fill"], vertices)
    for seq, (fill, first) in sorted(triangles.items()):
        second = triangles.get(seq + 1)
        if second is None or second[0] != fill:
            continue
        outline = strip_outline(first, second[1])
        if outline is None:
            continue
        if footprints is not None:
            footprints[seq] = outline
        ends, width = strip_axis(outline)
        yield seq, fill, ends, width, outline.area


def filled_chains(segments):
    # Quantized triangle corners can overlap even when their axes miss by a fraction of the ink width.
    def joinable(i, j):
        a, w, ink = segments[i // 2]
        b, v, other = segments[j // 2]
        return (dist(a[i % 2], b[j % 2]) <= min(w, v) / 4 and ink.intersects(other))

    axes, widths, _ = zip(*segments)
    for chain, indices in endpoint_chains(axes, max(widths) / 4, joinable=joinable):
        parts = [axes[i] for i in indices]
        low, high = min(widths[i] for i in indices), max(widths[i] for i in indices)
        points = join_strips(parts, high / 4) if chain and high <= 1.3 * low else None
        if points and (line := LineString(points)).is_simple:
            yield line, indices
        else:
            yield None, indices


def filled_cables(paths):
    """Recover open chains from pairs of adjacent, equally coloured triangle fills."""
    layers = {p["seqno"]: p.get("layer") for p in paths if p["type"] == "f"}
    footprints: dict[int, Polygon] = {}
    groups = defaultdict(list)
    used = set()
    for seq, fill, ends, width, area in triangle_strips(paths, footprints=footprints):
        length = dist(*ends)
        if seq in used or layers[seq] != layers[seq + 1] or length <= 3 * width or width * length > 1.55 * area:
            continue
        used.add(seq + 1)
        groups[fill, layers[seq]].append((seq, (ends, width, footprints[seq])))
    for rows in groups.values():
        for line, indices in filled_chains([part for _, part in rows]):
            if line is None or line.is_closed:
                continue
            ids = [rows[i][0] for i in indices]
            bounds = MultiLineString([footprints[seq].exterior for seq in ids]).bounds
            yield dict(seqnos=[n for seq in ids for n in (seq, seq + 1)],
                       points=[list(p) for p in line.coords], bbox=list(bounds))


def triangle_paths(paths, args):
    yield from triangle_chains(triangle_strips(paths), args.width_range, args.min_span, args.join_tolerance)


def triangle_chains(strips, width_range, min_span, join_tolerance):
    strips_by_fill: dict[Any, Any] = {}
    used = set()
    for seq, fill, ends, width, area in strips:
        length = dist(*ends)
        if (seq in used or not width_range[0] <= width <= width_range[1]
                or length < min_span or width * length / area > 1.55):
            continue
        used.add(seq + 1)
        strips_by_fill.setdefault(fill, []).append(
            (seq, *(tuple(round(value, 3) for value in end) for end in ends)))

    for fill, strips in strips_by_fill.items():
        segments = [(a, b) for _, a, b in strips]
        for path, indices in endpoint_chains(segments, join_tolerance):
            seqnos = [seq for i in indices for seq in (strips[i][0], strips[i][0] + 1)]
            yield fill, seqnos if path else sorted(seqnos), path, "self_intersection" if path else "endpoint_branch_or_loop"


def _seqno_bbox(paths, seqnos):
    boxes = [path["bbox_pt"] for path in paths if path["seqno"] in seqnos]
    if not boxes:
        return None
    return [min(item[0] for item in boxes), min(item[1] for item in boxes),
            max(item[2] for item in boxes), max(item[3] for item in boxes)]


def triangle_width_bands(page, bounds, cable):
    """Build bounded trial ranges from repeated, measurable strips of the calibrated colors."""
    fills = [tuple(fill) for fill in cable["fill"]]
    x0, y0, x1, y1 = bounds
    paths = []
    for path in page["paths"]:
        if path["fill"] is None or not color_in(path["fill"], fills):
            continue
        a, b, c, d = path["bbox_pt"]
        if x0 <= a and c <= x1 and y0 <= b and d <= y1:
            paths.append({**path, "fill": tuple(path["fill"])})
    strips = [strip for strip in triangle_strips(paths)
              if (length := dist(*strip[2])) >= cable["min_span"] and strip[3] * length / strip[4] <= 1.55]
    widths = Counter(round(strip[3], 2) for strip in strips)
    peaks = sorted(width for width, count in widths.most_common(8) if count > 1 and width > 0)
    if len(peaks) < 2:
        return strips, []
    low, high = cable["width_range"]
    measured_high = max(high, peaks[-1] + .015)
    bands = {(max(.001, width - .015), width + .015) for width in peaks}
    for left, right in pairwise(peaks):
        if right - left > .03:
            boundary = round((left + right) / 2, 3)
            bands.add((boundary, measured_high))
            if low < boundary:
                bands.add((low, boundary))
    return strips, sorted({tuple(round(value, 3) for value in band) for band in bands - {(low, high)}})


def stroked_subpaths(path):
    """Split the drawing into uninterrupted runs and keep original item offsets."""
    dashes = (path.get("dashes") or "[] 0").partition("]")[0]
    if path["type"] != "s" or not path["stroke"] or "".join(dashes.split()) != "[":
        return
    points: list[Any] = []
    linear = True
    start = 0
    items = path["items"]
    for i, (op, *args) in enumerate(items):
        if points and (op not in ("l", "c") or tuple(args[0]) != points[-1]):
            if linear and len(points) > 1:
                yield points, {"seqno": path["seqno"], "start": start, "stop": i}
            points = []
        if op in ("l", "c"):
            a, b = tuple(args[0]), tuple(args[-1])
            if not points:
                start = i
                points = [a]
                linear = True
            linear = linear and op == "l"
            if points[-1] != b:
                points.append(b)
    if linear and len(points) > 1:
        if path.get("close_path") and points[-1] != points[0]:
            points.append(points[0])
        yield points, {"seqno": path["seqno"], "start": start, "stop": len(items)}


def stroke_axes(page, args):
    x0, y0, x1, y1 = args.bounds
    palette = [tuple(color) for color in args.stroke]
    groups: Any = defaultdict(dict)
    candidates: list[Any] = []
    unresolved: list[Any] = []
    frames: list[Any] = []
    rectangles: list[Any] = []

    def record_rectangle(geometry, item):
        a, b, c, d = geometry.bounds
        if a == c or b == d or not geometry.equals(box(a, b, c, d).boundary):
            return False
        sheet = page.get("display_bbox_pt")
        outer = sheet and c - a >= .9 * (sheet[2] - sheet[0]) and d - b >= .9 * (sheet[3] - sheet[1])
        (frames if outer else rectangles).append({**item, "bbox_pt": [a, b, c, d]})
        return True

    for path in page["paths"]:
        color, width = tuple(path.get("stroke") or ()), path["width_pt"]
        eligible = getattr(args, "eligible_seqnos", None)
        if eligible is not None and path.get("seqno") not in eligible:
            continue
        if not color_in(color, palette) or not args.width_range[0] <= width <= args.width_range[1]:
            continue
        for points, ref in stroked_subpaths(path):
            xs, ys = zip(*points)
            a, b, c, d = min(xs), min(ys), max(xs), max(ys)
            if max(c - a, d - b) < args.min_span or c < x0 or a > x1 or d < y0 or b > y1:
                continue
            item = {"page": page["page"], "seqnos": [ref["seqno"]], "path_items": [ref], "stroke": color}
            if not (x0 <= a and c <= x1 and y0 <= b and d <= y1):
                unresolved.append({**item, "reason": "clipped_by_bounds", "bbox_pt": [a, b, c, d]})
                continue
            line = LineString(points)
            if line.is_ring or not line.is_simple:
                if record_rectangle(line, item):
                    continue
                unresolved.append({**item, "reason": "closed_or_self_intersecting_stroke",
                                   "bbox_pt": [a, b, c, d], "polylines_pt": [points]})
                continue
            axis = tuple(tuple(round(value, 3) for value in point) for point in points)
            _, refs = groups[color, round(width, 3)].setdefault(min(axis, axis[::-1]), (points, []))
            refs.append(ref)
    for (color, _), by_axis in groups.items():
        paths = list(by_axis.values())
        endpoints = [(points[0], points[-1]) for points, _ in paths]
        for chain, indices in endpoint_chains(endpoints, args.join_tolerance):
            refs = sorted((ref for i in indices for ref in paths[i][1]), key=lambda ref: (ref["seqno"], ref["start"]))
            item = {"page": page["page"], "seqnos": list(dict.fromkeys(ref["seqno"] for ref in refs)),
                    "path_items": refs, "stroke": color}
            points = join_strips([paths[i][0] for i in indices], args.join_tolerance) if chain else None
            if points and LineString(points).is_simple:
                candidates.append({**item, "points_pt": points})
            else:
                geometry = MultiLineString([paths[i][0] for i in indices])
                if record_rectangle(geometry, item):
                    continue
                unresolved.append({**item, "reason": "ambiguous_stroke_connection",
                                   "bbox_pt": list(geometry.bounds), "polylines_pt": [paths[i][0] for i in indices]})
    return candidates, unresolved, frames, rectangles


def extract(data, args):
    page, = data["pages"]
    if args.encoding == "stroked-polylines":
        candidates, unresolved, frames, rectangles = stroke_axes(page, args)
        return {"source": data["source"], "coordinate_frame": data["coordinate_frame"],
                **({"drawing_frames": frames} if frames else {}),
                **({"closed_rectangles": rectangles} if rectangles else {}),
                "page": page["page"], "bounds_pt": args.bounds, "encoding": args.encoding,
                "width_range_pt": args.width_range, "min_span_pt": args.min_span,
                "join_tolerance_pt": args.join_tolerance, "strokes": args.stroke,
                "candidates": candidates, "unresolved": unresolved}
    x0, y0, x1, y1 = args.bounds
    fills = [tuple(fill) for fill in args.fill]
    frames = []
    if args.encoding == "filled-stroked-ribbons" and page.get("display_bbox_pt"):
        frames = list(_drawing_frames(page["paths"], page["display_bbox_pt"]))
    frame_ink = {seq for frame in frames for seq in frame["seqnos"]}
    paths, clipped = [], []
    for path in page["paths"]:
        if path["seqno"] in frame_ink:
            continue
        if path["fill"] is None or not color_in(tuple(path["fill"]), fills):
            continue
        a, b, c, d = path["bbox_pt"]
        if c <= x0 or a >= x1 or d <= y0 or b >= y1:
            continue
        if not (x0 <= a and c <= x1 and y0 <= b and d <= y1):
            widths = cable_widths(path) or [min(c - a, d - b)]
            if not all(args.width_range[0] <= width <= args.width_range[1] for width in widths):
                continue
            clipped.append({"page": page["page"], "seqnos": [path["seqno"]],
                            "fill": tuple(path["fill"]), "reason": "clipped_by_bounds",
                            "bbox_pt": [a, b, c, d]})
            continue
        paths.append({**path, "fill": tuple(path["fill"])})

    recover = triangle_paths if args.encoding == "filled-triangles" else ribbon_paths
    candidates, unresolved, rectangles = [], clipped, []
    for fill, seqnos, points, reason in recover(paths, args):
        item = {"page": page["page"], "seqnos": seqnos, "fill": fill}
        if reason == "closed_rectangle":
            rectangles.append({**item, "bbox_pt": list(LineString(points).bounds)})
        elif points is None or len(set(points)) < 2 or not LineString(points).is_simple:
            unresolved.append({**item, "reason": reason if points is None else "self_intersection",
                               "bbox_pt": _seqno_bbox(paths, seqnos)})
        else:
            candidates.append({**item, "points_pt": points})
    return {
        "source": data["source"], "coordinate_frame": data["coordinate_frame"],
        **({"drawing_frames": frames} if frames else {}),
        **({"closed_rectangles": rectangles} if rectangles else {}),
        "page": page["page"], "bounds_pt": args.bounds, "encoding": args.encoding,
        "width_range_pt": args.width_range, "min_span_pt": args.min_span,
        "join_tolerance_pt": args.join_tolerance, "fills": args.fill,
        "candidates": candidates, "unresolved": unresolved,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Source PDF or a detailed one-page inspect_source.py export")
    parser.add_argument("--page", type=int, help="One-based page number for a source PDF")
    parser.add_argument("--encoding", choices=ENCODINGS, required=True)
    parser.add_argument("--bounds", type=float, nargs=4, required=True, metavar=("XMIN", "YMIN", "XMAX", "YMAX"))
    parser.add_argument("--fill", type=float, nargs=3, action="append",
                        metavar=("R", "G", "B"), help="Fill channels as exported, repeatable")
    parser.add_argument("--stroke", type=float, nargs=3, action="append",
                        metavar=("R", "G", "B"), help="Stroke channels, repeatable for stroked-polylines")
    parser.add_argument("--width-range", type=float, nargs=2, required=True, metavar=("MIN", "MAX"))
    parser.add_argument("--min-span", type=float, required=True, help="Minimum strip length or ribbon bbox span in pt")
    parser.add_argument("--join-tolerance", type=float, required=True, help="Endpoint tolerance in pt")
    parser.add_argument("--ribbon-join-tolerance", type=float, help="Join adjacent ribbon paths within this distance in pt")
    args = parser.parse_args()
    x0, y0, x1, y1 = args.bounds
    lo, hi = args.width_range
    if not (all(isfinite(v) for v in [*args.bounds, lo, hi, args.min_span, args.join_tolerance])
            and x0 < x1 and y0 < y1 and 0 <= lo <= hi and hi > 0
            and args.min_span > 0 and args.join_tolerance > 0):
        parser.error("Choose finite ordered bounds, a positive maximum width, span, and join tolerance")
    palette = args.stroke if args.encoding == "stroked-polylines" else args.fill
    if not palette or any(not 0 <= channel <= 1 for color in palette for channel in color):
        parser.error("Specify RGB channels in 0..1 with --stroke for stroked-polylines or --fill for filled encodings")
    if args.ribbon_join_tolerance is not None and not (
        args.encoding == "filled-stroked-ribbons" and isfinite(args.ribbon_join_tolerance)
        and args.ribbon_join_tolerance > 0
    ):
        parser.error("--ribbon-join-tolerance needs filled-stroked-ribbons and a positive finite distance")
    if args.source.suffix.lower() == ".pdf":
        if args.page is None:
            parser.error("Choose --page when reading a PDF")
        try:
            data = {"source": source_info(args.source), **inspect_pdf(args.source, args.page)}
        except (OSError, ValueError) as exc:
            parser.exit(1, f"extract_pdf_linework: {exc}\n")
    else:
        if args.page is not None:
            parser.error("--page applies to source PDFs. A one-page export already records the page.")
        data = json.loads(args.source.read_text(encoding="utf-8"))
    if (data.get("coordinate_frame") != "pdf_display_pt" or len(data.get("pages", [])) != 1
            or "paths" not in data["pages"][0]):
        parser.error("Input must be a detailed PDF --page export from inspect_source.py")
    json.dump(extract(data, args), sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
    print()


if __name__ == "__main__":
    main()
