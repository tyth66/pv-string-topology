"""Check drawing paths independently of the forward region plan and calibration."""
from typing import Any

from collections import Counter, defaultdict
from functools import cache as memoize
from pathlib import Path

from shapely import STRtree, linestrings, points as point_array, polygonize
from shapely.geometry import LineString, Point, Polygon, box

from pv_topology.contracts.drawing import module_polygon
from pv_topology.engineering.geometry import match_route_outlines
from pv_topology.extract.linework_chains import endpoint_chains
from pv_topology.extract.pdf.hatched import hatched_symbols
from pv_topology.extract.pdf.inverter_symbols import inverter_symbols
from pv_topology.extract.pdf.linework import filled_chains, join_strips, ribbon_axes, triangle_strips
from pv_topology.extract.discovery import cad_rectangles, module_size_like
from pv_topology.extract.glyph.recognition import COUNTED_LABEL, original_labels
from pv_topology.extract.semantics import resolve_profile
from pv_topology.extract.sources import load_dxf_document, pdf_page, source_info

from .auxiliary_paths import auxiliary_locations, mark_auxiliary
from .cad_access import observe_grids, verified_grids
from .cad_binding import check_missing_label
from .cad_details import detail_marks
from .cad_devices import cad_inverters, observe_devices
from .cad_paths import cad_auxiliary_locations, mark_cad_paths
from .cross_page import check_cross_page, printed_rows
from .line_outlines import annotation_leader, outlined_bands, structural_lines
from .system_links import legend_devices, note_devices, pdf_devices, symbol_devices
from .partitions import separate_partitions
from .path_geometry import adjacent_labels, label_binding, local_sequences, repeated_caption
from .original_text import cad_text, check_access, check_label, pdf_text
from .reference_views import registered_captions, repeated_wiring


def _chains(groups, *, joints=None, blocked=()):
    for segments in groups.values():
        ends = [(path[0], path[-1]) for path, _ in segments]

        for points, indices in endpoint_chains(ends, 0, blocked=blocked):
            widths = [segments[i][1] for i in indices]
            if points and joints is not None:
                points = (join_strips([segments[i][0] for i in indices], 0)
                          if all(p in joints for p in points[1:-1]) else None)
                if points and not LineString(points).is_simple:
                    points = None
            if points and max(widths) <= 1.3 * min(widths):
                yield LineString(points)
            else:
                for i in indices:
                    yield LineString(segments[i][0])


def _polyline_joints(turns, excluded, rectangles, *, restrict=None):
    """Require one shared terminal cell with no third stroke at the junction."""
    opposite = defaultdict(list)
    for group in turns.values():
        for path, _ in group:
            opposite[path[0]].append(path[-1])
            opposite[path[-1]].append(path[0])
    shared = {pt for pt, ends in opposite.items() if len(ends) == 2}
    if restrict is not None:
        shared.intersection_update(restrict)
    shared.difference_update(excluded)
    if not shared or not rectangles:
        return set()
    cells = STRtree([box(*rect) for rect in set(rectangles)])
    locations = list(shared)
    hits: Counter[Any] = Counter()
    # Only construct the two neighbouring endpoints for actual cell hits.
    # A sheet border may enclose both arms, so it cannot prove a splice.
    for start in range(0, len(locations), 4096):
        subset = locations[start:start+4096]
        rows, indices = cells.query(point_array(subset), predicate="within")
        for i, j in zip(rows.tolist(), indices.tolist()):
            vertex = subset[i]
            if all(not cells.geometries[j].covers(Point(pt)) for pt in opposite[vertex]):
                hits[vertex] += 1
    return {pt for pt, n in hits.items() if n == 1}


def _ribbon_lines(paths, matrix):
    import pymupdf

    by_fill: Any = defaultdict(dict)
    for path in paths:
        if path["type"] != "fs" or path["width"] != 0 or max(path["rect"].width, path["rect"].height) < 3:
            continue
        axes = ribbon_axes(path["items"])
        if not axes:
            continue
        widths = [width for _, width in axes]
        width = max(widths)
        if width > 1.3 * min(widths):
            continue
        points = join_strips([ends for ends, _ in axes], width / 2)
        if not points:
            continue
        line = LineString(points)
        if line.length <= 3 * width or not line.is_simple or line.is_closed:
            continue
        key = tuple((round(x, 3), round(y, 3)) for x, y in points)
        by_fill[path["fill"]][min(key, key[::-1])] = (width, points)

    for unique in by_fill.values():
        bands: list[Any] = []
        for width, points in sorted(unique.values()):
            if not bands or width > 1.3 * bands[-1][0]:
                bands.append((width, []))
            bands[-1][1].append(points)
        for width, runs in bands:
            ends = [(run[0], run[-1]) for run in runs]
            for chain, indices in endpoint_chains(ends, width / 2):
                parts = [runs[i] for i in indices]
                joined = join_strips(parts, width / 2) if chain else None
                if joined and LineString(joined).is_simple:
                    parts = [joined]
                for part in parts:
                    yield LineString([tuple(pymupdf.Point(*point) * matrix) for point in part])


