"""Derive region extraction parameters from measured primitives and rank manifests."""
from typing import Any

from collections import Counter
from itertools import pairwise
import math
from pathlib import Path
import re
from statistics import median
from unicodedata import normalize

from shapely import LineString, Point, Polygon, STRtree, box

from pv_topology.extract.pdf.linework import cable_widths, ribbon_axes, triangle_strips
from pv_topology.extract.pdf.strings import module_outlines, native_labels
from pv_topology.extract.pdf.string_legend import string_legend
from pv_topology.extract.glyph.recognition import COUNTED_LABEL, counted_labels
from pv_topology.extract.glyph.runs import fragmented_dash_candidates, fragmented_runs
from pv_topology.extract.pdf.split_shapes import rectangle_outlines

MODULE_MIN_SIDE_PT = 3.0
MODULE_MAX_RATIO = 6.0
NATIVE_LABEL_PATTERN = r"([A-Za-z0-9][A-Za-z0-9#_]*-\d+|(?=[A-Za-z0-9#_]*[A-Za-z])[A-Za-z0-9][A-Za-z0-9#_]*\d(?=\())(?:\((\d+)\))?"
CAD_LABEL_PATTERN = r"(?P<group>[A-Za-z0-9]+)(?:-[0-9]+(?:\([0-9]+\))?|(?i:PV)[0-9]+)"
CAD_LABEL_TEXT = re.compile(r"(?:[A-Za-z0-9]+-[0-9]+(?:\([0-9]+\))?|[Ss]\d+\(\d+\)|\d{2}(?i:PV)\d+)")
CAD_LABEL_COUNT = re.compile(r"\(\d+\)$")
PDF_MODES = ("pdf", "manual_pdf")
CAD_MODES = ("cad_polyline", "cad_segmented")
BROKEN_STATUS = ("partial", "untraced", "failed")


def candidates(drawing, region):
    drawing = Path(drawing)
    mode = _mode(region)
    if mode == "pdf":
        return _pdf_candidates(drawing, region)
    return _cad_candidates(drawing, region, mode)


def score(manifest, outline_count=None):
    modules = (manifest.get("inventory") or {}).get("modules") or []
    module_ids = {module.get("module_id") for module in modules}
    routes = manifest.get("routes") or []
    claimed: Counter[Any] = Counter()
    invalid = broken = 0
    for route in routes:
        members = route.get("ordered_module_ids") or route.get("member_ids") or []
        if not members:
            invalid += 1
        if route.get("status") in BROKEN_STATUS or route.get("gaps"):
            broken += 1
        for member in members:
            claimed[member] += 1
    unassigned = sum(1 for module_id in module_ids if module_id not in claimed)
    conflicts = sum(1 for count in claimed.values() if count > 1)
    routes_by_id: dict[Any, Any] = {}
    for route in routes:
        routes_by_id.setdefault(route.get("string_id"), route)
    mismatched = 0
    for label in manifest.get("labels") or []:
        expected = label.get("expected_count")
        if expected is None:
            claims = label.get("count_claims") or []
            expected = claims[0].get("count") if claims else None
        route = routes_by_id.get(label.get("string_id"))
        if route is None:
            mismatched += 1
            continue
        if expected is None:
            continue
        traced = len(route.get("ordered_module_ids") or route.get("member_ids") or [])
        if traced != expected:
            mismatched += 1
    unresolved = len(manifest.get("unresolved") or [])
    penalties = (invalid, broken, conflicts, unassigned, mismatched, unresolved)
    if outline_count is None:
        return penalties
    unique = sum(claimed[module_id] == 1 for module_id in module_ids)
    return (max(0, outline_count - unique), abs(outline_count - len(module_ids)), *penalties)


def _mode(region):
    mode = region.get("mode")
    if mode in PDF_MODES:
        return "pdf"
    if mode in CAD_MODES:
        return mode
    if region.get("page") is not None:
        return "pdf"
    if region.get("layout") is not None:
        return "cad_segmented"
    return "pdf"


