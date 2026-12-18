"""Check drawing paths independently of the forward region plan and calibration."""

from collections import Counter, defaultdict
from pathlib import Path

from shapely import STRtree
from shapely.geometry import LineString, Polygon, box
from shapely.ops import polygonize

from pv_topology.contracts.drawing import module_polygon
from pv_topology.extract.linework_chains import endpoint_chains
from pv_topology.extract.pdf.linework import triangle_strips
from pv_topology.extract.discovery import cad_rectangles
from pv_topology.extract.glyph.recognition import original_labels
from pv_topology.extract.sources import load_dxf_document, pdf_page
from pv_topology.workflow.units import _module_size

from .cross_page import check_cross_page, printed_rows
from .line_outlines import outlined_bands
from .original_text import cad_text, check_access, check_label, pdf_text


def _chains(groups):
    for segments in groups.values():
        for points, indices in endpoint_chains([ends for ends, _ in segments], 0):
            widths = [segments[i][1] for i in indices]
            if points and max(widths) <= 1.3 * min(widths):
                yield LineString(points)
            else:
                for i in indices:
                    yield LineString(segments[i][0])


def _pdf_shapes(page, paths, *, bands=None):
    rectangles, lines = [], []
    import pymupdf

    matrix = page.rotation_matrix
    borders = defaultdict(set)
    axes = defaultdict(list)
    strips = list(triangle_strips(paths))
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
            axes[fill].append((list(axis.coords), width))
    for path in paths:
        if path["type"] != "s":
            continue
        strokes = borders[path["color"], path["width"]]
        points = []
        for item in path["items"]:
            if item[0] in ("re", "qu"):
                rect = (item[1] if item[0] == "re" else item[1].rect) * matrix
                if _module_size([rect.width, rect.height]):
                    rectangles.append(tuple(round(v, 2) for v in rect))
                vertices = [tuple(v) for v in (rect.tl, rect.tr, rect.br, rect.bl, rect.tl)]
                strokes.update(tuple(sorted(pair)) for pair in zip(vertices, vertices[1:]))
            if item[0] != "l":
                continue
            a, b = (tuple(point * matrix) for point in item[1:3])
            if a[0] == b[0] or a[1] == b[1]:
                strokes.add(tuple(sorted((a, b))))
            if points and a != points[-1]:
                lines.append(LineString(points))
                points = []
            if not points:
                points.append(a)
            points.append(b)
        if points and not path["closePath"]:
            if len(points) == 2 and path["dashes"] in ("[] 0", None):
                axes["stroke", path["color"]].append((points, path["width"]))
            else:
                lines.append(LineString(points))
    lines.extend(_chains(axes))
    for strokes in borders.values():
        segments = sorted({tuple((round(x, 2), round(y, 2)) for x, y in pair) for pair in strokes})
        for face in polygonize(segments):
            x0, y0, x1, y1 = face.bounds
            if _module_size((x1 - x0, y1 - y0)) and Polygon(face.exterior).area >= .99 * (x1 - x0) * (y1 - y0):
                rectangles.append(face.bounds)
    return rectangles, lines


def _cad_shapes(layout):
    rectangles, _ = cad_rectangles(layout)
    lines = []
    segments = defaultdict(list)
    for entity in layout:
        if entity.dxftype() == "LINE":
            style = entity.dxf.layer, entity.dxf.color, entity.dxf.linetype, entity.dxf.lineweight
            segments[style].append(([entity.dxf.start.xy, entity.dxf.end.xy], 1))
        elif entity.dxftype() == "LWPOLYLINE" and not entity.closed and len(entity) >= 2:
            lines.append(LineString(entity.get_points("xy")))
    lines.extend(_chains(segments))
    return [tuple(r["bbox"]) for r in rectangles], lines


def _paths(rectangles, lines):
    groups = defaultdict(list)
    for x0, y0, x1, y1 in dict.fromkeys(rectangles):
        short, long = sorted((x1 - x0, y1 - y0))
        size = next((s for s in groups if abs(short - s[0]) <= s[0] * .05 and abs(long - s[1]) <= s[1] * .05),
                    (short, long))
        groups[size].append(box(x0, y0, x1, y1))
    paths = []
    tree = STRtree(lines)
    for size, outlines in groups.items():
        if len(outlines) < 2 or not size[0]:
            continue
        hits = defaultdict(list)
        for outline in outlines:
            core = outline.buffer(-size[0] * .15)
            for index in tree.query(core, predicate="intersects"):
                hits[index].append((lines[index].project(outline.centroid), list(outline.bounds)))
        for index, sequence in hits.items():
            sequence.sort()
            if len(sequence) >= 2 and all(b[0] - a[0] > .75 * size[0] for a, b in zip(sequence, sequence[1:])):
                paths.append({"bbox": list(lines[index].bounds), "outlines": [b for _, b in sequence]})
    return paths