def _pdf_shapes(page, paths, *, bands=None, symbol_ink=(), display_paths=None):
    rectangles, lines = [], []
    import pymupdf

    matrix = page.rotation_matrix
    identity = matrix == pymupdf.Identity
    borders: Any = defaultdict(set)
    axes, turns = defaultdict(list), defaultdict(list)
    packed_ends: set[Any] = set()
    stroke_layers: dict[Any, Any] = {}
    footprints: dict[Any, Any] = {}
    fills: Any = defaultdict(list)
    strips = list(triangle_strips(paths, footprints=footprints))
    layers = {mark["seqno"]: mark["layer"] for mark in paths if mark["type"] == "f"}
    outlines = list(outlined_bands(paths, matrix, strips))
    if bands is not None:
        bands.extend(outlines)
    used = {seq for outline in outlines for seq in outline["seqnos"]}
    for seq, fill, ends, width, area in strips:
        if seq in used or seq + 1 in used:
            continue
        axis = LineString([tuple(pymupdf.Point(*point) * matrix) for point in ends])
        if axis.length > width * 3 and width * axis.length <= 1.55 * area:
            used.add(seq + 1)
            fills[fill, layers[seq]].append((list(axis.coords), width, footprints[seq]))
    symbols = list(hatched_symbols(paths, matrix))
    excluded = {tuple(round(x, 2) for x in symbol[k]) for symbol in symbols for k in ("bbox", "inset")}
    if bands is not None:
        bands.extend(dict(symbol, kind="hatched_symbol") for symbol in symbols)
    structure = list(structural_lines(paths, matrix))
    if bands is not None:
        bands.extend(structure)
    structural_ink = {seq for item in structure for seq in item["seqnos"]}
    for index, path in enumerate(paths):
        if path["type"] != "s" or path["seqno"] in symbol_ink or path["seqno"] in structural_ink:
            continue
        if annotation_leader(paths, index):
            if bands is not None:
                bands.append(dict(kind="annotation_leader", seqnos=[path["seqno"]], bbox=list(path["rect"] * matrix)))
            continue
        strokes = borders[path["color"], path["width"]]
        parts: list[Any] = []
        points: list[Any] = []
        for k, item in enumerate(path["items"]):
            if item[0] in ("re", "qu"):
                rect = (item[1] if item[0] == "re" else item[1].rect) * matrix
                if module_size_like([rect.width, rect.height]):
                    rectangles.append(tuple(round(v, 2) for v in rect))
                vertices = [tuple(v) for v in (rect.tl, rect.tr, rect.br, rect.bl, rect.tl)]
                strokes.update(tuple(sorted(pair)) for pair in zip(vertices, vertices[1:]))
            if item[0] != "l":
                continue
            if display_paths is not None:
                _, start, end = display_paths[index]["items"][k]
                a, b = tuple(start), tuple(end)
            elif identity:
                a, b = tuple(item[1]), tuple(item[2])
            else:
                a, b = (tuple(pymupdf.Point(point) * matrix) for point in item[1:3])
            if a[0] == b[0] or a[1] == b[1]:
                strokes.add(tuple(sorted((a, b))))
            if points and a != points[-1]:
                parts.append(points)
                points = []
            if not points:
                points.append(a)
            points.append(b)
        if points and not path["closePath"]:
            parts.append(points)
        for part in parts:
            if len(part) == 2 and not path["closePath"] and path["dashes"] in ("[] 0", None):
                axes[path["color"]].append((part, path["width"]))
                if len(parts) > 1:
                    packed_ends.update(part)
                for point in part:
                    if stroke_layers.setdefault(point, path["layer"]) != path["layer"]:
                        stroke_layers[point] = None
            elif (part is points and part[0] != part[-1] and path["dashes"] in ("[] 0", None)
                  and all(item[0] == "l" for item in path["items"])):
                turns[path["color"], path["layer"]].append((part, path["width"]))
            else:
                lines.append(LineString(part))
    if packed_ends:
        # Within a packed PDF path, each straight run needs a physical joint on the same layer.
        ends = (pt for group in turns.values() for pair, _ in group for pt in pair)
        shared = _polyline_joints(axes, ends, rectangles, restrict=packed_ends)
        packed_ends -= {pt for pt in shared if stroke_layers[pt] is not None}
    lines.extend(_chains(axes, blocked=packed_ends))
    del axes, packed_ends
    for segments in fills.values():
        for line, indices in filled_chains(segments):
            if line is None:
                lines.extend(LineString(segments[i][0]) for i in indices)
            else:
                lines.append(line)
    lines.extend(_ribbon_lines(paths, matrix))
    for strokes in borders.values():
        stroke_segments = sorted({tuple((round(x, 2), round(y, 2)) for x, y in pair) for pair in strokes})
        # A dangling edge cannot bound a face. Drop it before allocating GEOS lines.
        degree = Counter(pt for edge in stroke_segments for pt in edge)
        sides = [(a, b) for a, b in stroke_segments if degree[a] > 1 and degree[b] > 1]
        del degree, stroke_segments
        if not sides:
            continue
        for face in polygonize(linestrings(sides)).geoms:
            x0, y0, x1, y1 = face.bounds
            if module_size_like((x1 - x0, y1 - y0)) and Polygon(face.exterior).area >= .99 * (x1 - x0) * (y1 - y0):
                rectangles.append(face.bounds)
    rectangles = [r for r in rectangles if r not in excluded]
    lines.extend(_chains(turns, joints=_polyline_joints(turns, stroke_layers, rectangles)))
    return rectangles, lines


