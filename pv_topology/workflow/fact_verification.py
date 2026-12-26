"""Independent field checks. Only original pages supply expected routes and access rows."""
from collections import Counter, defaultdict
from contextlib import ExitStack
from dataclasses import dataclass, field as factory_field, replace
import re

import pymupdf
from shapely import LineString, Polygon, box
from shapely.affinity import affine_transform
from shapely.strtree import STRtree

from pv_topology.engineering import access, cad_access, cad_wiring, occurrences, ribbon_array, wiring, wiring_geometry
from pv_topology.engineering.access_prefix import reconcile_duplicate
from pv_topology.extract.glyph.recognition import PLAN_LABEL
from pv_topology.engineering.plan_references import identify_references
from pv_topology.extract.sources import pdf_page
from pv_topology.contracts.geometry import clamp_bbox
from pv_topology.contracts.fact_snapshot import requirement_counts
from . import cad_corroboration, fact_ownership
from .diagram_verification import DiagramRow, diagram_rows, note_parents
from .fact_replay import check_program_identity
from .raster_verification import resolve_tables, unused_port_parents


def _code(obj):
    return (obj.get("inferred_code") or obj.get("original_code") or "").strip().upper()


def _source_codes(obj):
    codes = {_code(obj)}
    if obj.get("label_status") == "inferred":
        original = str(obj.get("original_code") or "").strip().upper()
        if original:
            codes.add(original)
    codes.discard("")
    return codes


def _device_code(kind, value):
    text = str(value).strip().upper()
    if kind in ("mppt", "terminal"):
        match = re.fullmatch(r"(?:MPPT|DC|PV|端子)?[-_ ]*0*([1-9]\d*)", text)
        if match:
            return match[1]
    return text


def _location(unit, row):
    return dict(unit_id=unit, bbox=list(row.bbox))


@dataclass
class Observations:
    shapes: dict = factory_field(default_factory=dict)
    words: dict = factory_field(default_factory=dict)
    routes: dict = factory_field(default_factory=dict)
    tables: dict = factory_field(default_factory=dict)
    diagrams: dict = factory_field(default_factory=dict)
    diagram_units: dict = factory_field(default_factory=dict)
    note_tracks: dict = factory_field(default_factory=dict)
    native_blocks: dict = factory_field(default_factory=dict)
    raster: dict = factory_field(default_factory=dict)
    plan_references: list = factory_field(default_factory=list)
    signals: dict = factory_field(default_factory=dict)
    ambiguous: dict = factory_field(default_factory=dict)
    cad: dict = factory_field(default_factory=dict)
    cad_owners: dict = factory_field(default_factory=dict)
    access_corrections: list = factory_field(default_factory=list)
    provenance: dict = factory_field(default_factory=dict)
    ownership: dict = factory_field(default_factory=dict)
    ownership_loaders: dict = factory_field(default_factory=dict, repr=False, compare=False)


def _ownership_loader(context, unit, source, routes, ambiguous):
    def load():
        source_id = source["source_id"]
        origin = context.originals.get(source_id)
        if origin is None:
            return fact_ownership.PageOwnership(
                unit_id=unit, page=source["page"], page_bbox=None,
                symbols=(), strings=(), source_id=source_id,
                origin_sha256=context.hashes.get(source_id), available=False,
            )
        with pymupdf.open(stream=origin, filetype="pdf") as pdf:
            page = pdf[source["page"] - 1]
            record = pdf_page(page, True, readonly=True)
            captions = fact_ownership.legend_caption_observations(page, record)
            return fact_ownership.observe_page_ownership(
                record, unit, source["page"], routes=routes, ambiguous=ambiguous,
                legend_captions=captions, source_id=source_id,
                origin_sha256=context.hashes.get(source_id),
            )

    return load


def _reconcile_access_rows(sources):
    positions = defaultdict(list)
    for unit, rows in sources.tables.items():
        for index, row in enumerate(rows):
            positions[row.inverter].append((unit, index, row))
    for owner, group in positions.items():
        if (not owner or len({r.code for _, _, r in group}) == len(group)
                or any(r.order_status != "supported" or not r.order for _, _, r in group)):
            continue
        group.sort(key=lambda item: item[2].order)
        if [r.order for _, _, r in group] != list(range(1, len(group) + 1)):
            continue
        labels = defaultdict(list)
        for routes in sources.routes.values():
            for route in routes:
                if route.code.startswith(owner + "-"):
                    labels[route.code].append((route.evidence.get("label_text", ""), len(route.panels)))
        ports = [(r.code, r.mppt, r.count) for _, _, r in group]
        for code, (unit, index, row) in zip(reconcile_duplicate(owner, ports, labels), group):
            if code == row.code:
                continue
            sources.access_corrections.append(dict(original=row.code, inferred=code, location=_location(unit, row),
                                                   mppt=row.mppt, terminal=row.terminal))
            sources.tables[unit][index] = replace(row, code=code)