def _observe(path, units):
    found = {}
    if path.suffix.lower() == ".pdf":
        import pymupdf

        with pymupdf.open(path) as doc:
            for unit in units:
                page = doc[unit["source_ref"]["page"] - 1]
                drawings = page.get_drawings()
                data = pdf_text(page)
                data["printed_rows"] = list(printed_rows(data, drawings, page.rotation_matrix))
                data["labels"].extend(original_labels(pdf_page(page, True, drawings=drawings)))
                data["bands"] = []
                data["paths"] = _paths(*_pdf_shapes(page, drawings, bands=data["bands"]))
                found[unit["unit_id"]] = data
    else:
        doc, _ = load_dxf_document(path)
        for unit in units:
            layout = doc.layout(unit["source_ref"]["layout"])
            found[unit["unit_id"]] = dict(paths=_paths(*_cad_shapes(layout)), **cad_text(layout))
    return found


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
            actual = box(min(xs), min(ys), max(xs), max(ys))
            if actual.disjoint(box(*primary["bbox"])):
                issues.append(dict(type="original_geometry_conflict", module_id=key, source_ref=primary,
                                   projected_bbox=list(actual.bounds),
                                   description="Module geometry is outside its source outline. Recheck the drawing frame."))
                continue
        for ref in module.get("source_refs") or [primary]:
            if ref.get("bbox"):
                members[ref.get("unit_id")].append((key, box(*ref["bbox"])))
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