def _cad_paths(layout, *, bands=None):
    rectangles, _ = cad_rectangles(layout)
    details = detail_marks(layout, rectangles)
    ignored = {h for d in details for h in d["handles"]}
    if bands is not None:
        bands.extend({**d, "handles": d["handles"][:6], "entities": len(d["handles"])} for d in details)
    rectangles = [r for r in rectangles if r["handle"] not in ignored]
    # A repeated first vertex also closes an outline, even without DXF flag 1.
    borders = {r["handle"] for r in rectangles}
    lines = []
    polylines = defaultdict(list)
    segments = defaultdict(list)
    for entity in layout:
        if entity.dxf.handle in ignored:
            continue
        if entity.dxftype() == "LINE":
            style = entity.dxf.layer, entity.dxf.color, entity.dxf.linetype, entity.dxf.lineweight
            segments[style].append(([entity.dxf.start.xy, entity.dxf.end.xy], 1))
        elif (entity.dxftype() == "LWPOLYLINE" and not entity.closed and len(entity) >= 2
              and entity.dxf.handle not in borders):
            line = LineString([tuple(p)[:2] for p in entity.vertices_in_wcs()])
            lines.append(line)
            polylines[tuple(line.coords)].append((entity.dxf.layer, entity.dxf.handle, entity.dxf.color))
    lines.extend(_chains(segments))
    routes = _paths([r["bbox"] for r in rectangles], lines)
    mark_cad_paths(layout, rectangles, polylines, routes)
    from pv_topology.extract.cad import inline
    from pv_topology.engineering.cad_wiring import inline_routes

    sheets, details = inline.drawing(layout)
    if sheets:
        for route in routes:
            if len(route["outlines"]) > 3:
                continue
            for frame in details:
                rect = box(*frame["bbox"])
                if rect.covers(box(*route["bbox"])) and rect.covers(LineString(route["axis"])):
                    route["schematic_frame"] = frame
                    break
        for wire in inline_routes(sheets) or ():
            routes.append(dict(bbox=wire.bbox, outlines=wire.panels, axis=wire.polyline,
                               member_set=True, handle=wire.evidence["wire"]["handles"][0],
                               label_handle=wire.evidence["label"]["handle"]))
    return routes


def _paths(rectangles, lines):
    exact = defaultdict(list)
    for x0, y0, x1, y1 in dict.fromkeys(rectangles):
        dims = tuple(sorted((round(x1 - x0, 6), round(y1 - y0, 6))))
        exact[dims].append(box(x0, y0, x1, y1))
    # A single symbol drawn first must not split a row of near-identical panels.
    groups: Any = defaultdict(list)
    for short, long in sorted(exact, key=lambda dims: (-len(exact[dims]), dims)):
        size = next((s for s in groups if abs(short - s[0]) <= s[0] * .05 and abs(long - s[1]) <= s[1] * .05),
                    (short, long))
        groups[size].extend(exact[short, long])
    paths = []
    tree = STRtree(lines)
    for size, outlines in groups.items():
        if len(outlines) < 2 or not size[0]:
            continue
        for index, sequence, terminal in local_sequences(outlines, tree, size[0]):
            if len(sequence) == 2:
                a, b = (box(*r) for r in sequence)
                if (a.covers(b) or b.covers(a)) and a.covers(lines[index]) and b.covers(lines[index]):
                    continue
            path = {"bbox": list(lines[index].bounds), "outlines": sequence,
                    "axis": list(lines[index].coords)}
            if terminal:
                path["terminal_extensions"] = terminal
            paths.append(path)
    return paths


def _drawing_paths(page):
    """Keep numeric line vertices. Only rectangle and quad operations need MuPDF objects."""
    import pymupdf

    paths = page.get_cdrawings()
    for path in paths:
        path["rect"] = pymupdf.Rect(path["rect"])
        if path["type"] != "s":
            continue
        for index, item in enumerate(path["items"]):
            if item[0] == "qu":
                path["items"][index] = ("qu", pymupdf.Quad(item[1]))
            elif item[0] == "re":
                path["items"][index] = ("re", pymupdf.Rect(item[1]).normalize(), item[2])
    return paths


def _observe(path, units, semantics=None):
    semantics = resolve_profile(semantics)
    found = {}
    if path.suffix.lower() == ".pdf":
        import pymupdf

        with pymupdf.open(path) as doc:
            for unit in units:
                page = doc[unit["source_ref"]["page"] - 1]
                drawings = _drawing_paths(page)
                original = pdf_page(page, True, drawings=drawings, readonly=True)
                data = pdf_text(original, semantics)
                data["printed_rows"] = list(printed_rows(data, drawings, page.rotation_matrix, semantics))
                data["labels"].extend(original_labels(original))
                data.update(pdf_devices(page, original))
                symbols = list(inverter_symbols(original["paths"]))
                data["inverter_symbols"] = symbols
                data["bands"] = [dict(kind="inverter_symbol", **s["symbol_ref"]) for s in symbols]
                ink = {seq for symbol in symbols for seq in symbol["symbol_ref"]["seqnos"]}
                data["paths"] = _paths(*_pdf_shapes(page, drawings, bands=data["bands"], symbol_ink=ink,
                                                   display_paths=original["paths"]))
                separate_partitions(data, original, drawings)
                mark_auxiliary(data["paths"], original, drawings, _rail_pairs(data["paths"]))
                found[unit["unit_id"]] = data
    else:
        doc, _ = load_dxf_document(path)
        for unit in units:
            layout = doc.layout(unit["source_ref"]["layout"])
            bands: list[Any] = []
            found[unit["unit_id"]] = dict(paths=_cad_paths(layout, bands=bands), bands=bands,
                                          cad_grids=observe_grids(layout, semantics), cad_devices=observe_devices(layout),
                                          **cad_text(layout, semantics))
    return found