def observe_sources(context, evidence, *, task_id=None, cache=None, rules=None):
    from .source_cache import build_page_observation, source_cache_key
    from .cad_observation import observe_cad_units

    result = Observations()
    for unit, source in context.units().items():
        source_id = source["source_id"]
        result.provenance[unit] = dict(
            kind="cad" if "layout" in source else "pdf",
            source_id=str(source_id),
            origin_sha256=context.hashes.get(source_id),
            converted_sha256=context.converted.get(source_id),
        )
    blocks = {}
    connections: dict = defaultdict(dict)
    arrays = {}
    wanted: dict[str, set[int]] = defaultdict(set)
    for row in evidence.values():
        wanted[row["unit_id"]].update(row.get("seqnos") or [])
    with ExitStack() as stack:
        files = {}
        for unit, source in context.units().items():
            if "page" not in source:
                continue
            key = None
            observation = None
            if cache is not None:
                key = source_cache_key(context, source, task_id=task_id, rules=rules)
                observation, _ = cache.lookup(key)
            if observation is None:
                source_id = source["source_id"]
                if source_id not in files:
                    files[source_id] = stack.enter_context(
                        pymupdf.open(stream=context.originals[source_id], filetype="pdf")
                    )
                page = files[source_id][source["page"] - 1]
                observation = build_page_observation(pdf_page(page, True, readonly=True), source["page"], page=page, unit_id=unit)
                if cache is not None:
                    cache.put(key, observation)
            result.shapes[unit] = observation.shapes.select(wanted[unit])
            result.words[unit] = observation.words
            result.routes[unit] = list(observation.routes)
            result.ambiguous[unit] = observation.ambiguous
            blocks[unit] = observation.blocks
            if observation.connections:
                connections[source["source_id"]][unit] = observation.connections
                for inv, tracks in observation.connections["connection_notes"].items():
                    for track in tracks:
                        result.note_tracks.setdefault((inv, track["code"]), []).append((unit, track["heading"], track["bbox"]))
                for block in observation.connections["diagram_blocks"]:
                    result.diagram_units.setdefault(block["code"], set()).add(unit)
            result.signals[unit] = observation.signals
            if observation.raster and observation.raster.slots:
                result.raster[unit] = observation.raster
            if observation.array_sheet:
                arrays[unit] = observation.array_sheet
            result.ownership_loaders[unit] = _ownership_loader(
                context, unit, dict(source), tuple(observation.routes), tuple(observation.ambiguous),
            )
    for observed in connections.values():
        result.diagrams.update(diagram_rows(context.units(), observed, result.routes))
    cad_units = {
        unit: source for unit, source in context.units().items()
        if "layout" in source
    }
    if cad_units:
        cad_observations = observe_cad_units(
            context, cad_units, task_id=task_id, cache=cache, rules=rules,
        )
        result.cad_owners = fact_ownership.cad_owners(cad_observations)
        for unit, observation in cad_observations.items():
            result.cad[unit] = observation
            result.routes.setdefault(unit, []).extend(observation.wiring.routes)
            result.ambiguous.setdefault(unit, []).extend(
                item for item in observation.wiring.unresolved
                if item.code and item.panels
            )
            signals = list(result.signals.get(unit, ()))
            for table in observation.access.tables:
                missing = set(table.issues) - {"no_terminal_column"}
                for row in table.rows:
                    missing.update(set(row.issues).intersection({
                        "missing_sequence", "ambiguous_sequence", "ambiguous_string",
                        "missing_mppt", "ambiguous_mppt", "invalid_mppt",
                        "missing_count", "ambiguous_count", "invalid_count",
                        "missing_count_header", "missing_terminal", "invalid_terminal",
                    }))
                if table.status == "conflict":
                    missing.add("access_table_conflict")
                signals.append(access.Detection(
                    inverter=table.inverter,
                    bbox=table.bbox,
                    signals=("cad_access_table", "cad_native_text", "cad_grid"),
                    missing=tuple(sorted(missing)),
                    rows=0 if table.status == "conflict" else sum(bool(row.code) for row in table.rows),
                ))
            result.signals[unit] = signals
    result.tables = access.resolve_blocks(blocks)
    for unit, table_blocks in blocks.items():
        complete = {r.inverter for r in result.tables[unit] if r.order_status == "supported"}
        if complete:
            result.native_blocks[unit] = [block for block in table_blocks if block["inverter"] in complete]
    _reconcile_access_rows(result)
    labels = (route.code for sheet in arrays.values() for route in sheet.routes)
    for cell in resolve_tables(result.raster, labels):
        result.tables.setdefault(cell.unit_id, []).append(cell)
    cells_by_code = defaultdict(list)
    for table_rows in result.tables.values():
        for cell in table_rows:
            cells_by_code[cell.code.upper()].append(cell)
    counts = {key: rows[0].count for key, rows in cells_by_code.items()
              if len(rows) == 1 and rows[0].count and rows[0].order_status == "supported"}
    resolved_arrays = {}
    for unit, sheet in arrays.items():
        resolved = ribbon_array.resolve_array(sheet, counts)
        if not resolved:
            continue
        resolved_arrays[unit] = resolved
        covered = {seq for route in resolved for seq in route.seqnos}
        result.routes[unit] = resolved + [route for route in result.routes[unit]
                                          if not covered.intersection(route.seqnos)]
        result.ambiguous[unit] = [item for item in result.ambiguous[unit]
                                  if not covered.intersection(item.seqnos)]
    if resolved_arrays:
        owners = {row.inverter for code in counts for row in cells_by_code[code]}
        references = list(identify_references(result.routes, result.words, resolved_arrays, owners))
        for unit, route, reference in references:
            result.routes[unit].remove(route)
            result.plan_references.append(reference)
    table_counts = Counter(t.inverter for item in result.cad.values() for t in item.access.tables)
    for unit, observation in result.cad.items():
        rows = result.tables.setdefault(unit, [])
        for route in observation.wiring.routes:
            if inline := route.evidence.get("inline_access"):
                label = route.evidence["label"]
                rows.append(access.Row(
                    **inline, code=route.code, terminal="", count=label["count"], order=None,
                    bbox=tuple(label["bbox"]), unit_id=unit,
                ))
        for table in observation.access.tables:
            if table.status == "conflict":
                continue
            ranks = cad_access.active_row_ranks(table) if table_counts[table.inverter] == 1 else {}
            for row in table.rows:
                if not row.code:
                    continue
                rows.append(access.Row(
                    inverter=row.inverter,
                    code=row.code,
                    mppt=row.mppt,
                    terminal=row.terminal,
                    count=row.count,
                    order=ranks[row.code] if ranks else row.order,
                    bbox=row.bbox,
                    unit_id=unit,
                    page=None,
                    order_status="supported" if ranks else row.order_status,
                    order_scope=((unit, None, table.bbox),) if ranks else tuple(
                        (unit, page, bounds) for _, page, bounds in row.order_scope
                    ),
                    order_issues=tuple(dict.fromkeys((*row.order_issues, *row.issues))),
                ))
    return result


def _panel_ids(objects, evidence, transforms=()):
    by_unit = defaultdict(list)
    for key, obj in objects.items():
        if obj["kind"] == "module":
            unit = evidence[obj["refs"][0]]["unit_id"]
            poly = Polygon(obj["polygon"])
            if poly.is_valid and poly.area:
                by_unit[unit].append((key, poly))
    indexes = {unit: STRtree([p for _, p in items]) for unit, items in by_unit.items()}
    outgoing = defaultdict(list)
    for (source, target), (scale, offset) in (transforms or {}).items():
        outgoing[source].append((target, [scale, 0.0, 0.0, scale, offset[0], offset[1]]))

    def match(unit, outline):
        if unit not in indexes:
            return None
        hits = []
        for idx in indexes[unit].query(outline):
            key, poly = by_unit[unit][idx]
            # Require the submitted contour itself, not just its centre, to coincide.
            if outline.intersection(poly).area >= .95 * max(outline.area, poly.area):
                hits.append(key)
        return hits[0] if len(hits) == 1 else None

    def members(unit, route):
        details = route.details if isinstance(route, (wiring.UnresolvedRoute, cad_wiring.CadUnresolvedRoute)) else route.evidence
        if polygons := details.get("panel_outlines"):
            outlines = [Polygon(points) for points in polygons]
        else:
            outlines = [box(*bounds) for bounds in route.panels]
        if unit in indexes:
            return [match(unit, outline) for outline in outlines]
        cross_view = []
        for target, parameters in outgoing.get(unit, ()):
            if target not in indexes:
                continue
            identifiers = [match(target, affine_transform(outline, parameters)) for outline in outlines]
            if all(identifier is not None for identifier in identifiers):
                cross_view.append(identifiers)
        if len(cross_view) == 1:
            return cross_view[0]
        return [None for _ in outlines]

    return members, frozenset(indexes)


def _route_like(route):
    return len({tuple(panel) for panel in route.panels}) >= 2


def _same_cross_view(left, left_unit, right, right_unit, transforms):
    transform = transforms.get((left_unit, right_unit))
    return transform is not None and occurrences.same_view_geometry(left, right, transform)


def _same_or_fragment(item, item_unit, accepted, accepted_unit, transforms):
    if item_unit == accepted_unit:
        return (occurrences.same_view_route(item, accepted)
                or occurrences.route_fragment_of(item, accepted))
    return _same_cross_view(item, item_unit, accepted, accepted_unit, transforms)


def _dedupe_same_view(candidates):
    kept: list[tuple] = []
    for unit, route in candidates:
        if any(kept_unit == unit and occurrences.same_view_route(route, kept_route)
               for kept_unit, kept_route in kept):
            continue
        kept.append((unit, route))
    return kept


def _cross_view_groups(candidates, transforms):
    groups: list[list[tuple]] = []
    for item in candidates:
        unit, route = item
        group = next((
            existing for existing in groups
            if any(_same_cross_view(route, unit, other, other_unit, transforms)
                   for other_unit, other in existing)
        ), None)
        if group is None:
            groups.append([item])
        else:
            group.append(item)
    return groups