def reverse_check(plan, topology, cache=None, *, paths=None, outcomes=None, access_rows=()):
    """Return located conflicts and distinguish supported from unmeasurable edges."""
    issues, supported, seen = [], defaultdict(set), set()
    members = _module_boxes(plan, topology, issues)
    observed = {}
    for source_id, source in plan.task["sources"].items():
        units = [u for u in plan.ledger["units"] if u["source_ref"]["source_id"] == source_id]
        path = Path(source["drawing"])
        deps = {"drawing": source.get("drawing_sha256", source["sha256"]),
                "units": [[u["unit_id"], u["source_ref"]] for u in units]}
        data = cache.compute("validation.original_paths", deps, lambda: _observe(path, units), version=6) if cache else (
            _observe(path, units))
        observed.update(data)
    access = check_access(plan, topology, observed, access_rows, issues)
    bands = {uid: data["bands"] for uid, data in observed.items() if data.get("bands")}
    if bands:
        access["excluded_outlines"] = {
            "count": sum(map(len, bands.values())),
            "by_unit": {uid: len(items) for uid, items in bands.items()},
            "aligned_only": sum("aligned_outlines" in item for items in bands.values() for item in items),
            "examples": [dict(unit_id=uid, **items[-1]) for uid, items in list(bands.items())[:3]],
        }
    access.update(check_cross_page(plan, observed, topology, issues))
    access["access_conflicts"] += access["cross_page"].get("connection_conflicts", 0)
    paths_by_members = defaultdict(dict)
    paths_at = defaultdict(list)
    label_checks = Counter()
    labels_by_unit = {key: STRtree([box(*r["bbox"]) for r in data["labels"]]) for key, data in observed.items()}
    owners = {module: s["string_id"] for s in topology["strings"] for module in s["member_ids"]}
    ambiguous = set()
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
        objects = members[uid]
        tree = STRtree([shape for _, shape in objects])
        for path in observed[uid]["paths"]:
            sequence = []
            outlines = [box(*bounds) for bounds in path["outlines"]]
            for shape in outlines:
                matches = {objects[i][0] for i in tree.query(shape.centroid, predicate="within")
                           if shape.intersection(objects[i][1]).area >= .9 * max(shape.area, objects[i][1].area)}
                sequence.append(next(iter(matches)) if len(matches) == 1 else None)
            bounds = [min(s.bounds[0] for s in outlines), min(s.bounds[1] for s in outlines),
                      max(s.bounds[2] for s in outlines), max(s.bounds[3] for s in outlines)]
            ref = {**unit["source_ref"], "unit_id": uid, "bbox": bounds,
                   "coordinate_frame": "pdf_display_pt" if unit["kind"] == "page" else "drawing_xy"}
            affected = sorted({owners[m] for m in sequence if m in owners})
            seen.update(m for m in sequence if m)
            if None in sequence:
                ambiguous.update(affected)
                issues.append(dict(type="unexplained_wiring", unit_id=uid, source_ref=ref,
                                   missing=sequence.count(None), observed=len(sequence),
                                   description="Original path crosses repeated outlines outside the identified modules. "
                                               "Check omitted frames, crops or duplicate views."))
            else:
                key = min(tuple(sequence), tuple(reversed(sequence)))
                paths_by_members[frozenset(sequence)][key] = ref
                for mid in key:
                    paths_at[mid].append((key, ref))
                if len(affected) > 1 or any(m not in owners for m in sequence):
                    ambiguous.update(affected)
                    issues.append(dict(type="original_path_boundary", unit_id=uid, source_ref=ref,
                                       string_ids=affected, observed_order=sequence,
                                       description="Check a continuous path crossing ownership boundaries."))
            adjacent = [[a, b] for a, b in zip(sequence, sequence[1:]) if a and b]
            for edge in adjacent:
                supported[frozenset(edge)].add(uid)
            if paths is not None and adjacent:
                paths.append({"source_ref": ref, "edges": adjacent})
    if outcomes is None:
        outcomes = {}
    multi_view = Counter()
    view_pairs = topology["source"].get("unit_merge", {}).get("view_matches", [])
    missing_edges = 0
    checked_edges = 0
    for string in topology["strings"]:
        sid = string["string_id"]
        key = string["string_uid"]
        label_ref = string.get("source_ref") or {}
        unit_id = label_ref.get("unit_id")
        if unit_id in labels_by_unit and label_ref.get("bbox") and string.get("label_text"):
            anchor = box(*label_ref["bbox"])
            matches = [observed[unit_id]["labels"][i] for i in labels_by_unit[unit_id].query(anchor)
                       if anchor.covers(labels_by_unit[unit_id].geometries[i].centroid)]
            label_checks[check_label(string, matches, issues)] += 1
        edges = {frozenset(edge) for edge in string["edges"]}
        for segment in string.get("confirmed_segments", []):
            edges.update(_adjacent(segment))
        checked_edges += len(edges)
        missing = edges - supported.keys()
        if view_pairs and edges:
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
                if gaps:
                    ambiguous.add(sid)
                    issues.append(dict(type="duplicate_view_review", string_id=sid,
                                       source_ref=refs[0], source_refs=refs, unverified_edges=sorted(gaps),
                                       description="Some adjacent modules lack independent path evidence in both views."))
                else:
                    multi_view["supported"] += 1
        missing_edges += len(missing)
        candidates = paths_by_members[frozenset(string["member_ids"])]
        conflicts = list(_order_conflicts(sid, edges, missing, candidates, paths_at))
        if conflicts:
            outcomes[key] = "conflict"
            issues.extend(conflicts)
        elif edges and len(candidates) > 1:
            outcomes[key] = "ambiguous"
            consensus = set.intersection(*(_adjacent(order) for order in candidates))
            issues.append(dict(type="original_path_ambiguous", string_id=sid,
                               source_ref=next(iter(candidates.values())), source_refs=list(candidates.values()),
                               disputed_edges=sorted(sorted(e) for e in edges - consensus),
                               observed_orders=[list(order) for order in candidates],
                               description="Original paths support different orders for the same modules."))
        elif missing:
            outcomes[key] = "insufficient"
            refs = _edge_refs(topology["modules"], missing) or [string["source_ref"]]
            issues.append(dict(type="original_path_review", string_id=sid,
                               source_ref=refs[0], source_refs=refs,
                               unsupported_edges=sorted(sorted(e) for e in missing),
                               description="Check unsupported adjacency against original paths or correct the order."))
        elif not edges:
            outcomes[key] = "insufficient"
        else:
            outcomes[key] = "ambiguous" if sid in ambiguous else "supported"
    if view_pairs:
        access["duplicate_views"] = dict(multi_view)
    counts = Counter(outcomes.values())
    return issues, dict(**access, strings=len(topology["strings"]), supported=counts["supported"],
                        conflict=counts["conflict"], insufficient=counts["insufficient"],
                        ambiguous=counts["ambiguous"], checked_edges=checked_edges,
                        unsupported_edges=missing_edges, observed_modules=len(seen),
                        unmatched_modules=len(set(topology["modules"]) - seen),
                        labels_matched=label_checks["matched"], labels_review=label_checks["review"],
                        labels_unverified=len(topology["strings"]) - label_checks["matched"] - label_checks["review"],
                        paths=sum(len(data["paths"]) for data in observed.values()))
