"""Distinguish repeated plan geometry and utility callouts from additional strings."""
from collections import Counter
import re

from shapely import LineString, MultiPoint, box

from .ribbon_array import native_labels


def _earth_symbol(route, paths):
    """An orthogonal switchgear branch ending in a stem and three decreasing earth bars."""
    if len(route.panels) != 2 or len(route.polyline) != 3:
        return None
    (x1, y1, x2, y2), (left, top, right, bottom) = route.panels
    width = right - left
    if not (x2 - x1 > 2 * (y2 - y1) and bottom - top > 2 * width > 0):
        return None
    a, b, c = route.polyline
    tol = .08 * width
    x = (left + right) / 2
    if (abs(a[1] - b[1]) > tol or abs(b[0] - x) > tol or abs(c[0] - x) > tol
            or not top < c[1] < bottom or not y1 < a[1] < y2):
        return None
    stems, bars = [], []
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1 or path["items"][0][0] != "l":
            continue
        l, t, r, base = path["bbox_pt"]
        if abs((l + r) / 2 - x) > tol or t < bottom - tol or base > bottom + 3 * width:
            continue
        if r - l < tol and abs(t - bottom) <= tol and base > bottom + tol:
            stems.append((base, path["seqno"]))
        if base - t < tol and tol < r - l <= width:
            bars.append((t, r - l, path["seqno"]))
    if len(stems) != 1 or len(bars) != 3:
        return None
    first, middle, last = sorted(bars)
    if (abs(stems[0][0] - first[0]) <= tol and first[1] > middle[1] > last[1]
            and middle[0] - first[0] > tol and abs(last[0] + first[0] - 2 * middle[0]) < tol):
        return [stems[0][1], first[2], middle[2], last[2]]


def mark_styles(record, routes):
    """Keep the original layer and ink for paths on service plans."""
    if not routes:
        return
    words = record["words"]
    if any("箱变" in word["text"] for word in words):
        for route in routes:
            if not route.directed and (earth := _earth_symbol(route, record["paths"])):
                route.evidence["earth_symbol"] = earth
    if not any(re.search(r"(桥架|清洗系统|电缆路径)平面布置图|灭火器", w["text"]) for w in words):
        return
    paths = {path["seqno"]: path for path in record["paths"]}
    for route in routes:
        inks = [paths[i] for i in route.seqnos]
        route.evidence["layers"] = [p.get("layer") for p in inks]
        route.evidence["gray"] = bool(inks) and all(
            p.get("fill") and len(set(p["fill"])) == 1 and 0 < p["fill"][0] < 1 for p in inks)


def _center(rect):
    return complex((rect[0] + rect[2]) / 2, (rect[1] + rect[3]) / 2)


def _same_path(route, detail, scale, offset, tolerance, *, underlay=False):
    def transform(point):
        z = scale * complex(*point) + offset
        return z.real, z.imag

    line = LineString([transform(p) for p in route.polyline])
    if line.hausdorff_distance(LineString(detail.polyline)) > (.01 if underlay else tolerance):
        return False
    bounds = [box(*rect) for rect in detail.panels]
    for rect in route.panels:
        outline = MultiPoint([transform(p) for p in box(*rect).exterior.coords]).convex_hull
        hits = [i for i, other in enumerate(bounds) if outline.hausdorff_distance(other) <= tolerance]
        if len(hits) != 1:
            return False
        bounds.pop(hits[0])
    return not bounds


def _overview_matches(route, labels, detail_routes):
    # Fit a rotation and uniform scale from the wire ends. Verify every bend,
    # contour and label position, including non-collinear neighbouring strings.
    start, end = complex(*route.polyline[0]), complex(*route.polyline[-1])
    if start == end:
        return
    for detail in detail_routes:
        if detail.code not in labels or len(detail.panels) != len(route.panels):
            continue
        x, y, right, bottom = detail.panels[0]
        size = min(right - x, bottom - y)
        a, b = complex(*detail.polyline[0]), complex(*detail.polyline[-1])
        for first, last in ((a, b), (b, a)):
            scale = (last - first) / (end - start)
            if abs(scale) <= 1:
                continue
            offset = first - scale * start

            def aligned(other):
                return (other.code in labels and
                        abs(labels[other.code] * scale + offset - _center(other.label_bbox)) < .15 * size)

            if not aligned(detail):
                continue
            anchors = [box(*other.label_bbox).centroid for other in detail_routes if aligned(other)]
            if (len(anchors) >= 3 and MultiPoint(anchors).convex_hull.area > size ** 2
                    and _same_path(route, detail, scale, offset, .15 * size)):
                yield detail.code
                break