def _covers(bounds, bbox):
    x0, y0, x1, y1 = bounds
    a, b, c, d = bbox
    return x0 <= a and c <= x1 and y0 <= b and d <= y1


def _overlaps(bounds, bbox):
    x0, y0, x1, y1 = bounds
    a, b, c, d = bbox
    return not (c <= x0 or a >= x1 or d <= y0 or b >= y1)


def _module_like(short, long):
    return short >= MODULE_MIN_SIDE_PT and long >= MODULE_MIN_SIDE_PT and long / short <= MODULE_MAX_RATIO


def _fragmented_label_config(anchors):
    bars = anchors[0]
    pitch = bars["pitch_pt"]
    low, high = bars["dash_width_pt"]
    return {"style": "fragmented_three_dashes", "pitch_pt": pitch, "fills": [list(bars["fill"])],
            "dash_width_pt": [low - .001, high + .001], "dash_max_height_pt": bars["dash_max_height_pt"] + .001,
            "glyph_height_pt": pitch * 1.6, "dash_baseline_tolerance_pt": pitch * .15,
            "match_margin_pt": pitch * .5}


def _rectangle_sides(corners):
    return sorted(math.dist(a, b) for a, b in pairwise([*corners, corners[0]]))


def pdf_overlap_review(drawing, pages):
    from pv_topology.extract.sources import _load_pdf_page_readonly

    counts, label_counts = {}, {}
    for unit_id, number in pages.items():
        page = _load_pdf_page_readonly(drawing, number, detailed=True)
        modules = _pdf_modules(page["paths"], page["display_bbox_pt"])
        if not modules:
            return None
        counts[unit_id] = modules[0]["count"]
        anchors = fragmented_dash_candidates(page["paths"], page["display_bbox_pt"], number)
        if anchors:
            config = _fragmented_label_config(anchors)
            fills = {tuple(anchors[0]["fill"])}
            label_counts[unit_id] = sum(
                1 for bins, _ in fragmented_runs(page["paths"], config, page["display_bbox_pt"], fills)
                if all(bins))
    largest = max(counts, key=lambda key: counts[key])
    if counts[largest] * 2 == sum(counts.values()):
        review = {"overview": largest, "outline_counts": counts}
        if label_counts:
            review["label_counts"] = label_counts
            review["overview_label_count_at_least_details"] = (
                len(label_counts) == len(counts) and label_counts[largest] * 2 >= sum(label_counts.values())
            )
        return review
    return None