def _series_candidates(wires, ambiguous, transforms):
    if wires:
        return _dedupe_same_view(list(wires))
    route_like = _dedupe_same_view([(unit, route) for unit, route in ambiguous if _route_like(route)])
    corroborated = [
        item
        for group in _cross_view_groups(route_like, transforms)
        if len(group) >= 2
        for item in group
    ]
    return [
        (unit, route)
        for index, (unit, route) in enumerate(corroborated)
        if not any(
            other_unit == unit and occurrences.route_fragment_of(route, other)
            for other_index, (other_unit, other) in enumerate(corroborated)
            if other_index != index
        )
    ]


def _ambiguous_competitors(ambiguous, candidates, transforms):
    result = []
    for unit, item in ambiguous:
        # A labelled stub is insufficient evidence on its own, even when
        # it crosses just one module. A complete trace can disambiguate it.
        if candidates and not _route_like(item):
            continue
        if any(_same_or_fragment(item, unit, candidate, candidate_unit, transforms)
               for candidate_unit, candidate in candidates):
            continue
        result.append((unit, item))
    return result


def _ambiguous_index(ambiguous_routes, wires, transforms):
    index = defaultdict(list)
    multi = []
    preferred = {}
    for unit, routes in ambiguous_routes.items():
        for route in routes:
            if route.code:
                index[route.code.upper()].append((unit, route))
                continue
            candidates = route.details.get("label_candidates", ())
            strong = {c["code"].upper() for c in candidates
                      if {"fold_enclosure", "centered_axis_span"} <= set(c.get("evidence", ()))}
            if len({c["code"] for c in candidates}) < 2 or len(strong) != 1:
                continue
            key = (unit, id(route))
            preferred[key] = next(iter(strong))
            multi.append((unit, route))
    multi = _dedupe_same_view(multi)
    groups = []
    for group in _cross_view_groups(multi, transforms):
        codes = {preferred[(unit, id(route))] for unit, route in group}
        if len(codes) == 1 and len({unit for unit, _ in group}) >= 2:
            groups.append((next(iter(codes)), group))
    counts = Counter(code for code, _ in groups)
    for code, group in groups:
        if counts[code] != 1:
            continue
        wire_routes = wires.get(code, ())
        if wire_routes and not all(
            any(_same_or_fragment(route, unit, wire, wire_unit, transforms)
                for wire_unit, wire in wire_routes)
            for unit, route in group
        ):
            continue
        for unit, route in group:
            index[code].append((unit, route))
    return index


def _points_to(refs, evidence, unit, route, *, allow_label=False):
    for ref in refs:
        row = evidence[ref]
        if row["unit_id"] != unit:
            continue
        if row.get("seqnos"):
            if set(row["seqnos"]).intersection(route.seqnos):
                return True
        else:
            area = box(*row["bbox"])
            if isinstance(route, (wiring.UnresolvedRoute, cad_wiring.CadUnresolvedRoute)):
                lines, labels = route.polylines, route.label_bboxes
            else:
                lines, labels = [route.polyline], [route.label_bbox] if route.label_bbox else []
            if any(area.intersects(LineString(line)) for line in lines if len(line) > 1) or (
                    allow_label and any(area.intersects(box(*label)) for label in labels)):
                return True
    return False


def _canonical_route_value(route, *, ordered: bool):
    panels = list(route.panels)
    if not panels:
        return None
    dimensions = [min(box[2] - box[0], box[3] - box[1]) for box in panels]
    if any(size <= 0 for size in dimensions):
        return None
    scale = min(dimensions)
    left = min(box[0] for box in panels)
    bottom = min(box[1] for box in panels)
    top = max(box[3] for box in panels)

    def normalized(reflected: bool):
        boxes = []
        for x0, y0, x1, y1 in panels:
            low, high = ((top - y1, top - y0) if reflected else (y0 - bottom, y1 - bottom))
            boxes.append((
                round((x0 - left) / scale, 2),
                round(low / scale, 2),
                round((x1 - left) / scale, 2),
                round(high / scale, 2),
            ))
        if not ordered:
            boxes.sort()
        return tuple(boxes)

    value = min(normalized(False), normalized(True))
    return [list(box) for box in value]


def _canonical_unit(sources, survey, unit):
    seen = set()
    while unit not in seen:
        seen.add(unit)
        original = survey.get(unit, {}).get("duplicate_of")
        if not original or original not in sources.provenance:
            break
        unit = original
    return unit


def _mixed_corroboration(sources, doc, objects, focus):
    selected = objects if focus is None else {focus: objects[focus]}
    codes = {
        _code(obj): obj for obj in selected.values()
        if obj["kind"] == "string" and _code(obj)
    }
    if not codes:
        return None
    survey = {row["unit_id"]: row for row in doc["survey"]}
    records = []

    def add(unit, code, field, value, physical_subject, bbox, tag):
        own = sources.provenance.get(unit, {})
        canonical_unit = _canonical_unit(sources, survey, unit)
        canonical = sources.provenance.get(canonical_unit, own)
        kind = str(own.get("kind") or ("cad" if unit in sources.cad else "pdf"))
        scope = dict(kind=kind, unit_id=unit, bbox=list(bbox))
        observation = sources.cad.get(unit)
        if observation is not None:
            scope["layout"] = observation.layout
        records.append(dict(
            evidence_id=f"{kind}:{unit}:{code}:{field}:{tag}",
            kind=kind,
            subject=code,
            field=field,
            value=value,
            status="supported",
            physical_subject=physical_subject,
            scope=scope,
            origin_sha256=canonical.get("origin_sha256") or f"unit:{canonical_unit}",
            converted_sha256=canonical.get("converted_sha256"),
            content_fingerprint=canonical.get("content_fingerprint"),
            lineage=canonical.get("lineage"),
        ))

    for unit, routes in sources.routes.items():
        for index, route in enumerate(routes):
            code = str(route.code).strip().upper()
            if code not in codes:
                continue
            membership = _canonical_route_value(route, ordered=False)
            if membership is None:
                continue
            physical = code
            add(unit, code, "membership", membership, physical, route.bbox, f"route:{index}")
            if route.directed:
                order = _canonical_route_value(route, ordered=True)
                if order is not None:
                    add(unit, code, "order", order, physical, route.bbox, f"route:{index}")

    for unit, rows in sources.tables.items():
        for index, cell in enumerate(rows):
            code = str(cell.code).strip().upper()
            if code not in codes:
                continue
            physical = code
            if cell.inverter.strip():
                add(unit, code, "inverter", _device_code("inverter", cell.inverter),
                    physical, cell.bbox, f"row:{index}")
            if cell.mppt.strip():
                add(unit, code, "mppt", _device_code("mppt", cell.mppt),
                    physical, cell.bbox, f"row:{index}")
            if cell.terminal.strip():
                add(unit, code, "terminal", _device_code("terminal", cell.terminal),
                    physical, cell.bbox, f"row:{index}")
            if cell.count is not None:
                add(unit, code, "count", cell.count,
                    physical, cell.bbox, f"row:{index}")
            if cell.order is not None and cell.order_status == "supported":
                add(unit, code, "connection_order", cell.order,
                    physical, cell.bbox, f"row:{index}")

    kinds = {record["kind"] for record in records}
    if not {"pdf", "cad"} <= kinds:
        return None
    result = cad_corroboration.corroborate(records)
    return result, {record["evidence_id"]: record for record in records}