def _original_observations(plan, cache):
    semantics = plan.config.get("semantic_profile")
    profile = resolve_profile(semantics).as_dict()
    observed = {}
    for source_id, source in plan.task["sources"].items():
        units = [u for u in plan.ledger["units"] if u["source_ref"]["source_id"] == source_id]
        path = Path(source["drawing"])
        if not cache or not cache.enabled:
            observed.update(_observe(path, units, semantics) if semantics is not None else _observe(path, units))
            continue
        digest = source_info(path)["sha256"]
        for unit in units:
            uid = unit["unit_id"]
            ref = unit["source_ref"]
            deps = {"drawing": digest, "page": ref.get("page"), "layout": ref.get("layout"),
                    "semantic_profile": profile}
            if semantics is not None:
                build = lambda: _observe(path, [unit], semantics)[uid]
            else:
                build = lambda: _observe(path, [unit])[uid]
            observed[uid] = cache.compute("validation.original_paths", deps, build,
                                          version=29 if ref.get("layout") else 41)
    return observed


def _match_paths(routes, objects):
    return match_route_outlines(routes, objects)


def _declared_terminal_overshoot(sequence, route, owners, strings):
    """Drop unowned endpoint extension only when the declared path is complete."""
    if len(sequence) < 3 or None in sequence:
        return sequence
    terminal = {tuple(bounds) for bounds in route.get("terminal_extensions") or ()}
    if not terminal:
        return sequence
    outlines = route.get("outlines") or []
    if len(outlines) != len(sequence):
        return sequence
    trimmed = {
        sequence[index] for index in (0, -1)
        if tuple(outlines[index]) in terminal and owners.get(sequence[index]) is None
    }
    if not trimmed:
        return sequence
    reduced = [mid for mid in sequence if mid not in trimmed]
    if not reduced or None in reduced:
        return sequence
    owners_after = {owners.get(mid) for mid in reduced}
    if len(owners_after) != 1 or None in owners_after:
        return sequence
    sid = next(iter(owners_after))
    string = strings.get(sid) or {}
    if (set(string.get("member_ids") or ()) != set(reduced)
            or string.get("declared_module_count") != len(reduced)):
        return sequence
    return reduced


def _rail_pairs(routes):
    by_row = defaultdict(list)
    for index, route in enumerate(routes):
        row = tuple(tuple(b) for b in route["outlines"])
        by_row[min(row, row[::-1])].append((tuple(route["bbox"]), index))
    pairs = {}
    for row, lines in by_row.items():
        if len(lines) != 2:
            continue
        (low, i), (high, j) = sorted(lines)
        # Two parallel lines must straddle every module, in opposite outer thirds.
        for axis in (0, 1):
            if (low[axis] == low[axis + 2] and high[axis] == high[axis + 2]
                    and low[1 - axis::2] == high[1 - axis::2]
                    and all(a < low[axis] < a + (b - a) / 3 and b - (b - a) / 3 < high[axis] < b
                            for a, b in (bounds[axis::2] for bounds in row))):
                pairs[row, low, high] = (i, j)
    return pairs


def _shared_rails(ledger, observed, members):
    """Identify mounting rails repeated verbatim on both support and earthing drawings."""
    by_sheet = {}
    candidates = defaultdict(list)
    for unit in ledger["units"]:
        uid = unit["unit_id"]
        ref = unit["source_ref"]
        if "page" not in ref:
            continue
        source = ref.get("source_id", "main")
        by_sheet[source, ref["page"]] = uid
        title = unit["signals"].get("vector_title", {})
        decision = ledger["decisions"].get(uid, {})
        if (title.get("matched_wiring_page") and decision.get("origin") == "automatic"
                and decision["decision"] == "reference" and not members.get(uid) and not observed[uid]["labels"]):
            candidates[source, title["matched_wiring_page"]].append((uid, title))
    excluded = {}
    for sheet, views in candidates.items():
        if len(views) != 2 or {t["text"] for _, t in views} != {"支架平面布置图", "接地平面布置图"}:
            continue
        primary = by_sheet[sheet]
        modules = members.get(primary, [])
        if (ledger["decisions"].get(primary, {}).get("decision") != "extract"
                or any(len(modules) != t["matched_modules"] for _, t in views)):
            continue
        (a, _), (b, _) = views
        first, second = (_rail_pairs(observed[uid]["paths"]) for uid in (a, b))
        shared = first.keys() & second.keys()
        boxes = [bounds for row, _, _ in shared for bounds in row]
        if not shared or len(boxes) != len(modules):
            continue
        # Recheck coverage against the actual extraction, not just the discovery count.
        dx, dy = (min(r[i] for r in boxes) - min(r[i] for _, r in modules) for i in (0, 1))
        shifted = [(mid, [x + dx, y + dy, u + dx, v + dy]) for mid, (x, y, u, v) in modules]
        matched, _ = _match_paths([{"outlines": boxes}], shifted)[0]
        if None in matched or len(set(matched)) != len(modules):
            continue
        for uid, pairs in ((a, first), (b, second)):
            excluded[uid] = {index for key in shared for index in pairs[key]}
    return excluded


def _wiring_signature(observation):
    # Translation and uniform scale do not change a repeated drawing.
    routes = []
    for path in observation["paths"]:
        bounds = path["outlines"]
        x, y = min(b[0] for b in bounds), min(b[1] for b in bounds)
        scale = max(b[2] - x for b in bounds)
        shape = tuple((round((a - x) / scale, 3), round((b - y) / scale, 3),
                       round((c - x) / scale, 3), round((d - y) / scale, 3)) for a, b, c, d in bounds)
        routes.append(min(shape, shape[::-1]))
    return Counter(routes), Counter((r["code"], r["count"], r.get("mppt")) for r in observation["labels"])