def _pdf_candidates(drawing, region):
    from pv_topology.extract.sources import _load_pdf_page_readonly

    if region.get("raster_candidate"):
        return [region["raster_candidate"]]
    number = region.get("page") or 1
    page = _load_pdf_page_readonly(drawing, number, detailed=True)
    bounds = [float(value) for value in
              (region.get("bounds_pt") or region.get("bounds") or page["display_bbox_pt"])]
    from pv_topology.extract.pdf.rotated_stroked_labels import oblique_array
    tilted = oblique_array(page["paths"])
    modules = _pdf_modules(page["paths"], bounds, tilted=tilted)
    if not modules:
        if page["image_resource_count"] and bounds != page["display_bbox_pt"]:
            import pymupdf
            from pv_topology.extract.access.pdf_tables import raster_region_fraction
            from pv_topology.extract.pdf.raster_calibration import measure_raster_wiring

            with pymupdf.open(drawing) as document:
                original = document[number - 1]
                if raster_region_fraction(original, bounds) >= .9:
                    if candidate := measure_raster_wiring(original, bounds):
                        return [candidate]
        return []
    outlines = module_outlines(page["paths"], _module_config(modules[0]), bounds)
    index = STRtree([Polygon(corners) for corners, _, _ in outlines])
    if len(outlines) > 1 and len(modules) > 1 and modules[1]["count"] == 1:
        secondary = module_outlines(page["paths"], _module_config(modules[1]), bounds)
        if any(len(index.query(Polygon(corners), predicate="covers")) == len(outlines)
               for corners, _, _ in secondary):
            modules = modules[:1]
    paths = page["paths"]
    if "size_bands_pt" in modules[0]:
        edges = {seq for _, seqs, _ in outlines for seq in seqs}
        paths = [path for path in paths if path["seqno"] not in edges]
    legend = string_legend(page["words"])
    native = native_labels(page["words"], {"id_pattern": legend["id_pattern"] if legend else NATIVE_LABEL_PATTERN,
                                         "max_words_per_label": 3 if legend else 2},
                           None, box(*bounds), {})
    anchors = [] if native else fragmented_dash_candidates(page["paths"], bounds, number)
    counted = not native and not anchors and any(
        _covers(bounds, label["bbox"]) for label in counted_labels(page["paths"]))
    tilted = tilted and not native and not counted and not anchors and not legend
    cables = _pdf_cables(paths, bounds, modules[0]["short"], index, tilted=tilted)
    if native and cables and cables[0]["encoding"] == "filled-stroked-ribbons":
        cables.insert(1, {**cables[0], "ribbon_join_tolerance": cables[0]["join_tolerance"]})
    return [{"module": _module_config(module), "cable": cable,
             "label": _pdf_label(module["short"], not native and cable["encoding"] == "filled-stroked-ribbons",
                                 anchors, counted, legend, cable),
             "outline_count": modules[0]["count"]}
            for module in modules[:2] for cable in cables[:2]]


def exclude_hatched_openings(drawing, region, candidate, manifest):
    """Offer a new measurement only when original counts independently explain every remaining module."""
    marked = manifest["source"].get("candidates", {}).get("crosshatched_component_candidates")
    if not marked or region.get("labels") or candidate["module"].get("exclude_outlines"):
        return
    excluded = {m["module_id"] for m in marked}
    printed = {label["string_id"]: label["count_claims"][0]["count"] for label in manifest["labels"]
               if len(label.get("count_claims", [])) == 1}
    claimed: Counter[Any] = Counter()
    for route in manifest["routes"]:
        members = [mid for mid in route.get("ordered_module_ids", []) if mid not in excluded]
        if not members or printed.get(route["string_id"]) != len(members):
            return
        claimed.update(members)
    remaining = {m["module_id"] for m in manifest["inventory"]["modules"]} - excluded
    if not remaining or claimed != Counter(remaining):
        return

    import pymupdf
    from pv_topology.extract.pdf.hatched import hatched_symbols

    with pymupdf.open(drawing) as document:
        page = document[region["page"] - 1]
        symbols = {tuple(s["frame_seqnos"]): s for s in hatched_symbols(page.get_drawings(), page.rotation_matrix)}
    exclusions = []
    for mark in marked:
        ref = mark["source_ref"]
        symbol = symbols.get(tuple(ref["seqnos"]))
        if not symbol:
            return
        exclusions.append({"seqnos": ref["seqnos"], "source_ref": {**ref, "seqnos": symbol["seqnos"]},
                           "reason": "Nested crosshatched opening. All remaining members match printed string counts."})
    return {**candidate, "module": {**candidate["module"], "exclude_outlines": exclusions},
            "outline_count": len(remaining)}