def _verify_series(row, obj, objects, evidence, candidates, match, report, checks, sources, aligned,
                   module_units, transforms=(), extra_corroborating=()):
    sid = row["subject"]
    code = _code(obj)
    locations = [_location(u, route) for u, route in candidates]
    members = row["membership"]["value"]
    if not candidates or members is None:
        return

    def geometry(parts, submitted_order, corroborating=()):
        payload = [
            (unit, route, match(unit, route))
            for unit, route in parts
        ]
        corroborating_payload = [
            (unit, route, match(unit, route))
            for unit, route in corroborating
        ]
        verdict = wiring_geometry.verify_series_geometry(
            payload, members, submitted_order, corroborating=corroborating_payload,
        )
        has_unresolved = any(
            isinstance(route, (wiring.UnresolvedRoute, cad_wiring.CadUnresolvedRoute))
            for _, route in list(parts) + list(corroborating)
        )
        has_multiple_labels = any(
            len(part.get("label_texts", ())) > 1
            for part in verdict.evidence["parts"] + verdict.evidence["corroborating"]
        )
        if (verdict.membership != "supported"
                or verdict.order in ("contradicted", "insufficient")
                or has_unresolved or has_multiple_labels):
            report.diagnostics.setdefault("series_geometry", {})[row["id"]] = dict(
                membership=verdict.membership, order=verdict.order, reason=verdict.reason,
                interpretations=verdict.interpretations, **verdict.evidence,
            )
        return verdict

    selected = _dedupe_same_view([
        (u, route) for u, route in candidates
        if _points_to(obj["refs"], evidence, u, route, allow_label=True)
    ])
    corroborating = _dedupe_same_view(list(extra_corroborating))
    if len(selected) > 1:
        groups = _cross_view_groups(selected, transforms)
        selected = []
        for group in groups:
            complete = [item for item in group if all(mid is not None for mid in match(*item))]
            direct = [item for item in complete if item[0] in module_units]
            chosen = (direct or complete or group)[0]
            selected.append(chosen)
            corroborating.extend(item for item in group if item is not chosen)
        corroborating = _dedupe_same_view(corroborating)
    if len(selected) > 1 and row["order"]["value"] is None and row["edges"]:
        # Separately labelled fragments can prove local edges without proving a join.
        paths = [match(u, part) for u, part in selected]
        pairs = {(a, b) for path in paths for a, b in zip(path, path[1:])}
        if (len({u for u, _ in selected}) == 1 and all(part.directed for _, part in selected)
                and Counter(m for path in paths for m in path) == Counter(members)
                and pairs == {(e["from"], e["to"]) for e in row["edges"]}):
            verdict = geometry(selected, None)
            if verdict.membership != "supported":
                checks["membership"] = verdict.membership
                report.issue(
                    "SERIES_OWNER_CONFLICT" if verdict.membership == "contradicted" else "SERIES_OWNER_UNRESOLVED",
                    sid, fields=[_field(row, "membership")], locations=locations, refs=obj["refs"],
                    reason=verdict.reason, interpretations=verdict.interpretations,
                )
            return
    joined = None
    if len(selected) == 2 and len(candidates) == 2 and selected[0][0] != selected[1][0]:
        if code in aligned or occurrences.shared_detail(selected, sources.routes, sources.words):
            # Only the physical frame that owns the actual submitted contours survives.
            selected = [(u, part) for u, part in selected
                        if all(mid is not None for mid in match(u, part))]
            direct = [(u, part) for u, part in selected if u in module_units]
            if direct:
                selected = direct
        else:
            joined = occurrences.continuation(selected, sources.routes, sources.words)
    if len(selected) != 1 and not joined:
        checks["membership"] = "insufficient"
        report.issue("SERIES_OWNER_UNRESOLVED", sid, fields=[_field(row, "membership")],
                     locations=locations, refs=obj["refs"], expected=code, observed=len(selected),
                     competitors=[dict(unit_id=u, seqnos=part.seqnos, bbox=part.bbox) for u, part in candidates])
        return
    parts = joined or selected
    locations = [_location(u, route) for u, route in parts]
    ordered = list(dict.fromkeys(mid for u, route in parts for mid in match(u, route)))
    submitted_order = row["order"]["value"]
    verdict = geometry(parts, submitted_order, corroborating)
    if None in ordered or (set(members) != set(ordered) and verdict.reason != "membership_ambiguous"):
        checks["membership"] = "contradicted" if None not in ordered else "insufficient"
        report.issue("SERIES_OWNER_CONFLICT" if None not in ordered else "MODULE_OUTLINE_UNRESOLVED",
                     sid, fields=[_field(row, "membership")], locations=locations,
                     refs=row["membership"]["refs"] + [r for mid in members for r in objects[mid]["refs"]],
                     expected=dict(code=code, panels=[p for _, r in parts for p in r.panels]), observed=members)
        return
    if verdict.membership != "supported":
        checks["membership"] = verdict.membership
        report.issue(
            "SERIES_OWNER_CONFLICT" if verdict.membership == "contradicted" else "SERIES_OWNER_UNRESOLVED",
            sid, fields=[_field(row, "membership")], locations=locations, refs=row["membership"]["refs"],
            reason=verdict.reason, interpretations=verdict.interpretations,
        )
        return
    if not all(_points_to(row["membership"]["refs"], evidence, u, part) for u, part in parts):
        checks["membership"] = "insufficient"
        report.issue("SERIES_MEMBERSHIP_EVIDENCE", sid, fields=[_field(row, "membership")],
                     locations=locations, refs=row["membership"]["refs"])
        return
    checks["membership"] = "supported"
    order = row["order"]["value"]
    edges = [(e["from"], e["to"]) for e in row["edges"]]
    frames = []
    by_member = {}
    for unit, route in parts:
        outlines = {mid: list(rect) for mid, rect in zip(match(unit, route), route.panels, strict=True)}
        frames.append(dict(unit_id=unit, code=route.code, seqnos=list(route.seqnos), outlines=outlines))
        by_member.update({mid: (unit, route) for mid in outlines})
    identity = frames[0] if len(frames) == 1 else dict(continuation=frames)
    if not order and not edges:
        if len(parts) == 1:
            unit, route = parts[0]
            container = (
                route.details
                if isinstance(route, (wiring.UnresolvedRoute, cad_wiring.CadUnresolvedRoute))
                else route.evidence
            )
            proof = container.get("counted_array")
            if proof and container.get("printed_count") and container["printed_count"] != len(members):
                report.issue("PRINTED_MODULE_COUNT_CONFLICT", sid, severity="unresolved",
                             locations=locations, refs=row["membership"]["refs"],
                             expected=container["printed_count"], observed=len(members),
                             reason="串号标注块数与独立验算的走线穿越块数不一致，保留原图实际穿越的组件")
            if proof and proof.get("traversal") and not route.directed:
                refs = [ref for ref in row["membership"]["refs"]
                        if _points_to([ref], evidence, unit, route)]
                report.diagnostics.setdefault("undirected_paths", {})[row["id"]] = dict(
                    modules=[ordered[i] for i in proof["traversal"]], refs=sorted(refs),
                    unit_id=unit, seqnos=list(route.seqnos),
                )
        return identity
    if ((order and not all(_points_to(row["order"]["refs"], evidence, u, part) for u, part in parts))
            or any(mid not in by_member or not _points_to(edge["refs"], evidence, *by_member[mid])
                   for edge in row["edges"] for mid in (edge["from"], edge["to"]))):
        checks["order"] = "insufficient"
        report.issue("SERIES_EDGE_EVIDENCE", sid, fields=[_field(row, "order"), _field(row, "edges")],
                     locations=locations, refs=[ref for edge in row["edges"] for ref in edge["refs"]])
        return
    if not all(r.directed for _, r in parts):
        checks["order"] = "insufficient"
        report.issue("SERIES_DIRECTION_REQUIRED", sid, fields=[_field(row, "order"), _field(row, "edges")],
                     locations=locations, refs=row["order"]["refs"], observed=order,
                     reason="原图支持组件集合，未定位到唯一极性。可撤回有向边并记录 order 缺口")
        return
    expected = list(zip(ordered, ordered[1:]))
    wrong = sorted(set(edges) - set(expected))
    if wrong or order and ordered != order:
        checks["order"] = "contradicted"
        report.issue("SERIES_EDGE_CONFLICT", sid, fields=[_field(row, "order"), _field(row, "edges")],
                     locations=locations, refs=row["order"]["refs"], expected=expected, observed=wrong,
                     reason="与原图极性方向完全相反" if order == ordered[::-1] else "相邻组件或方向与原图不符")
    elif order:
        if verdict.order == "supported":
            checks["order"] = "supported"
        else:
            checks["order"] = verdict.order or "insufficient"
            report.issue("SERIES_DIRECTION_REQUIRED", sid, fields=[_field(row, "order"), _field(row, "edges")],
                         locations=locations, refs=row["order"]["refs"], observed=order,
                         reason=verdict.reason)
    return identity