def _module_boxes(plan, topology, issues):
    members = defaultdict(list)
    regions = {r["region_id"]: r for r in topology["source"].get("regions", [])}
    heights = {u["unit_id"]: u["signals"]["bounds"][3] for u in plan.ledger["units"] if u["kind"] == "page"}
    for key, module in topology["modules"].items():
        primary = module["source_ref"]
        if primary.get("bbox") and primary.get("unit_id"):
            region = regions.get(primary.get("region_id"), {})
            height = region.get("page_height_pt", heights.get(primary["unit_id"]))
            polygon = module_polygon(module, region, height)
            xs, ys = zip(*polygon)
            actual = [min(xs), min(ys), max(xs), max(ys)]
            left, top, right, bottom = primary["bbox"]
            if actual[2] < left or right < actual[0] or actual[3] < top or bottom < actual[1]:
                issues.append(dict(type="original_geometry_conflict", module_id=key, source_ref=primary,
                                   projected_bbox=actual,
                                   description="Module geometry is outside its source outline. Recheck the drawing frame."))
                continue
        for ref in module.get("source_refs") or [primary]:
            if ref.get("bbox"):
                members[ref.get("unit_id")].append((key, ref["bbox"]))
    return members


def _edge_refs(modules, edges):
    # Keep both ends on their own drawings, including cross-page continuations.
    refs = {}
    for mid in sorted(set().union(*edges)):
        ref = modules[mid]["source_ref"]
        unit = ref.get("unit_id")
        if not unit or not ref.get("bbox"):
            continue
        if unit not in refs:
            refs[unit] = {k: ref[k] for k in ("unit_id", "page", "layout", "source_id", "coordinate_frame", "bbox")
                          if k in ref}
        else:
            first, second = refs[unit]["bbox"], ref["bbox"]
            refs[unit]["bbox"] = [min(first[0], second[0]), min(first[1], second[1]),
                                  max(first[2], second[2]), max(first[3], second[3])]
    return list(refs.values())


def _adjacent(order):
    return {frozenset(pair) for pair in zip(order, order[1:])}


def _order_conflicts(sid, edges, missing, candidates, paths_at):
    if len(candidates) == 1:
        order, ref = next(iter(candidates.items()))
        original = _adjacent(order)
        if edges - original:
            yield dict(type="original_order_conflict", string_id=sid, source_ref=ref,
                       observed_order=list(order), unsupported_edges=sorted(sorted(e) for e in edges - original),
                       unexplained_edges=sorted(sorted(e) for e in original - edges),
                       description="The confirmed order contradicts a continuous original path.")
    if candidates:
        return
    # A shortened route may have skipped an interior module, even without an exact member match.
    for a, b in sorted(sorted(e) for e in missing):
        spans = {}
        for order, ref in paths_at[a]:
            if b in order:
                left, right = sorted((order.index(a), order.index(b)))
                span = order[left:right + 1]
                spans[min(span, span[::-1])] = ref
        if len(spans) == 1:
            span, ref = next(iter(spans.items()))
            yield dict(type="original_order_conflict", string_id=sid, source_ref=ref,
                       observed_order=list(span), unsupported_edges=[[a, b]],
                       unexplained_edges=sorted(sorted(e) for e in _adjacent(span) - edges),
                       description="Candidate adjacency skips modules on the original path.")


def _verified_access_views(sid, label, units, observed, member_ids, label_paths, candidates):
    """Verify the same caption against a unique local path in every registered view."""
    if not label.get("text") or not label.get("mppt") or not label.get("count"):
        return
    for uid in units:
        copies = [item for item in observed[uid]["labels"] if item["code"] == sid]
        if len(copies) != 1 or any(copies[0].get(k) != label[k] for k in ("mppt", "count", "text")):
            return
        bbox = copies[0]["bbox"]
        status = label_binding({"unit_id": uid, "bbox": bbox}, member_ids, label_paths[uid, tuple(bbox)],
                               candidates, sid, [], counted=bool(COUNTED_LABEL.fullmatch(label["text"])))
        if status != "supported":
            return
    return dict(units=sorted(units), mppt=label["mppt"], count=label["count"], traced_count=len(member_ids))