def _pdf_modules(paths, bounds, *, tilted=False):
    sizes: Counter[Any] = Counter()
    opposite_sides: dict[Any, Any] = {}
    for path in paths:
        if path["type"] != "s" or len(path["items"]) != 1 or path["stroke"] is None:
            continue
        item = path["items"][0]
        if item[0] == "qu":
            corners = [list(point) for point in item[1:]]
        elif item[0] == "re":
            x0, y0, x1, y1 = item[1]
            corners = [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
        else:
            continue
        if len(corners) != 4 or not _covers(bounds, path["bbox_pt"]):
            continue
        edges = _rectangle_sides(corners)
        short, long = edges[0], edges[2]
        if not _module_like(short, long):
            continue
        key = tuple(path["stroke"]), round(short, 3), round(long, 3)
        sizes[key] += 1
        # PDF quantization can move one end of a rotated side by a drawing unit.
        other = opposite_sides.setdefault(key, [short, long])
        if edges[1] - short <= .1 and edges[3] - long <= .1:
            other[0], other[1] = max(other[0], edges[1]), max(other[1], edges[3])
    clusters: list[Any] = []
    # A projected roof can have different scales on either side. Bound both
    # dimensions against one observed size, avoiding transitive size drift.
    tolerance = .10 if tilted else .004
    for (color, short, long), count in sizes.most_common():
        match = next((entry for entry in clusters if entry["color"] == color
                      and math.isclose(short, entry["short"], rel_tol=tolerance, abs_tol=.1)
                      and math.isclose(long, entry["long"], rel_tol=tolerance, abs_tol=.1)), None)
        if match is None:
            match = {"color": color, "short": short, "long": long, "count": 0, "spread": 0}
            clusters.append(match)
        match["count"] += count
        a, b = opposite_sides[color, short, long]
        match["spread"] = max(match["spread"], abs(short - match["short"]), abs(long - match["long"]),
                              abs(a - match["short"]), abs(b - match["long"]))
    clusters.sort(key=lambda entry: -entry["count"])
    rectangles: Counter[Any] = Counter()
    for (left, top, right, bottom), _ in rectangle_outlines(paths, bounds):
        short, long = sorted((right - left, bottom - top))
        if _module_like(short, long):
            rectangles[round(short, 3), round(long, 3)] += 1
    if rectangles:
        (short, long), _ = rectangles.most_common(1)[0]
        similar = [size for size in rectangles if math.isclose(size[0], short, rel_tol=.04)
                   and math.isclose(size[1], long, rel_tol=.04)]
        count = sum(rectangles[size] for size in similar)
        if count > (clusters[0]["count"] if clusters else 0):
            bands = [[min(values) - .001, max(values) + .001] for values in zip(*similar)]
            clusters.insert(0, {"short": short, "count": count, "size_bands_pt": bands})
    return clusters


def _module_config(entry):
    if "size_bands_pt" in entry:
        return {"style": "segmented_rectangles", "size_bands_pt": entry["size_bands_pt"]}
    tolerance = round(max(0.05, entry["short"] * 0.002, entry["spread"] + .001), 3)
    return {"stroke": list(entry["color"]), "size_pt": [entry["short"], entry["long"]],
            "size_tolerance_pt": tolerance}


def _pdf_cables(paths, bounds, module_span, index, *, tilted=False):
    crossings = []
    stroked: dict[Any, Any] = {}
    filled: dict[Any, Any] = {}
    for path in paths:
        if not _overlaps(bounds, path["bbox_pt"]):
            continue
        items = path["items"]
        a, b, c, d = path["bbox_pt"]
        span = max(c - a, d - b)
        rectangle = len(items) == 1 and items[0][0] in ("qu", "re")
        if path["stroke"] is not None and path["width_pt"] and not rectangle and any(item[0] == "l" for item in items):
            key = (tuple(round(channel, 4) for channel in path["stroke"]), round(path["width_pt"], 3))
            if (tilted and span >= module_span * 1.5 and all(q[0] == "l" for q in items)
                    and all(len(index.query(Point(end), predicate="intersects")) == 1
                            for end in (items[0][1], items[-1][2]))
                    and len(index.query(LineString([items[0][1], *(q[2] for q in items)]),
                                        predicate="intersects")) >= 2):
                crossings.append((key, span, path["seqno"]))
            entry = stroked.setdefault(key, {"color": list(path["stroke"]), "width": path["width_pt"],
                                             "count": 0, "min_span": span})
            entry["count"] += 1
            entry["min_span"] = min(entry["min_span"], span)
            continue
        if path["fill"] is None:
            continue
        if path["type"] == "f" and len(items) == 3:
            encoding = "filled-triangles"
        elif path["type"] == "fs" and path["width_pt"] == 0 and len(items) >= 6 and len(items) % 6 == 0:
            encoding = "filled-stroked-ribbons"
        else:
            continue
        axes = ribbon_axes(items) if encoding == "filled-stroked-ribbons" else []
        widths = cable_widths(path) if encoding == "filled-triangles" else [width for _, width in axes]
        if not widths:
            continue
        filled_key = encoding, tuple(path["fill"])
        entry = filled.setdefault(filled_key, {"encoding": encoding, "fill": list(path["fill"]),
                                         "min_width": min(widths), "max_width": max(widths),
                                         "min_span": span, "count": 0, "ribbon_widths": [], "straight_widths": []})
        if axes and span >= module_span and any(
                len(index.query(LineString(ends), predicate="intersects")) > 1 for ends, _ in axes):
            entry["ribbon_widths" if len(axes) > 1 else "straight_widths"].extend(widths)
        entry["count"] += 1
        entry["min_width"] = min(entry["min_width"], *widths)
        entry["max_width"] = max(entry["max_width"], *widths)
        entry["min_span"] = min(entry["min_span"], span)
    configs = []
    if crossings:
        for color in dict.fromkeys(key[0] for key, _, _ in crossings):
            runs = [(key[1], span, seq) for key, span, seq in crossings if key[0] == color]
            widths, spans, seqnos = zip(*runs)
            configs.append({"encoding": "stroked-polylines", "stroke": [list(color)],
                            "width_range": [round(min(widths)*.95, 3), round(max(widths)*1.05, 3)],
                            "min_span": max(module_span, round(min(spans)*.8, 3)),
                            "join_tolerance": max(.05, max(widths)), "eligible_seqnos": sorted(seqnos)})
    for entry in sorted(stroked.values(), key=lambda item: -item["count"]):
        width = entry["width"]
        delta = max(0.02, width * 0.05)
        configs.append({"encoding": "stroked-polylines", "stroke": [entry["color"]],
                        "width_range": [max(0.0, round(width - delta, 3)), round(width + delta, 3)],
                        "min_span": max(1.0, round(entry["min_span"] * 0.25, 3)),
                        "join_tolerance": max(0.05, round(width, 3))})
    ribbons = [entry for entry in filled.values() if entry["ribbon_widths"]]
    if ribbons:
        dominant = max(ribbons, key=lambda entry: len(entry["ribbon_widths"]))
        width = median(dominant["ribbon_widths"])
        ribbons = [entry for entry in ribbons if math.isclose(median(entry["ribbon_widths"]), width, rel_tol=.2)]
        widths = [value for entry in ribbons for value in entry["ribbon_widths"]]
        widths.extend(value for entry in ribbons for value in entry["straight_widths"]
                      if math.isclose(value, width, rel_tol=.3))
        configs.insert(0, {"encoding": "filled-stroked-ribbons", "fill": [entry["fill"] for entry in ribbons],
                           "width_range": [min(widths) * .95, max(widths) * 1.05],
                           "min_span": module_span, "join_tolerance": max(widths) * .5})
    for entry in sorted(filled.values(), key=lambda item: -item["count"]):
        if entry in ribbons:
            continue
        configs.append({"encoding": entry["encoding"], "fill": [entry["fill"]],
                        "width_range": [entry["min_width"] * .95, entry["max_width"] * 1.05],
                        "min_span": max(1.0, round(entry["min_span"] * 0.25, 3)),
                        "join_tolerance": max(0.05, round(entry["max_width"] * 0.5, 3))})
    if filled and stroked and not ribbons:
        configs.insert(1, configs.pop(len(stroked)))
    if not ribbons and any(entry["encoding"] == "filled-triangles" for entry in filled.values()):
        widths = Counter()
        for _, fill, ends, width, _ in triangle_strips(paths):
            if math.dist(*ends) >= module_span and len(index.query(LineString(ends), predicate="intersects")) > 1:
                widths[tuple(fill), round(width, 2)] += 1
        if widths:
            (fill, width), _ = widths.most_common(1)[0]
            configs.insert(0, {"encoding": "filled-triangles", "fill": [list(fill)],
                               "width_range": [width * .8, width * 1.2], "min_span": module_span * .4,
                               "join_tolerance": width * .5})
    return configs


def _pdf_label(scale, outlined, anchors, counted, legend=None, cable=None):
    reach = max(12.0, round(scale, 3))
    if cable and cable.get("eligible_seqnos"):
        return {"style": "rotated_stroked_labels", "stroke": cable["stroke"][0],
                "width_range": cable["width_range"], "eligible_seqnos": cable["eligible_seqnos"],
                "glyph_max_span_pt": round(scale * 1.5, 3),
                "match_distance_pt": reach, "match_margin_pt": max(2.0, round(scale * .2, 3))}
    if anchors:
        return {**_fragmented_label_config(anchors), "match_distance_pt": reach}
    if outlined and not counted:
        return {"style": "dash", "dash_width_pt": [scale * .1, scale * .4], "dash_max_height_pt": scale * .08,
                "glyph_height_pt": [scale * .2, scale * .45], "baseline_tolerance_pt": scale * .23,
                "reach_pt": scale * 1.5, "match_distance_pt": reach, "match_margin_pt": reach * .2}
    if legend:
        return {"style": "native_text", "id_pattern": legend["id_pattern"], "max_words_per_label": 3,
                "match_distance_pt": reach, "match_margin_pt": max(2.0, round(scale * .2, 3))}
    return {"style": "counted_outlines" if counted else "native_text",
            "id_pattern": COUNTED_LABEL.pattern if counted else NATIVE_LABEL_PATTERN,
            "match_distance_pt": reach, "match_margin_pt": max(2.0, round(scale * 0.2, 3))}


def _cad_candidates(drawing, region, mode):
    from pv_topology.extract.sources import load_dxf_document

    layout_name = region.get("layout") or "Model"
    document, _ = load_dxf_document(drawing)
    layout = document.layout(layout_name)
    bounds = [float(value) for value in (region.get("bounds") or _cad_extents(layout))]
    from pv_topology.extract.cad import inline
    if region.get("mode") != "cad_segmented" and (sheet := inline.frame(layout, bounds)):
        layer = next(iter(sheet.labels.values()))["layer"]
        return [dict(mode="cad_polyline", layout=layout_name, module_layer=sheet.modules[0]["layer"],
                     wire_layer=layer, label_layer=[layer])]
    modules, blocks, wires, labels, counted_labels = _cad_scan(layout, bounds)
    module_layer, module_size, module_block = _pick_modules(modules, blocks, document)
    module_shapes = _module_shapes(modules, blocks, module_layer, module_block)
    wire_layer, wire_color = _pick_wire(wires, module_layer, set(labels), module_shapes)
    if module_layer is None or wire_layer is None:
        return []
    ranked_labels = counted_labels or labels
    label_layers = [layer for layer, _ in sorted(ranked_labels.items(), key=lambda item: -item[1])][:2]
    polyline = {"mode": "cad_polyline", "layout": layout_name, "module_layer": module_layer,
                "wire_layer": wire_layer, "label_layer": label_layers}
    if module_block is not None:
        polyline["module_block"] = module_block
    if mode == "cad_polyline" or module_size is None:
        return [polyline]
    short, long = module_size
    segmented = {"mode": "cad_segmented", "layout": layout_name, "module_layer": module_layer,
                       "module_size": [round(short, 3), round(long, 3)],
                       "size_tolerance": max(0.01, round(short * 0.01, 4)),
                       "wire_layer": wire_layer, "wire_color": wire_color,
                       "label_layer": label_layers, "label_pattern": CAD_LABEL_PATTERN,
                       "join_tolerance": max(0.05, round(short * 0.02, 4)),
                       "min_intersection": max(0.05, round(short * 0.18, 4)),
                       "max_center_offset": round(long * 0.6, 4),
                       "match_distance": round(max(short * 2, 1.0), 4),
                       "match_margin": round(max(short * 0.5, 0.5), 4),
                       "min_members": 1}
    if module_block is not None:
        segmented["module_block"] = module_block
    if module_layer == wire_layer and not counted_labels:
        # Native inverter tags and construction instructions can share the cable label layer.
        notes = [normalize("NFKC", e.plain_text()).strip() for e in layout.query("TEXT MTEXT")
                 if e.dxf.layer in label_layers and _covers(bounds, [e.dxf.insert.x, e.dxf.insert.y] * 2)]
        if notes and all(CAD_LABEL_TEXT.fullmatch(t) or re.fullmatch(r"N\d+|[\u4e00-\u9fff。]+", t) for t in notes):
            segmented["label_unmatched"] = "ignore"
        return [segmented]
    return [segmented] if region.get("mode") == "cad_segmented" else [polyline, segmented]


def _cad_extents(layout):
    xs, ys = [], []
    for entity in layout:
        kind = entity.dxftype()
        if kind == "LINE":
            xs.extend([entity.dxf.start.x, entity.dxf.end.x])
            ys.extend([entity.dxf.start.y, entity.dxf.end.y])
        elif kind == "LWPOLYLINE":
            for point in entity.vertices_in_wcs():
                xs.append(point[0])
                ys.append(point[1])
        elif kind in ("TEXT", "MTEXT"):
            insert = entity.dxf.insert
            xs.append(insert.x)
            ys.append(insert.y)
    if not xs:
        return [0.0, 0.0, 1.0, 1.0]
    pad = max(max(xs) - min(xs), max(ys) - min(ys)) * 0.02 or 1.0
    return [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]


def _cad_scan(layout, bounds):
    modules: dict[Any, Any] = {}
    blocks: dict[Any, Any] = {}
    wires: dict[Any, Any] = {}
    labels: dict[Any, Any] = {}
    counted_labels: dict[Any, Any] = {}
    for entity in layout:
        kind = entity.dxftype()
        layer = entity.dxf.layer
        if kind in ("TEXT", "MTEXT", "INSERT"):
            anchor = entity.dxf.insert
            if not _covers(bounds, [anchor.x, anchor.y, anchor.x, anchor.y]):
                continue
        if kind == "LWPOLYLINE":
            points = [tuple(point)[:2] for point in entity.vertices_in_wcs()]
            corners = _rectangle_corners(entity)
            if corners is not None:
                bbox = _box(points)
                if _covers(bounds, bbox):
                    edges = _rectangle_sides(corners)
                    entry = modules.setdefault(layer, {"count": 0, "short": edges[0], "long": edges[2]})
                    entry["count"] += 1
                    polygon = Polygon(corners)
                    if polygon.is_valid and polygon.area > 0:
                        entry.setdefault("shapes", []).append(polygon)
                    continue
            if len(points) >= 2 and _overlaps(bounds, _box(points)):
                _add_wire(wires, layer, entity.dxf.color, _span(points), LineString(points))
        elif kind == "LINE":
            start, end = entity.dxf.start, entity.dxf.end
            bbox = [min(start.x, end.x), min(start.y, end.y), max(start.x, end.x), max(start.y, end.y)]
            if _overlaps(bounds, bbox):
                line = LineString([(start.x, start.y), (end.x, end.y)])
                _add_wire(wires, layer, entity.dxf.color, max(abs(start.x - end.x), abs(start.y - end.y)), line)
        elif kind == "INSERT":
            entry = blocks.setdefault((layer, entity.dxf.name), {"count": 0, "inserts": []})
            entry["count"] += 1
            entry["inserts"].append(entity)
        elif kind in ("TEXT", "MTEXT"):
            text = normalize("NFKC", entity.plain_text()).strip()
            if CAD_LABEL_TEXT.fullmatch(text):
                labels[layer] = labels.get(layer, 0) + 1
                if CAD_LABEL_COUNT.search(text):
                    counted_labels[layer] = counted_labels.get(layer, 0) + 1
    return modules, blocks, wires, labels, counted_labels


def _closed(points):
    return len(points) > 2 and math.dist(points[0], points[-1]) <= 1e-7


def _rectangle_corners(entity):
    if entity.dxftype() != "LWPOLYLINE":
        return None
    points = [tuple(point)[:2] for point in entity.vertices_in_wcs()]
    if entity.closed or _closed(points):
        corners = points[:-1] if _closed(points) else points
        if len(corners) == 4:
            edges = _rectangle_sides(corners)
            if _module_like(edges[0], edges[2]):
                return corners
    return None


def _box(points):
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    return [min(xs), min(ys), max(xs), max(ys)]


def _span(points):
    x0, y0, x1, y1 = _box(points)
    return max(x1 - x0, y1 - y0)


def _add_wire(wires, layer, color, span, line):
    entry = wires.setdefault(layer, {"count": 0, "colors": Counter(), "min_span": span, "lines": []})
    entry["count"] += 1
    entry["colors"][color] += 1
    entry["min_span"] = min(entry["min_span"], span)
    entry["lines"].append(line)


def _pick_modules(modules, blocks, document):
    if modules:
        layer = max(modules, key=lambda name: modules[name]["count"])
        entry = modules[layer]
        return layer, (entry["short"], entry["long"]), None
    if blocks:
        (layer, name), _ = max(blocks.items(), key=lambda item: item[1]["count"])
        return layer, _block_size(document, name), name
    return None, None, None


def _block_size(document, name):
    if name not in document.blocks:
        return None
    for entity in document.blocks[name]:
        corners = _rectangle_corners(entity)
        if corners is not None:
            edges = _rectangle_sides(corners)
            return edges[0], edges[2]
    return None


def _module_shapes(modules, blocks, module_layer, module_block):
    if module_block is None:
        return (modules.get(module_layer) or {}).get("shapes") or []
    shapes = []
    for insert in (blocks.get((module_layer, module_block)) or {}).get("inserts", []):
        for entity in insert.virtual_entities():
            corners = _rectangle_corners(entity)
            if corners is None:
                continue
            polygon = Polygon(corners)
            if polygon.is_valid and polygon.area > 0:
                shapes.append(polygon)
            break
    return shapes


def _pick_wire(wires, module_layer, label_layers, module_shapes):
    candidates = list(wires.items())
    if not candidates:
        return None, None
    shapes = module_shapes or []
    index = STRtree(shapes) if shapes else None

    def crossing_evidence(entry):
        if index is None:
            return 0, 0
        crossed, members = 0, set()
        for line in entry["lines"]:
            hit = False
            for position in index.query(line, predicate="intersects"):
                left, bottom, right, top = shapes[position].bounds
                tolerance = max(1e-6, min(right - left, top - bottom) * 0.01)
                if line.intersection(shapes[position]).length > tolerance:
                    members.add(position)
                    hit = True
            crossed += hit
        return len(members), crossed

    evidence = {layer: crossing_evidence(entry) for layer, entry in candidates}
    proven = [item for item in candidates
              if item[0] not in label_layers or evidence[item[0]][0]]
    if proven:
        candidates = proven
    layer, entry = max(candidates, key=lambda item: (*evidence[item[0]], item[0] != module_layer, item[1]["count"]))
    color = entry["colors"].most_common(1)[0][0]
    return layer, color