def _field(row, name):
    rid = row["id"].replace("~", "~0").replace("/", "~1")
    return f"/relations/{rid}/{name}"


def _original_code(obj):
    return str((obj or {}).get("original_code") or "").strip().upper()


def _rect_covers(outer, inner, tolerance=0.5):
    return (outer[0] - tolerance <= inner[0] and inner[2] <= outer[2] + tolerance
            and outer[1] - tolerance <= inner[1] and inner[3] <= outer[3] + tolerance)


def _one_ownership_location_covered(judgment, evidence, locations):
    for ref in judgment.get("refs") or ():
        row = evidence.get(ref)
        if row is None:
            continue
        for location in locations:
            if (row["unit_id"] == location.get("unit_id")
                    and _rect_covers(row["bbox"], location["bbox"])):
                return True
    return False


def _verify_owner_claim(row, objects, evidence, pages, report, checks, cad_owner=None):
    sid = row["subject"]
    judgment = row.get("inverter")
    if not judgment or judgment.get("value") is None:
        return
    claimed_key = judgment["value"]
    claimed = _code(objects.get(claimed_key))
    subject = _code(objects.get(sid))
    subject_object = objects.get(sid) or {}

    diag = report.diagnostics.setdefault("ownership", {})
    if not claimed or not subject:
        diag[row["id"]] = dict(
            state="insufficient", reason="printed_equipment_code_missing",
            claimed_inverter=claimed, subject_code=subject,
        )
        return
    same_code = [
        key for key, obj in objects.items()
        if obj.get("kind") == "inverter" and _code(obj) == claimed
    ]
    if same_code != [claimed_key]:
        diag[row["id"]] = dict(
            state="insufficient", reason="inverter_object_not_unique",
            claimed_inverter=claimed, inverter_objects=sorted(same_code),
        )
        return

    if cad_owner:
        locations = cad_owner["locations"]
        refs = [evidence[key] for key in judgment["refs"]]
        located = all(any(ref["unit_id"] == loc["unit_id"] and
                          set(loc["entity_handles"]) <= set(ref.get("entity_handles") or ())
                          for ref in refs) for loc in locations)
        # Cable evidence can be smaller than the axis-aligned envelope of rotated modules.
        subject_ref = cad_owner["subject"]
        local = [ref for ref in refs if ref["unit_id"] == subject_ref["unit_id"]]
        labelled = any(subject_ref["label"] in (ref.get("entity_handles") or ())
                       and _rect_covers(ref["bbox"], subject_ref["bbox"]) for ref in local)
        handles = {handle for ref in local for handle in ref.get("entity_handles") or ()}
        if not located or not labelled or not subject_ref["wire"] or not set(subject_ref["wire"]) <= handles:
            diag[row["id"]] = dict(state="insufficient", reason="submitted_evidence_does_not_locate_proof")
            return
        name = objects[claimed_key].get("name")
        if claimed != cad_owner["inverter"] or name and name != cad_owner["name"]:
            checks["inverter"] = "contradicted"
            report.issue("ACCESS_VALUE_CONFLICT", sid, "inverter", fields=[_field(row, "inverter")],
                         refs=judgment["refs"], locations=locations,
                         expected=[cad_owner["inverter"], cad_owner["name"]], observed=[claimed, name])
        else:
            checks["inverter"] = "supported"
        diag[row["id"]] = dict(state=checks["inverter"], reason="cad_tag_and_design", evidence=cad_owner)
        return
    inferred_labels = []
    for obj in objects.values():
        if obj.get("kind") != "string" or obj.get("label_status") != "inferred":
            continue
        inferred = _code(obj)
        printed = _original_code(obj)
        if not inferred or not printed:
            continue
        refs = [ref for ref in obj.get("refs") or () if ref in evidence]
        units = {evidence[ref]["unit_id"] for ref in refs}
        inferred_labels.append(dict(
            printed_code=printed,
            inferred_code=inferred,
            bboxes=[tuple(evidence[ref]["bbox"]) for ref in refs],
            unit_id=next(iter(units)) if len(units) == 1 else None,
        ))
    subject_bboxes = [
        tuple(evidence[ref]["bbox"])
        for ref in judgment.get("refs") or ()
        if ref in evidence
    ]
    verdict = fact_ownership.verify_sheet_ownership(
        subject,
        claimed,
        pages,
        printed_code=(
            _original_code(subject_object)
            if subject_object.get("label_status") == "inferred"
            else None
        ),
        subject_bboxes=subject_bboxes,
        inferred_labels=inferred_labels,
    )
    diagnostic = dict(state=verdict.state, reason=verdict.reason, evidence=verdict.evidence)
    diag[row["id"]] = diagnostic
    if verdict.state == "supported":
        subject_location = verdict.evidence.get("subject", {}).get("location")
        inverter_location = verdict.evidence.get("inverter", {}).get("location")
        if (subject_location is not None and inverter_location is not None
                and _one_ownership_location_covered(judgment, evidence, (subject_location,))
                and _one_ownership_location_covered(judgment, evidence, (inverter_location,))):
            checks["inverter"] = "supported"
        else:
            diagnostic.update(
                state="insufficient", reason="submitted_evidence_does_not_locate_proof",
                observed_state=verdict.state, observed_reason=verdict.reason,
            )
        return
    if verdict.state == "contradicted":
        checks["inverter"] = "contradicted"
        report.issue(
            "ACCESS_VALUE_CONFLICT", sid, "inverter", fields=[_field(row, "inverter")],
            refs=judgment.get("refs") or [], locations=verdict.evidence.get("locations", []),
            expected=verdict.inverter_code, observed=claimed,
        )


def verify_branch_label(branches, row, objects, evidence, checks, report):
    matches = branches.get(row["subject"], ())
    if not matches:
        return
    values = {value for value, _ in matches}
    locations = [location for _, location in matches]
    for index, field in enumerate(("inverter", "mppt", "terminal")):
        key = row[field]["value"]
        if key is None:
            return
        refs = row[field]["refs"]
        if not any(evidence[ref]["unit_id"] == loc["unit_id"] and
                   list(clamp_bbox(loc["bbox"], evidence[ref]["bbox"]) or ()) == loc["bbox"]
                   for ref in refs for loc in locations):
            return
        expected = sorted({_device_code(field, value[index]) for value in values})
        observed = _device_code(field, objects[key].get("original_code"))
        if len(values) == 1 and expected == [observed]:
            checks[field] = "supported"
            continue
        conflict = observed not in expected
        checks[field] = "contradicted" if conflict else "insufficient"
        report.issue("ACCESS_VALUE_CONFLICT" if conflict else "ACCESS_VALUE_UNRESOLVED",
                     row["subject"], field, fields=[_field(row, field)], refs=refs, locations=locations,
                     expected=expected, observed=observed)
        return