def _utility_reference(route, words, labels, details, texts, owners):
    if not labels and route.evidence.get("earth_symbol"):
        return dict(reason="grounded_switchgear", earth_seqnos=route.evidence["earth_symbol"])
    if not route.evidence.get("layers") or not route.label_bbox:
        return
    layers = route.evidence["layers"]
    if (all(layer and "消防" in layer for layer in layers) and any(t.startswith("图例") for t in texts)
            and any(w["text"] == "灭火器" and box(*route.bbox).intersects(box(*w["bbox_pt"])) for w in words)):
        return dict(reason="fire_equipment_legend")
    if (not labels and all(layer and "交流电缆" in layer for layer in layers)
            and "电缆路径平面布置图" in texts and any(
                re.search(r"并网柜" + re.escape(route.code) + r"(?![A-Z0-9])", text) for text in texts)):
        return dict(reason="ac_cabinet_cable")
    if all(layer and "桥架" in layer for layer in layers) and any("桥架平面布置图" in t for t in texts):
        return dict(reason="cable_tray_layer")
    if (not labels and route.code in owners and any("清洗系统平面布置图" in t for t in texts)
            and not any(layer and "组串" in layer for layer in layers)
            and any("水管" in w["text"] and box(*w["bbox_pt"]).intersects(box(*route.label_bbox))
                    for w in words)):
        return dict(reason="water_pipe_at_inverter")
    if not route.evidence["gray"] or not any("组串" in (layer or "") for layer in layers):
        return
    roofs = {text.removesuffix("桥架平面布置图") for text in texts if text.endswith("号楼桥架平面布置图")}
    matches = [(unit, other.code) for unit, (titles, rows) in details.items()
               if any(roof + "组串平面布置图" in titles for roof in roofs)
               for other in rows if len(other.panels) == len(route.panels)
               and _same_path(route, other, 1, 0, .1 * min(
                   other.panels[0][i+2] - other.panels[0][i] for i in (0, 1)), underlay=True)]
    if len(matches) == 1:
        unit, code = matches[0]
        return dict(reason="gray_underlay", primary=unit, code=code,
                    printed=[label.code for label in labels
                             if box(*label.bbox).intersects(box(*route.label_bbox))])


def identify_references(routes, words, resolved, owners):
    """Only original-page observations can identify a reference, never a submitted role."""
    titles = {unit: {w["text"] for w in page} for unit, page in words.items()}
    details = {unit: (titles[unit], rows) for unit, rows in resolved.items()}
    for unit, rows in routes.items():
        if not rows or unit not in words:
            continue
        texts = titles[unit]
        if unit not in resolved and any(re.search(r"组串(?:平面)?布置图", t) for t in texts):
            continue
        overview = any(re.search(r"(?:总平面|组件平面)布置图", t) for t in texts)
        labels = list(native_labels(words[unit]))
        counts = Counter(label.code for label in labels)
        unique = {label.code: _center(label.bbox) for label in labels if counts[label.code] == 1}
        for route in rows:
            if route.directed or not route.polyline or route.evidence.get("counted_array"):
                continue
            info = _utility_reference(route, words[unit], labels, details, texts, owners)
            if unit in resolved and (not info or info["reason"] != "fire_equipment_legend"):
                continue
            if overview:
                matches = [(u, code) for u, group in resolved.items()
                           for code in _overview_matches(route, unique, group)]
                if len(matches) == 1:
                    primary, code = matches[0]
                    info = dict(reason="aligned_overview", primary=primary, code=code)
            if info:
                yield unit, route, dict(info, unit_id=unit, bbox=route.bbox, seqnos=route.seqnos,
                                        detected=route.code)
