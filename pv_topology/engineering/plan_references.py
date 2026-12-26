"""Distinguish repeated plan geometry and utility callouts from additional strings."""
from collections import Counter
from math import sqrt
import re
from statistics import median

from shapely import LineString, MultiPoint, Point, box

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
    if not any(re.search(r"(桥架|清洗系统|电缆路径)平面布置图|直流电缆桥架路径|灭火器", w["text"]) for w in words):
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


def _same_caption(route, label):
    inverter, _, serial = label.code.partition("ZC")
    return (route.label_bbox and route.code in (label.code, inverter, "ZC" + serial)
            and box(*label.bbox).covers(box(*route.label_bbox)))


def _registered_copy(route, labels, details, *, overview):
    """Register auxiliary plans with split captions against a fully counted wiring sheet."""
    if not overview and not (route.evidence.get("gray")
                             and all("组串" in (layer or "") for layer in route.evidence["layers"])):
        return
    for unit, (_, rows) in details.items():
        if not all(row.code in labels for row in rows):
            continue
        for row in rows:
            label = labels[row.code]
            if (not _same_caption(route, label) or label.count not in (None, len(row.panels))
                    or len(row.polyline) != len(route.polyline) or not row.panels):
                continue
            extra = len(route.panels) - len(row.panels)
            if extra and (overview or extra != 1 or label.count is not None):
                continue
            # Some plans rescale or move a roof. A single scale and translation
            # must pair each cell to within half a pitch and preserve every bend.
            pairs = list(zip(route.panels, row.panels))
            scale = median(sqrt(box(*b).area / box(*a).area) for a, b in pairs)
            if overview and scale <= 1:
                continue
            offsets = [_center(b) - scale * _center(a) for a, b in pairs]
            offset = _center(MultiPoint([(z.real, z.imag) for z in offsets]).bounds)
            pitch = min(row.panels[0][k+2] - row.panels[0][k] for k in (0, 1))
            if (max(abs(z - offset) for z in offsets) >= .5 * pitch
                    or any(abs((a[k+2]-a[k])*scale - b[k+2]+b[k]) > .1 * pitch
                           for a, b in pairs for k in (0, 1))):
                continue
            bends = [abs(complex(*x)*scale + offset - complex(*y))
                     for x, y in zip(route.polyline, row.polyline)]
            if max(bends[:-1]) >= .5 * pitch or bends[-1] >= pitch:
                continue
            anchors = {r.code: box(*r.label_bbox).centroid for r in rows
                       if abs(scale * _center(labels[r.code].bbox) + offset - _center(r.label_bbox)) < .5 * pitch}
            if (anchors.pop(row.code, None) is None or len(anchors) < 3
                    or MultiPoint(list(anchors.values())).convex_hull.area <= pitch**2):
                continue
            result = dict(reason="registered_plan", primary=unit, code=row.code, anchors=len(anchors),
                          detail_members=len(row.panels), plan_crossings=len(route.panels))
            if extra:
                # A grey lead can continue into the first cell of the adjacent
                # string. Require that exact cell and the detail's lead endpoint.
                end = scale * _center(route.panels[-1]) + offset
                neighbors = [r.code for r in rows if r is not row for p in (r.panels[0], r.panels[-1])
                             if abs(_center(p) - end) < .15 * pitch and box(*p).contains(
                                 Point(row.polyline[-1]))]
                if len(neighbors) != 1:
                    continue
                result["shared_lead_with"] = neighbors[0]
            yield result


def _overview_matches(route, labels, detail_routes):
    # Fit a rotation and uniform scale from the wire ends. Verify every bend,
    # contour and label position, including non-collinear neighbouring strings.
    start, end = complex(*route.polyline[0]), complex(*route.polyline[-1])
    if start == end:
        return
    for detail in detail_routes:
        label = labels.get(detail.code)
        if (not label or len(detail.panels) != len(route.panels)
                or label.count not in (None, len(detail.panels)) or not _same_caption(route, label)):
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
                        abs(_center(labels[other.code].bbox) * scale + offset - _center(other.label_bbox)) < .15 * size)

            # Some captions move within a fold in the enlarged view. Require the
            # same complete caption over that wire and other independent anchors.
            if not aligned(detail):
                if label.count != len(detail.panels) or route.code != detail.code:
                    continue
                projected = MultiPoint([
                    (z.real, z.imag) for xy in box(*label.bbox).exterior.coords
                    for z in (scale * complex(*xy) + offset,)
                ]).convex_hull
                if not projected.intersects(box(*detail.label_bbox)):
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
    if (all(layer and "桥架" in layer for layer in layers) and len(route.polyline) == 3
            and any(re.search("直流电缆桥架路径|清洗系统平面布置图", t) for t in texts)):
        # A leader runs from the callout tip to the horizontal underline.
        _, (x, y), (u, v) = route.polyline
        for word in words:
            left, top, right, bottom = word["bbox_pt"]
            if (abs(y - v) < .01 and min(x, u) <= left < right <= max(x, u)
                    and abs(bottom - y) < bottom - top and re.search(r"桥架|水管", word["text"])):
                return dict(reason="utility_leader", caption=word["text"], location=word["bbox_pt"])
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
        unique = {label.code: label for label in labels if counts[label.code] == 1}
        for route in rows:
            if route.directed or not route.polyline:
                continue
            counted = route.evidence.get("counted_array")
            if counted and (not overview or unit in resolved):
                continue
            info = None if counted else _utility_reference(route, words[unit], labels, details, texts, owners)
            if unit in resolved and (not info or info["reason"] != "fire_equipment_legend"):
                continue
            if overview:
                matches = [(u, code) for u, group in resolved.items()
                           for code in _overview_matches(route, unique, group)]
                if len(matches) == 1:
                    primary, code = matches[0]
                    info = dict(reason="aligned_overview", primary=primary, code=code)
            if not info and unit not in resolved and (overview or route.evidence.get("gray")):
                repeated = list(_registered_copy(route, unique, details, overview=overview))
                if len(repeated) == 1:
                    info, = repeated
            if info:
                yield unit, route, dict(info, unit_id=unit, bbox=route.bbox, seqnos=route.seqnos,
                                        detected=route.code)