def _verify_access(row, objects, evidence, candidates, scope, report, checks,
                   *, ownership_pages=None, cad_owner=None):
    sid = row["subject"]
    locations = [_location(u, cell) for u, cell in candidates]
    position = row.get("connection_order")
    if scope == "absent" and (candidates or position):
        report.issue("ACCESS_SOURCE_CONFLICT", sid, locations=locations, refs=objects[sid]["refs"])
    if not position and (candidates or scope in ("present", "pending")):
        checks["connection_order"] = "missing"
        report.issue("MISSING_CONNECTION_ORDER", sid, fields=[_field(row, "connection_order")],
                     locations=locations, refs=row["inverter"]["refs"],
                     expected="confirmed or unresolved with gap", observed=None)
    if not candidates:
        if position and position["value"] and scope == "pending":
            checks["connection_order"] = "insufficient"
            report.issue("ACCESS_ORDER_UNRESOLVED", sid, refs=position["refs"])
        if scope == "absent" and ownership_pages is not None:
            _verify_owner_claim(row, objects, evidence, [] if cad_owner else ownership_pages(), report, checks, cad_owner)
        return
    for name in ("inverter", "mppt", "terminal", "connection_order"):
        judgment = row.get(name)
        if not judgment or judgment["value"] is None:
            continue
        target = judgment["value"]
        observed = target if name == "connection_order" else _device_code(name, _code(objects.get(target, {})))
        expected = {cell.order if name == "connection_order" else _device_code(name, getattr(cell, name))
                    for _, cell in candidates}
        refs = judgment["refs"]
        def located_at(unit, cell):
            bounds = cell.bbox
            if isinstance(cell, DiagramRow) and name in ("inverter", "mppt"):
                unit = cell.wiring_unit
                bounds = cell.heading if name == "inverter" else cell.note
            return any(evidence[r]["unit_id"] == unit
                       and box(*evidence[r]["bbox"]).intersection(box(*bounds)).area > 0 for r in refs)

        located = any(located_at(u, cell) for u, cell in candidates)
        conflict = False
        if name == "connection_order":
            conflict = any(cell.order_status == "conflict" for _, cell in candidates)
            located = located and all(
                cell.order_status == "supported" and all(
                    any(evidence[r]["unit_id"] == page and
                        box(*evidence[r]["bbox"]).intersection(box(*bounds)).area > 0 for r in refs)
                    for page, _, bounds in cell.order_scope if page and page != u)
                for u, cell in candidates)
        if conflict:
            checks[name] = "contradicted"
            code = "ACCESS_VALUE_CONFLICT"
        elif not located or len(expected) != 1 or None in expected or "" in expected:
            checks[name] = "insufficient"
            code = "ACCESS_VALUE_UNRESOLVED"
        elif observed not in expected:
            checks[name] = "contradicted"
            code = "ACCESS_VALUE_CONFLICT"
        else:
            checks[name] = "supported"
            continue
        report.issue(code, sid, name, fields=[_field(row, name)], refs=refs, locations=locations,
                     expected=sorted(expected, key=str), observed=observed)


def _verified_wiring_pair(geometry, members, cell):
    if not geometry or len(geometry["parts"]) != 1 or len(geometry.get("corroborating", [])) != 1:
        return
    views = geometry["parts"] + geometry["corroborating"]
    if views[0]["unit_id"] == views[1]["unit_id"]:
        return
    for view in views:
        labels = [text for text in view["label_texts"] if text.startswith(cell.code + "-")]
        if view["code"] != cell.code or Counter(view["panel_ids"]) != Counter(members) or len(labels) != 1:
            return
        match = PLAN_LABEL.fullmatch(labels[0])
        if not match or (match[1], "MPPT" + match[2], int(match[3])) != (cell.code, cell.mppt, cell.count):
            return
    return sorted(v["unit_id"] for v in views)


def _cited_pdf_wires(routes, string, membership, evidence):
    """Bind a repeated printed code to its own label and cable on the original sheet."""
    for unit, route in routes:
        if not isinstance(route, wiring.Route) or not route.label_bbox:
            continue
        if route.code != _original_code(string) or route.evidence.get("label_text") != route.code:
            continue
        if not any(evidence[ref]["unit_id"] == unit and evidence[ref].get("bbox")
                   and all(abs(a-b) < 1e-5 for a, b in zip(route.label_bbox, evidence[ref]["bbox"], strict=True))
                   for ref in string["refs"]):
            continue
        cited = {seq for ref in membership["refs"] if evidence[ref]["unit_id"] == unit
                 for seq in evidence[ref].get("seqnos") or ()}
        if route.seqnos and cited.issuperset(route.seqnos):
            yield unit, route


def _verify_counts(doc, strings, cells, wires, evidence, report):
    series = {r["subject"]: r for r in doc["relations"] if r["kind"] == "series"}
    connections = {r["subject"]: r for r in doc["relations"] if r["kind"] == "string_connections"
                   and r["id"] in report.verification}
    groups = defaultdict(list)
    for sid, link in connections.items():
        code = _code(strings[sid])
        counts = {cell.count for _, cell in cells[code]}
        if not counts or len(counts) != 1 or None in counts:
            continue
        row = series.get(sid)
        count = len(row["membership"]["value"] or []) if row else 0
        actual = count or strings[sid].get("declared_module_count")
        if not actual or actual in counts:
            continue
        unit, cell = cells[code][0]
        item = dict(subject=sid, table=cell.count, traced=actual, locations=[_location(u, c) for u, c in cells[code]])
        state = report.verification[link["id"]]
        supported = (len(cells[code]) == 1 and row is not None and count
                     and report.verification[row["id"]]["membership"] == "supported"
                     and state["inverter"] == state["mppt"] == "supported")
        routes = wires[code]
        if row and supported and len(routes) == 1 and isinstance(routes[0][1], cad_wiring.CadWiringRoute):
            source, route = routes[0]
            label = route.evidence.get("label")
            if (source == unit and label and label["count"] == count == len(route.panels)
                    and any(label["handle"] in (evidence[k].get("entity_handles") or ())
                            for k in row["membership"]["refs"] if evidence[k]["unit_id"] == source)):
                item.update(reason="printed_wiring_count_and_verified_members", label=label["handle"])
        elif row and supported and cell.order_status == "supported" and state.get("connection_order") == "supported":
            geometry = report.diagnostics.get("series_geometry", {}).get(row["id"])
            if views := _verified_wiring_pair(geometry, row["membership"]["value"], cell):
                item.update(reason="aligned_wiring_views", views=views)
            elif not (geometry and geometry.get("corroborating")):
                cited = list(_cited_pdf_wires(routes, strings[sid], row["membership"], evidence))
                if len(cited) == 1 and len(cited[0][1].panels) == count:
                    source, route = cited[0]
                    item.update(reason="verified_wiring_count", unit_id=source, seqnos=list(route.seqnos))
        groups[unit, cell.inverter, cell.mppt].append(item)
    for group in groups.values():
        balanced = (
            len(group) == 2
            and sum(i["table"] - i["traced"] for i in group) == 0
            and (
                (all(i.get("reason") == "aligned_wiring_views" for i in group)
                 and group[0]["views"] == group[1]["views"])
                or (all(i.get("reason") == "verified_wiring_count" for i in group)
                    and group[0]["unit_id"] == group[1]["unit_id"]
                    and set(group[0]["seqnos"]).isdisjoint(group[1]["seqnos"]))
            )
        )
        for item in group:
            if balanced or item.get("reason") == "printed_wiring_count_and_verified_members":
                report.diagnostics.setdefault("count_discrepancies", []).append(item)
            else:
                report.issue("ACCESS_COUNT_CONFLICT", item["subject"], locations=item["locations"],
                             expected=[item["table"]], observed=item["traced"])