def reverse_check(plan, topology, cache=None, *, paths=None, outcomes=None, access_rows=(),
                  verified_labels=None, devices=None):
    """Return located conflicts and distinguish supported from unmeasurable edges."""
    issues: list[Any] = []
    supported: Any = defaultdict(set)
    seen: set[Any] = set()
    members = _module_boxes(plan, topology, issues)
    observed = _original_observations(plan, cache)
    access = check_access(plan, topology, observed, access_rows, issues, cache=cache)
    if grids := verified_grids(observed, access_rows, issues):
        access["cad_grids"] = grids
    bands = {uid: data["bands"] for uid, data in observed.items() if data.get("bands")}
    if bands:
        access["excluded_outlines"] = {
            "count": sum(map(len, bands.values())),
            "by_kind": dict(Counter(item.get("kind", "band") for items in bands.values() for item in items)),
            "by_unit": {uid: len(items) for uid, items in bands.items()},
            "aligned_only": sum("aligned_outlines" in item for items in bands.values() for item in items),
            "examples": [dict(unit_id=uid, **items[-1]) for uid, items in list(bands.items())[:3]],
        }
    access.update(check_cross_page(plan, observed, topology, issues))
    if devices is not None:
        devices.extend(symbol_devices(plan, observed))
        devices.extend(note_devices(plan, observed, access["cross_page"].get("system_views", []), issues))
    access["access_conflicts"] += access["cross_page"].get("connection_conflicts", 0)
    rails = _shared_rails(plan.ledger, observed, members)
    if rails:
        access["mounting_rails_by_unit"] = {uid: len(indices) for uid, indices in rails.items()}

    @memoize
    def matched_paths(uid):
        routes, objects = observed[uid]["paths"], members[uid]
        # Ownership and evidence references are recomputed below, even on a geometry hit.
        return cache.compute(
            "validation.path_matches", {"paths": routes, "modules": objects},
            lambda: _match_paths(routes, objects),
        ) if cache else _match_paths(routes, objects)

    repeats = repeated_wiring(plan.ledger, observed, members, topology["strings"], matched_paths)
    verified_captions, disputed_captions = registered_captions(repeats, observed, matched_paths, topology["strings"])
    if repeats:
        access["repeated_wiring"] = repeats
        access["registered_captions"] = len(verified_captions)
    auxiliary, excluded_paths = {}, 0
    paths_by_members: Any = defaultdict(dict)
    cad_passages = defaultdict(list)
    view_pairs = topology["source"].get("unit_merge", {}).get("view_matches", [])
    passages = defaultdict(list)
    member_views = defaultdict(set)
    paths_at = defaultdict(list)
    label_checks: Any = Counter()
    label_paths: Any = defaultdict(dict)
    label_paths_bbox: Any = defaultdict(dict)
    centered_units: set[str] = set()
    labels_by_unit = {key: STRtree([box(*r["bbox"]) for r in data["labels"]]) for key, data in observed.items()}
    labels_by_handle = {(uid, label["handle"]): label for uid, data in observed.items()
                        for label in data["labels"] if "handle" in label}
    owners: dict[Any, Any] = {}
    strings_by_id: dict[Any, Any] = {}
    ambiguous: set[Any] = set()
    for string in topology["strings"]:
        strings_by_id[string["string_id"]] = string
        for mid in string["member_ids"]:
            if mid in owners:
                ambiguous.update((owners[mid], string["string_id"]))
            owners[mid] = string["string_id"]
    for unit in plan.ledger["units"]:
        uid = unit["unit_id"]
        decision = plan.ledger["decisions"].get(uid, {})
        if uid in plan.pending:
            continue
        primary = decision.get("duplicate_of")
        if primary and observed[uid]["paths"]:
            retained = plan.ledger["decisions"].get(primary, {})
            if retained.get("decision") == "extract" and not retained.get("duplicate_of") and members[primary]:
                if _wiring_signature(observed[uid]) != _wiring_signature(observed[primary]):
                    issues.append(dict(type="duplicate_wiring_mismatch", unit_id=uid, primary=primary,
                                       source_ref={**unit["source_ref"], "unit_id": uid, "bbox": unit["signals"]["bounds"]},
                                       description="Original path geometry or printed labels differ from the primary. "
                                                   "Classify the distinct wiring or exclude it with its own basis."))
                continue
            issues.append(dict(type="unretained_duplicate", unit_id=uid, primary=primary,
                               source_ref={**unit["source_ref"], "unit_id": uid, "bbox": unit["signals"]["bounds"]},
                               description="A duplicate wiring view needs a retained primary with measured modules."))
            continue
        routes = observed[uid]["paths"]
        if not routes:
            continue
        skipped = set(rails.get(uid, ()))
        skipped.update(i for pair in repeats.get(uid, ()) for i, _ in pair["path_pairs"])
        if len(skipped) == len(routes):
            continue
        indices = [i for i in range(len(routes)) if i not in skipped]
        matched = matched_paths(uid)
        if skipped:
            routes = [routes[i] for i in indices]
            matched = [matched[i] for i in indices]
        objects = members[uid]
        if unit["kind"] == "layout":
            excluded = cad_auxiliary_locations(routes, matched, labels_by_unit[uid], unit, objects)
        else:
            excluded = auxiliary_locations(routes, matched, objects, labels_by_unit[uid], decision.get("decision"))
        auxiliary.update({(uid, bounds): kind for bounds, kind in excluded.items()})
        for index, route, (sequence, bounds) in zip(indices, routes, matched, strict=True):
            if tuple(bounds) in excluded:
                excluded_paths += 1
                continue
            sequence = _declared_terminal_overshoot(sequence, route, owners, strings_by_id)
            ref = {**unit["source_ref"], "unit_id": uid, "bbox": bounds,
                   "coordinate_frame": "pdf_display_pt" if unit["kind"] == "page" else "drawing_xy"}
            group = frozenset(sequence)
            if view_pairs and unit["kind"] == "page":
                passages[uid].append((route, group))
            centered = "string_legend" in observed[uid] or (
                unit["kind"] == "layout" and any(
                    min(r[2] - r[0], r[3] - r[1]) > 100 for r in route["outlines"]))
            if centered:
                centered_units.add(uid)
            for anchor, distance, short in adjacent_labels(route, labels_by_unit[uid], use_center=centered):
                nearby = label_paths[uid, anchor]
                if group not in nearby or distance < nearby[group][0]:
                    nearby[group] = distance, short, ref, route["outlines"]
            if centered:
                for anchor, distance, short in adjacent_labels(route, labels_by_unit[uid]):
                    nearby = label_paths_bbox[uid, anchor]
                    if group not in nearby or distance < nearby[group][0]:
                        nearby[group] = distance, short, ref, route["outlines"]
            affected = sorted({owners[m] for m in sequence if m in owners})
            seen.update(m for m in sequence if m)
            if None in sequence:
                ambiguous.update(affected)
                item = dict(type="unexplained_wiring", unit_id=uid, source_ref=ref,
                            missing=sequence.count(None), observed=len(sequence),
                            description="Original path crosses repeated outlines outside the identified modules. "
                                        "Check omitted frames, crops or duplicate views.")
                if row := disputed_captions.get((uid, index)):
                    item.update(reason="reference_caption_review", string_id=row["string_id"],
                                source_refs=[ref, row["source_ref"]],
                                description="总图与接线图的组件和走线一致，串号、数量或标注位置未能对应，请核对两处原图。")
                issues.append(item)
            else:
                key = min(tuple(sequence), tuple(reversed(sequence)))
                if len(set(sequence)) == len(sequence):
                    paths_by_members[group][key] = ref
                    member_views[group].add(uid)
                    if unit["kind"] == "layout":
                        cad_passages[group].append(route)
                else:
                    ambiguous.update(affected)
                for mid in key:
                    paths_at[mid].append((key, ref))
                if len(affected) > 1 or any(m not in owners for m in sequence):
                    ambiguous.update(affected)
                    issues.append(dict(type="original_path_boundary", unit_id=uid, source_ref=ref,
                                       string_ids=affected, observed_order=sequence,
                                       description="Check a continuous path crossing ownership boundaries."))
            if route.get("member_set"):
                if paths is not None and None not in group and len(sequence) == len(group):
                    paths.append(dict(source_ref=dict(ref, entity_handles=[route["handle"]]),
                                      member_ids=sorted(group), edges=[]))
                continue
            adjacent = [[a, b] for a, b in zip(sequence, sequence[1:]) if a and b]
            for edge in adjacent:
                supported[frozenset(edge)].add(uid)
            if paths is not None and adjacent:
                paths.append({"source_ref": ref, "edges": adjacent})
    if auxiliary:
        access["auxiliary_paths"] = dict(
            locations=len(auxiliary), paths=excluded_paths,
            by_kind=dict(Counter(auxiliary.values())),
            by_unit=dict(Counter(uid for uid, _ in auxiliary)))
    if outcomes is None:
        outcomes = {}
    membership_counts: Any = Counter()
    multi_view: Any = Counter()
    access_disputes = {item["string_id"] for item in topology["unresolved"]
                       if item.get("reason") in {"access_row_missing", "access_table_conflict",
                                                "access_table_count_conflict"} and item.get("string_id")}
    missing_edges = 0
    checked_edges = 0
    for string in topology["strings"]:
        sid = string["string_id"]
        key = string["string_uid"]
        label_ref = string.get("source_ref") or {}
        unit_id = label_ref.get("unit_id")
        label = None
        grid_binding = (string.get("label_match_evidence") or {}).get("method") == "cad_access_row"
        if unit_id in labels_by_unit and string.get("label_text") and not grid_binding:
            handles = label_ref.get("entity_handles") or []
            if len(handles) == 1:
                # Rotated CAD text can have its insertion point outside the displayed label box.
                entity = labels_by_handle.get((unit_id, handles[0]))
                matches = [entity] if entity else []
            elif label_ref.get("bbox"):
                anchor = box(*label_ref["bbox"])
                matches = [observed[unit_id]["labels"][i] for i in labels_by_unit[unit_id].query(anchor)
                           if anchor.covers(labels_by_unit[unit_id].geometries[i].centroid)]
            else:
                matches = []
            status = check_label(string, matches, issues, plan.config.get("semantic_profile"))
            label_checks[status] += 1
            if status == "matched":
                label = matches[0]
        edges = {frozenset(edge) for edge in string["edges"]}
        for segment in string.get("confirmed_segments", []):
            edges.update(_adjacent(segment))
        checked_edges += len(edges)
        missing = edges - supported.keys()
        member_ids = frozenset(string["member_ids"])
        candidates = paths_by_members.get(member_ids, {})
        measured_views = set()
        if view_pairs:
            by_region = {ref["region_id"]: ref for ref in string["source_refs"]
                         if ref.get("region_id") and ref.get("unit_id")}
            for pair in view_pairs:
                if not {pair["overview"], pair["detail"]} <= by_region.keys():
                    continue
                refs = [by_region[pair[k]] for k in ("overview", "detail")]
                units = {ref["unit_id"] for ref in refs}
                gaps = [sorted(edge) for edge in edges if not units <= supported.get(edge, set())]
                multi_view["checked"] += 1
                multi_view["edges"] += len(edges)
                multi_view["supported_edges"] += len(edges) - len(gaps)
                if not units <= member_views[member_ids]:
                    ambiguous.add(sid)
                    issues.append(dict(type="duplicate_view_review", string_id=sid,
                                       source_ref=refs[0], source_refs=refs, unverified_edges=sorted(gaps),
                                       description="Check the complete module set independently on both views."))
                else:
                    multi_view["supported"] += 1
                    measured_views.update(units)
        missing_edges += len(missing)
        if sid in ambiguous or string.get("missing_module_ids") or string.get("conflict_module_ids"):
            member_status = "ambiguous"
        elif candidates:
            member_status = "supported"
        else:
            member_status = "insufficient"
        membership_counts[member_status] += 1
        binding = "insufficient"
        if label and member_status == "supported":
            anchor = tuple(label["bbox"])
            match_method = (string.get("label_match_evidence") or {}).get("method")
            path_evidence = label_paths_bbox if match_method == "unique_bbox" and unit_id in centered_units else label_paths
            nearby = path_evidence[unit_id, anchor]
            # A long inline caption can straddle a gap between its own modules.
            # Still require the original handle, count and a unique adjacent axis.
            if (not nearby and label.get("handle") and label["count"] == len(member_ids)
                    and any(p.get("label_handle") == label["handle"] for p in cad_passages.get(member_ids, ()))):
                nearby = label_paths_bbox[unit_id, anchor]
            if key in verified_captions and (not nearby or (member_ids in nearby and all(
                    nearby[member_ids][0] < value[0] for group, value in nearby.items() if group != member_ids))):
                binding = "supported"
            elif (not nearby and unit_id in measured_views
                    and repeated_caption(label, member_ids, measured_views, observed, passages)):
                binding = "supported"
                multi_view["offset_captions"] += 1
            else:
                binding = label_binding({**label_ref, "bbox": list(anchor)}, member_ids,
                                        nearby, candidates, sid, issues,
                                        counted=bool(COUNTED_LABEL.fullmatch(label.get("text", ""))))
            if binding == "supported" and verified_labels is not None:
                verified_labels.add(key)
            if (sid in access_disputes and binding == "supported" and unit_id in measured_views
                    and len(measured_views) >= 2 and len(edges) == len(member_ids) - 1
                    and all(measured_views <= supported[edge] for edge in edges)):
                proof = _verified_access_views(sid, label, measured_views, observed, member_ids, path_evidence, candidates)
                if proof:
                    access.setdefault("verified_access_views", {})[sid] = proof
        result: dict[str, Any] = {"membership_reverse_status": member_status, "label_binding_status": binding}
        conflicts = list(_order_conflicts(sid, edges, missing, candidates, paths_at))
        membership = None
        if not candidates and not conflicts and string["member_ids"]:
            supersets = {}
            for order, ref in paths_at[string["member_ids"][0]]:
                observed_ids = frozenset(order)
                if member_ids < observed_ids and all(owners.get(mid) in (None, sid) for mid in observed_ids - member_ids):
                    supersets[order] = ref
            if len(supersets) == 1:
                order, ref = next(iter(supersets.items()))
                order_list = list(order)
                filtered = [mid for mid in order_list if mid in member_ids]
                ordered_now = list(string.get("ordered_module_ids") or [])
                if ordered_now and filtered == list(reversed(ordered_now)):
                    order_list = list(reversed(order_list))
                    filtered = [mid for mid in order_list if mid in member_ids]
                if not ordered_now or filtered == ordered_now:
                    extra = sorted(set(order_list) - member_ids)
                    membership = dict(
                        type="original_path_membership", reason="original_path_membership",
                        string_id=sid, source_ref=ref, observed_order=order_list,
                        module_ids=extra,
                        description=f"Original path contains additional component(s) {extra} for string {sid}.")
        if conflicts:
            result["reverse_status"] = "conflict"
            issues.extend(conflicts)
        elif membership is not None:
            result["reverse_status"] = "ambiguous"
            issues.append(membership)
        elif edges and len(candidates) > 1:
            result["reverse_status"] = "ambiguous"
            consensus = set.intersection(*(_adjacent(order) for order in candidates))
            disputed = sorted(sorted(e) for e in edges - consensus)
            if member_status == "supported":
                result["order_gaps"] = disputed
            else:
                issues.append(dict(type="original_path_ambiguous", string_id=sid,
                                   source_ref=next(iter(candidates.values())), source_refs=list(candidates.values()),
                                   disputed_edges=disputed, observed_orders=[list(order) for order in candidates],
                                   description="Original paths support different orders for the same modules."))
        elif missing or (edges and member_status == "insufficient"):
            result["reverse_status"] = "insufficient"
            refs = _edge_refs(topology["modules"], missing) or [string["source_ref"]]
            issues.append(dict(type="original_path_review", string_id=sid,
                               source_ref=refs[0], source_refs=refs,
                               unsupported_edges=sorted(sorted(e) for e in missing),
                               description="Check which modules belong to this string across the unverified path sections."))
        elif not edges:
            result["reverse_status"] = "insufficient"
        else:
            result["reverse_status"] = "ambiguous" if sid in ambiguous else "supported"
        outcomes[key] = result
    if cad_passages or any((s.get("label_match_evidence") or {}).get("method") == "cad_access_row"
                           for s in topology["strings"]):
        check_missing_label(plan, topology, observed, access_rows, access, outcomes, cad_passages, issues)
    if devices is not None and any(d.get("cad_devices", {}).get("tags") for d in observed.values()):
        devices.extend(cad_inverters(plan, observed, topology, verified_labels, issues))
        access["access_conflicts"] += sum(i.get("reason") == "inverter_capacity_disagreement" for i in issues)
    if devices is not None and verified_labels:
        disputed_ids = {s["string_uid"] for s in disputed_captions.values()}
        devices.extend(legend_devices(plan, observed, topology, verified_labels - disputed_ids))
    if view_pairs:
        access["duplicate_views"] = dict(multi_view)
    bindings = Counter(row["label_binding_status"] for row in outcomes.values())
    counts = Counter(row["reverse_status"] for row in outcomes.values())
    return issues, dict(**access, strings=len(topology["strings"]), supported=counts["supported"],
                        membership_supported=membership_counts["supported"],
                        membership_insufficient=membership_counts["insufficient"],
                        membership_ambiguous=membership_counts["ambiguous"],
                        conflict=counts["conflict"], insufficient=counts["insufficient"],
                        ambiguous=counts["ambiguous"], checked_edges=checked_edges,
                        unsupported_edges=missing_edges, observed_modules=len(seen),
                        unmatched_modules=len(set(topology["modules"]) - seen),
                        label_bindings_supported=bindings["supported"],
                        label_bindings_conflict=bindings["conflict"],
                        label_bindings_insufficient=bindings["insufficient"],
                        labels_matched=label_checks["matched"], labels_review=label_checks["review"],
                        labels_unverified=len(topology["strings"]) - label_checks["matched"] - label_checks["review"],
                        paths=sum(len(data["paths"]) for data in observed.values()))