def verify_relations(sources, doc, objects, evidence, report, replay):
    focus = report.focus
    if sources.cad_owners:
        designs = {(sources.cad[unit].source_id, row["inverter"]): row["watts"]
                   for (unit, _), row in sources.cad_owners.items()}
        for unit, observation in sources.cad.items():
            for system in observation.devices["single_line"]:
                design = designs.get((observation.source_id, system["code"]))
                if design is not None and design != system["watts"]:
                    report.diagnostics.setdefault("capacity_discrepancies", []).append(dict(
                        inverter=system["code"], design_w=design, system_w=system["watts"], unit_id=unit,
                    ))
    if sources.access_corrections:
        report.diagnostics["access_corrections"] = sources.access_corrections
    if sources.plan_references:
        report.diagnostics["plan_references"] = sources.plan_references
    station = not focus and "fragment" not in report.diagnostics
    survey = {row["unit_id"]: row for row in doc["survey"]}
    strings = {k: o for k, o in objects.items() if o["kind"] == "string"}
    labels = set().union(*(_source_codes(o) for o in strings.values()))
    claims = {c.get("inverter_id"): c for c in doc["claims"]}
    summary = claims.get(None, {}).get("value")
    wires: dict[str, list] = defaultdict(list)
    cells: dict[str, list] = defaultdict(list)
    incomplete = set()
    for unit, signals in sources.signals.items():
        decision = survey.get(unit, {})
        for signal in signals:
            if signal.missing or not signal.rows:
                incomplete.add(signal.inverter)
            if station and (signal.missing or not signal.rows) and (
                    summary == "absent" or "access" not in decision.get("roles", ()) or decision.get("decision") == "ignore"):
                report.issue("ACCESS_SOURCE_CONFLICT", unit, signal.inverter, locations=[_location(unit, signal)],
                             observed=signal.signals, expected=signal.missing)
    for pages, index in ((sources.routes, wires), (sources.tables, cells)):
        for unit, items in pages.items():
            decision = survey.get(unit, {})
            original = decision.get("duplicate_of")
            if original and items:
                primary = pages.get(original, [])
                if primary == items or (index is wires and occurrences.duplicate_routes(items, primary)):
                    continue
                report.issue("DUPLICATE_SOURCE_CONFLICT", unit, original, refs=decision["refs"],
                             locations=[_location(unit, item) for item in items])
            for item in items:
                label = item.code.upper()
                index[label].append((unit, item))
                if not station:
                    continue
                if index is cells and (summary == "absent" or "access" not in decision.get("roles", ())
                                       or decision.get("decision") == "ignore"):
                    report.issue("ACCESS_SOURCE_CONFLICT", unit, label, locations=[_location(unit, item)])
                if index is wires and ("wiring" not in decision.get("roles", ()) or decision.get("decision") != "extract"):
                    report.issue("WIRING_SOURCE_CONFLICT", unit, label, locations=[_location(unit, item)])
                if label not in labels:
                    report.issue("MISSING_SOURCE_STRING", unit, label, locations=[_location(unit, item)])
    for obj in strings.values():
        if obj.get("label_status") != "inferred":
            continue
        inferred = _code(obj)
        printed = _original_code(obj)
        if not inferred or not printed or inferred == printed:
            continue
        matches = [
            (unit, route)
            for unit, route in wires.get(printed, ())
            if _points_to(obj["refs"], evidence, unit, route, allow_label=True)
        ]
        existing = {(unit, id(route)) for unit, route in wires.get(inferred, ())}
        for unit, route in matches:
            if (unit, id(route)) not in existing:
                wires[inferred].append((unit, route))
                existing.add((unit, id(route)))
    table_units: dict[str, set[str]] = defaultdict(set)
    for inverter, units in sources.diagram_units.items():
        table_units[inverter].update(units)
        for unit in units:
            if station and ("access" not in survey[unit]["roles"] or survey[unit]["decision"] == "ignore"):
                report.issue("ACCESS_SOURCE_CONFLICT", unit, inverter)
    for group in cells.values():
        for unit, cell in group:
            table_units[cell.inverter].add(unit)
    if station:
        # These are original observations after verified duplicate sheets were removed.
        observations: dict[str, Counter] = defaultdict(Counter)
        for label, routes in wires.items():
            for unit, route in routes:
                if label != route.code.upper():
                    continue  # An inferred label is an alias of this same physical route.
                observations[unit].update(routes=1, members=len(route.panels))
        for rows in cells.values():
            for unit, entry in rows:
                observations[unit]["access_rows"] += 1
                if entry.count is not None:
                    observations[unit]["declared_modules"] += entry.count
        report.diagnostics["source_counts"] = {unit: dict(values) for unit, values in observations.items()}
        for key, claim in claims.items():
            if key is None or key not in objects:
                continue
            units = table_units.get(_code(objects[key]))
            if units and (claim["value"] == "absent" or not any(
                    evidence[r]["unit_id"] in units for r in claim["refs"])):
                report.issue("ACCESS_SCOPE_CONFLICT", key, refs=claim["refs"])
        for label, group in wires.items():
            if len(group) > 1:
                for unit, route in group:
                    if not any(label in _source_codes(o)
                               and _points_to(o["refs"], evidence, unit, route, allow_label=True)
                               for o in strings.values()):
                        report.issue("MISSING_SOURCE_STRING", unit, label, identity=route.bbox,
                                     locations=[_location(unit, route)])
    aligned, transforms = occurrences.aligned_views(wires, cells)
    ambiguous = _ambiguous_index(sources.ambiguous, wires, transforms)
    match, module_units = _panel_ids(objects, evidence, transforms)
    gaps = {(g["target"], g["field"]): g for g in doc["gaps"]}
    fields = {"series": ("membership", "order"),
              "string_connections": ("inverter", "mppt", "terminal", "connection_order")}
    parents = set(unused_port_parents(sources, doc, objects, evidence)) if sources.raster or sources.native_blocks else set()
    if sources.note_tracks:
        parents.update(note_parents(sources.note_tracks, doc, objects, evidence))
    from .branch_labels import branch_index

    branches = branch_index(sources.words, objects)
    ownership_cache = None

    def ownership_pages():
        nonlocal ownership_cache
        if ownership_cache is not None:
            return ownership_cache
        known = set(sources.ownership) | set(sources.ownership_loaders)
        competing_routes = {
            unit for pages in (sources.routes, sources.ambiguous)
            for unit, rows in pages.items() if rows
        }
        selected = {
            unit for unit, decision in survey.items()
            if unit in known and "wiring" in decision.get("roles", ())
            and decision.get("decision") == "extract" and not decision.get("duplicate_of")
        }
        selected |= (known & competing_routes) | set(sources.ownership)
        units = sorted(selected) if selected else sorted(known)
        ownership_cache = []
        for unit in units:
            page = sources.ownership.get(unit)
            if page is None and (loader := sources.ownership_loaders.get(unit)) is not None:
                page = loader()
                sources.ownership[unit] = page
            if page is not None:
                ownership_cache.append(page)
        return ownership_cache

    for row in doc["relations"]:
        subject = row["subject"]
        if focus and subject != focus:
            continue
        kind = row["kind"]
        checks = {k: "not_checked" if row[k]["value"] is not None else "unresolved"
                  for k in fields.get(kind, ("target",)) if row.get(k)}
        report.verification[row["id"]] = checks
        if kind == "series":
            obj = strings[subject]
            label = _code(obj)
            if gap := gaps.get((row["id"], "membership")):
                competing = [(u, part) for u, part in wires[label] + ambiguous[label]
                             if _points_to(obj["refs"], evidence, u, part, allow_label=True)]
                missing_refs = [_location(u, part) for u, part in competing
                                if not _points_to(gap["refs"], evidence, u, part, allow_label=True)]
                missing_candidates = {mid for u, part in competing for mid in match(u, part)
                                      if mid and mid not in gap["candidates"]}
                if missing_refs or missing_candidates:
                    report.issue("GAP_COVERAGE_INCOMPLETE", subject, refs=gap["refs"], locations=missing_refs,
                                 expected=sorted(missing_candidates), fields=[_field(row, "membership")])
            series_candidates = _series_candidates(wires[label], ambiguous[label], transforms)
            # Multi-label folds keep the complete candidate list and the cross-view identification.
            series_candidates = [(u, part if part.code else replace(part, code=label))
                                 for u, part in series_candidates]
            extra_corroborating = []
            if wires[label]:
                extra_corroborating = [
                    (unit, item) for unit, item in ambiguous[label]
                    if any(_same_cross_view(item, unit, candidate, candidate_unit, transforms)
                           for candidate_unit, candidate in series_candidates)
                ]
            identity = _verify_series(row, obj, objects, evidence, series_candidates, match, report, checks,
                                      sources, aligned, module_units, transforms, extra_corroborating)
            if wires[label]:
                raw_competitors = [
                    (unit, item) for unit, item in ambiguous[label]
                    if item.details.get("constraint") or isinstance(item, cad_wiring.CadUnresolvedRoute)
                ]
                competitors = [
                    (unit, item) for unit, item in raw_competitors
                    if not any(_same_or_fragment(item, unit, candidate, candidate_unit, transforms)
                               for candidate_unit, candidate in series_candidates)
                ]
            else:
                competitors = _ambiguous_competitors(ambiguous[label], series_candidates, transforms)
            if row["membership"]["value"] and competitors:
                checks["membership"] = "insufficient"
                if checks["order"] == "supported":
                    checks["order"] = "insufficient"
                report.issue("SERIES_OWNER_UNRESOLVED", subject, fields=[_field(row, "membership")],
                             locations=[_location(u, item) for u, item in competitors],
                             competitors=[dict(unit_id=u, seqnos=item.seqnos, bbox=item.bbox)
                                          for u, item in competitors],
                             observed=sorted({item.reason for _, item in competitors}), refs=obj["refs"])
            for field in ("membership", "order", "edges"):
                check_program_identity(report, replay, _field(row, field), identity)
        elif kind == "string_connections":
            inv = row["inverter"]["value"]
            scope = claims.get(inv, {}).get("value", summary)
            inverter = _code(objects.get(inv, {}))
            label = _code(strings[subject])
            candidates = cells[label]
            original = wires[label]
            if sources.diagrams:
                hits = [(unit, route) for unit, route in original
                        if _points_to(strings[subject]["refs"], evidence, unit, route, allow_label=True)]
                if len(hits) == 1:
                    unit, route = hits[0]
                    diagram = sources.diagrams.get((unit, tuple(route.seqnos)))
                    if diagram is not None:
                        candidates = [*candidates, (diagram.unit_id, diagram)]
            cad_owner = sources.cad_owners.get((original[0][0], label)) if len(original) == 1 and not ambiguous[label] else None
            if not candidates and (None in incomplete or inverter in incomplete or inverter in table_units):
                if scope == "absent":
                    report.issue("ACCESS_SOURCE_CONFLICT", subject, refs=row["inverter"]["refs"])
                scope = "pending"
            _verify_access(
                row, objects, evidence, candidates, scope, report, checks,
                ownership_pages=ownership_pages, cad_owner=cad_owner,
            )
            if not candidates and scope == "present":
                verify_branch_label(branches, row, objects, evidence, checks, report)
            for child, parent in (("mppt", "inverter"), ("terminal", "mppt")):
                if checks[child] == checks[parent] == "supported":
                    parents.add((row[child]["value"], row[parent]["value"]))
            for field, state in checks.items():
                location = None
                if len(candidates) == 1 and state == "supported":
                    unit, cell = candidates[0]
                    location = dict(_location(unit, cell), code=cell.code, inverter=cell.inverter,
                                    mppt=cell.mppt, terminal=cell.terminal)
                check_program_identity(report, replay, _field(row, field), location)
    _verify_counts(doc, strings, cells, wires, evidence, report)
    for row in doc["relations"]:
        if row["kind"] not in ("mppt_inverters", "terminal_mppts") or row["id"] not in report.verification:
            continue
        if (row["subject"], row["target"]["value"]) in parents:
            report.verification[row["id"]]["target"] = "supported"
    corroborated = _mixed_corroboration(sources, doc, objects, focus)
    if corroborated is not None:
        result, by_id = corroborated
        report.diagnostics["cad_corroboration"] = result
        for field in result["fields"]:
            if field["status"] != "conflict":
                continue
            rows = [by_id[key] for key in field["evidence_ids"] if key in by_id]
            locations = [
                dict(unit_id=record["scope"]["unit_id"], bbox=record["scope"]["bbox"])
                for record in rows
            ]
            report.issue(
                "CAD_CORROBORATION_CONFLICT", field["subject"], field["field"],
                observed=field.get("values", [field.get("value")]),
                evidence_ids=field["evidence_ids"], locations=locations,
            )
        for conflict in result["subject_conflicts"]:
            rows = [
                record for record in by_id.values()
                if record["subject"].upper() == conflict["subject"].upper()
            ]
            locations = [
                dict(unit_id=record["scope"]["unit_id"], bbox=record["scope"]["bbox"])
                for record in rows
            ]
            report.issue(
                "CAD_SUBJECT_CONFLICT", conflict["subject"],
                expected=conflict["physical_subjects"], observed=conflict["physical_subjects"],
                locations=locations,
            )
    # Count an omitted physical label only once even when both sheets expose it.
    missing = 0
    if station:
        for label in (wires.keys() | cells.keys()) - labels:
            missing += 5 + int(bool(cells.get(label)) or summary in ("pending", "present"))
    present = {(r["kind"], r["subject"]) for r in doc["relations"]}
    for key, obj in objects.items():
        if focus and key != focus:
            continue
        if obj["kind"] == "string":
            if ("series", key) not in present:
                missing += 2
            if ("string_connections", key) not in present:
                missing += 3 + int(bool(cells[_code(obj)]) or summary in ("pending", "present"))
        elif obj["kind"] in ("mppt", "terminal"):
            parent = "mppt_inverters" if obj["kind"] == "mppt" else "terminal_mppts"
            missing += (parent, key) not in present
    report.requirements = requirement_counts(report.verification.values(), missing)
