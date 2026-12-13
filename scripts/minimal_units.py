"""Unit ledger for PDF pages and CAD layouts, plus agent triage decisions."""

import re
from collections import Counter
from math import isfinite

from minimal_compile import read_json, write_json
from pdf_access_tables import region_spec


ROLES = ("wiring", "access", "system", "drawing", "notes")
DECISIONS = ("extract", "reference", "ignore")
SAFE_REGION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


def _safe_region_id(region_id):
    return isinstance(region_id, str) and bool(SAFE_REGION_ID.fullmatch(region_id))


def _region_id_default(unit_id, index):
    return f"{unit_id}-R{index}"


def _bounds(value, label):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 4:
        raise ValueError(f"{label}: bounds must be [xmin, ymin, xmax, ymax]")
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        raise ValueError(f"{label}: bounds must be four finite numbers")
    if not all(isfinite(item) for item in numbers):
        raise ValueError(f"{label}: bounds must be four finite numbers")
    if numbers[0] >= numbers[2] or numbers[1] >= numbers[3]:
        raise ValueError(f"{label}: bounds must have xmin<xmax and ymin<ymax")
    return numbers


def _transform(value, label):
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 6:
        raise ValueError(f"{label}: transform must be six numbers")
    try:
        numbers = [float(item) for item in value]
    except (TypeError, ValueError):
        raise ValueError(f"{label}: transform must be six numbers")
    if not all(isfinite(item) for item in numbers):
        raise ValueError(f"{label}: transform must be six numbers")
    if numbers[0] * numbers[3] == numbers[1] * numbers[2]:
        raise ValueError(f"{label}: transform must be invertible")
    return numbers


def _validate_labels(labels, roles, label):
    valid = (isinstance(labels, list) and "wiring" in roles
             and all(isinstance(entry, dict) and isinstance(entry.get("id"), str)
                     and isinstance(entry.get("bbox"), list) and len(entry["bbox"]) == 4
                     for entry in labels))
    if not valid:
        raise ValueError(f"labels for {label} must be a list of {{id, bbox}} on a wiring unit")


def _module_size(size):
    try:
        short, long = sorted(float(value) for value in size)
    except (TypeError, ValueError):
        return False
    return short >= 3.0 and long >= 4.0 and long / short <= 6.0


def _view_priority(roles):
    for index, role in enumerate(("wiring", "access", "system")):
        if role in roles:
            return index
    return 3


def _suggestion(roles, reason):
    return {"roles": roles, "priority": _view_priority(roles), "reason": reason}


def _viewed(ledger, unit_id):
    return unit_id in (ledger.get("views") or [])


def _evidenced(decision):
    reason = (decision or {}).get("reason")
    return isinstance(reason, str) and bool(reason.strip())


def _classified(decision):
    return bool(decision) and decision.get("viewed") is True and _evidenced(decision)


def record_view(directory, unit_id):
    ledger = read_json(directory / "units.json")
    views = ledger.setdefault("views", [])
    if unit_id not in views:
        views.append(unit_id)
    write_json(directory / "units.json", ledger)


def _pdf_unit(page):
    clusters = page.get("outline_clusters") or page.get("outline_signatures") or []
    arrays = [item for item in clusters if _module_size(item.get("size_pt") or [])]
    array = max(arrays, key=lambda item: item.get("count", 0), default=None)
    module_like = sum(item.get("count", 0) for item in clusters)
    array_like = array.get("count", 0) if array else 0
    linework = sum(item.get("count", 0) for item in page.get("linework_signatures") or [])
    headings = page.get("access_headings") or []
    access_titles = page.get("access_title_hints") or []
    mppt = page.get("mppt_port_mentions", 0)
    system = page.get("system_tokens", 0)
    titles = page.get("topology_title_hints") or []
    words = page.get("word_count", 0)
    raster = page.get("raster_coverage_fraction", 0)
    strokes = page.get("stroke_paths", 0)
    filled = page.get("filled_rect_count", 0)
    roles, reasons = [], []
    if len(headings) >= 2 or access_titles or (headings and mppt >= 2):
        roles.append("access")
        reasons.append(f"{len(headings)} access headings / {mppt} MPPT tokens")
    if (array_like >= 50 or (array_like and linework and page.get("string_label_count"))
            or (module_like >= 20 and linework >= 100)
            or (titles and module_like >= 8) or (filled >= 20 and linework >= 100)):
        roles.insert(0, "wiring")
        reasons.insert(0, f"{array_like or module_like} module-like outlines with {linework} cable paths")
    if "wiring" not in roles and "access" not in roles:
        if mppt >= 2 or system >= 2:
            roles.append("system")
            reasons.append(f"{max(mppt, system)} system tokens")
        elif raster >= .45 or strokes >= 100:
            roles.append("drawing")
            reasons.append("linework/raster without a module array")
        elif words >= 40:
            roles.append("notes")
            reasons.append(f"{words} words without a module array")
    signals = {"bounds": page.get("bounds_pt"), "module_like": module_like, "array_like": array_like,
               "linework": linework, "stroke_paths": strokes, "label_count": page.get("string_label_count"),
               "access_headings": len(headings), "mppt_tokens": mppt, "system_tokens": page.get("system_tokens"),
               "word_count": words, "raster_fraction": raster, "title_hints": titles,
               "visual_hash": page.get("visual_hash")}
    return {"unit_id": f"P{page['page']}", "kind": "page", "source_ref": {"page": page["page"]},
            "signals": signals, "suggested": _suggestion(roles, "; ".join(reasons) or "no signal")}


def _cad_unit(index, layout):
    outlines = layout.get("outline_candidates") or []
    by_layer = Counter()
    for item in outlines:
        by_layer[item["layer"]] += item.get("count", 0)
    module_layer, module_like = (by_layer.most_common(1)[0] if by_layer else (None, 0))
    wires = sum(item.get("count", 0) for item in layout.get("wire_candidates") or [])
    labels = len(layout.get("string_anchors") or [])
    roles_by_text = Counter()
    for item in layout.get("text_candidates") or []:
        roles_by_text[item["role"]] += item.get("count", 0)
    headings = roles_by_text.get("access_header", 0)
    mppt = roles_by_text.get("mppt", 0)
    roles, reasons = [], []
    if headings >= 2 or (headings and mppt >= 2):
        roles.append("access")
        reasons.append(f"{headings} access headings / {mppt} MPPT tokens")
    if module_like >= 1 and wires >= 1 and labels >= 1 or module_like >= 50:
        roles.insert(0, "wiring")
        reasons.insert(0, f"{module_like} module outlines, {wires} wires, {labels} labels")
    if not roles:
        if mppt >= 2:
            roles.append("system")
            reasons.append(f"{mppt} MPPT tokens")
        elif wires or module_like:
            roles.append("drawing")
            reasons.append("CAD geometry without string labels")
    signals = {"bounds": None, "module_like": module_like, "array_like": module_like,
               "linework": wires, "label_count": labels, "access_headings": headings,
               "mppt_tokens": mppt, "module_layer": module_layer, "visual_hash": layout.get("visual_hash"),
               "system_tokens": layout.get("system_tokens")}
    return {"unit_id": f"L{index}", "kind": "layout", "source_ref": {"layout": layout["layout"]},
            "signals": signals, "suggested": _suggestion(roles, "; ".join(reasons) or "no signal")}


def build_units(discovery):
    units = []
    for page in discovery.get("pages") or []:
        units.append(_pdf_unit(page))
    for index, layout in enumerate(discovery.get("layouts") or [], 1):
        units.append(_cad_unit(index, layout))
    return units


def _overlay_shapes(overlay):
    if not isinstance(overlay, (list, tuple)):
        return []
    shapes = []
    for item in overlay or []:
        if not isinstance(item, dict):
            raise ValueError("overlay entries must be objects with points or bbox")
        color = item.get("color") or "#e67e22"
        if item.get("points"):
            shapes.append(([tuple(point[:2]) for point in item["points"]], color))
        elif item.get("bbox"):
            x0, y0, x1, y1 = item["bbox"]
            shapes.append(([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], color))
    return shapes


def _visible_points(entries, bounds):
    x0, y0, x1, y1 = bounds
    return [entry for entry in entries if x0 <= entry[0] <= x1 and y0 <= entry[1] <= y1]


def _visible_texts(texts, bounds):
    return [entry for entry in _visible_points(texts, bounds)
            if entry[2] and not any(ord(char) > 127 for char in entry[2])]


def render_layout(drawing, layout_name, bounds=None, module_layer=None, overlay=None):
    """Render one CAD layout to PNG, cropping to bounds when given and overlaying optional shapes."""
    import io

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf import recover
    from ezdxf.colors import aci2rgb
    from matplotlib.collections import LineCollection

    overlay_shapes = _overlay_shapes(overlay)
    document, _ = recover.readfile(drawing)
    layout = document.layout(layout_name)
    segments = {}
    texts, inserts = [], []
    for entity in layout:
        kind = entity.dxftype()
        if kind == "LINE":
            a, b = entity.dxf.start, entity.dxf.end
            segments.setdefault(entity.dxf.layer, []).append([(a.x, a.y), (b.x, b.y)])
        elif kind == "LWPOLYLINE":
            points = [tuple(point)[:2] for point in entity.vertices_in_wcs()]
            if entity.closed and points:
                points.append(points[0])
            segments.setdefault(entity.dxf.layer, []).extend(
                [(points[i], points[i + 1]) for i in range(len(points) - 1)])
        elif kind == "INSERT":
            point = entity.dxf.insert
            inserts.append((point.x, point.y))
        elif kind in ("TEXT", "MTEXT"):
            point = entity.dxf.insert
            texts.append((point.x, point.y, entity.plain_text().strip()))
    if bounds is None:
        points = [point for layer in segments.values() for segment in layer for point in segment]
        if overlay_shapes:
            points = [*points, *[point for shape, _ in overlay_shapes for point in shape]]
        if not points:
            points = [(0.0, 0.0), (1.0, 1.0)]
        xs, ys = [point[0] for point in points], [point[1] for point in points]
        pad = max(max(xs) - min(xs), max(ys) - min(ys)) * .03 or 1
        bounds = [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]
    x0, y0, x1, y1 = bounds
    figure, axes = plt.subplots(figsize=(12, 8), dpi=110)
    axes.set_xlim(x0, x1)
    axes.set_ylim(y0, y1)
    axes.set_aspect("equal")
    axes.axis("off")
    for layer, layer_segments in segments.items():
        visible = [segment for segment in layer_segments
                   if not (max(point[0] for point in segment) < x0 or min(point[0] for point in segment) > x1
                           or max(point[1] for point in segment) < y0 or min(point[1] for point in segment) > y1)]
        if not visible:
            continue
        if layer == module_layer:
            color = "#9aa0a6"
        elif layer in document.layers:
            aci = document.layers.get(layer).color
            rgb = aci2rgb(aci) if aci not in (7, 256) else (0, 0, 0)
            color = tuple(value / 255 for value in rgb)
        else:
            color = (0, 0, 0)
        axes.add_collection(LineCollection(visible, colors=[color], linewidths=.35))
    for x, y, text in _visible_texts(texts, bounds)[:200]:
        axes.text(x, y, text[:40], fontsize=3, color="black")
    for x, y in _visible_points(inserts, bounds)[:500]:
        axes.plot([x], [y], marker=".", markersize=1, color="#c0392b")
    for shape, color in overlay_shapes:
        if (max(point[0] for point in shape) < x0 or min(point[0] for point in shape) > x1
                or max(point[1] for point in shape) < y0 or min(point[1] for point in shape) > y1):
            continue
        axes.add_collection(LineCollection([shape], colors=[color], linewidths=1.0))
    buffer = io.BytesIO()
    figure.savefig(buffer, format="png", bbox_inches="tight", pad_inches=.05)
    plt.close(figure)
    return buffer.getvalue(), {"layout": layout_name, "bounds": [round(value, 2) for value in bounds],
                               "layers": len(segments), "overlays": len(overlay_shapes)}


def classify_units(directory, decisions):
    ledger = read_json(directory / "units.json")
    units = {unit["unit_id"]: unit for unit in ledger["units"]}
    stored = ledger.setdefault("decisions", {})
    for unit_id, item in decisions.items():
        if unit_id not in units:
            raise ValueError(f"Unknown unit_id {unit_id!r}")
        if not isinstance(item, dict):
            raise ValueError(f"Decision for {unit_id} must be an object")
        previous = stored.get(unit_id) or {}
        roles = item.get("roles", previous.get("roles") or [])
        unknown = [role for role in roles if role not in ROLES]
        if unknown:
            raise ValueError(f"Unknown roles for {unit_id}: {unknown}; use {list(ROLES)}")
        decision = item.get("decision", previous.get("decision"))
        if decision not in DECISIONS:
            raise ValueError(f"Decision for {unit_id} must be one of {list(DECISIONS)}")
        duplicate_of = item.get("duplicate_of", previous.get("duplicate_of"))
        if duplicate_of and (duplicate_of not in units or duplicate_of == unit_id):
            raise ValueError(f"duplicate_of for {unit_id} must name another unit")
        parameters = item.get("parameters", previous.get("parameters"))
        if parameters is not None and not isinstance(parameters, str):
            raise ValueError(f"parameters for {unit_id} must be a parameter-group name")
        access = item.get("access", previous.get("access"))
        if access is not None and (not isinstance(access, dict) or "access" not in roles):
            raise ValueError(f"access for {unit_id} must be an object on a unit with role=access")
        labels = item.get("labels", previous.get("labels"))
        if labels is not None:
            _validate_labels(labels, roles, unit_id)
        regions = _merge_regions(previous.get("regions"), item.get("regions"), unit_id)
        if decision == "extract" and not regions and not set(roles).intersection(("wiring", "access")):
            raise ValueError(f"Unit {unit_id} needs an extraction role or regions.")
        reason = item.get("reason", previous.get("reason"))
        stored[unit_id] = {"roles": roles, "decision": decision, "viewed": _viewed(ledger, unit_id),
                           **({"duplicate_of": duplicate_of} if duplicate_of else {}),
                           **({"parameters": parameters} if parameters else {}),
                           **({"access": access} if access else {}),
                           **({"labels": labels} if labels else {}),
                           **({"regions": regions} if regions else {}),
                           **({"reason": reason} if reason else {})}
    _check_region_ids(stored, units)
    _check_duplicates(stored, units)
    ledger.pop("regions", None)
    write_json(directory / "units.json", ledger)
    counts = Counter()
    scan_review = []
    access_review = {}
    counters, registry = {}, set()
    selected = {"wiring": [], "access": []}
    duplicates = {}
    for unit in ledger["units"]:
        unit_id = unit["unit_id"]
        entry = stored.get(unit_id)
        if not _classified(entry):
            counts["pending"] += 1
            continue
        counts[entry["decision"]] += 1
        if entry.get("duplicate_of"):
            duplicates[unit_id] = entry["duplicate_of"]
            continue
        roles = set()
        for item in entry.get("regions") or _default_region_entries(entry):
            region = _plan_region(unit, entry, item, counters, registry)
            if region.get("duplicate_of"):
                duplicates[region["region_id"]] = region["duplicate_of"]
            elif _pending_region(region):
                roles.add(region["role"])
                if region["role"] == "access" and "page" in region and (error := access_spec_error(region)):
                    access_review[region["region_id"]] = error
        for role in roles:
            selected[role].append(unit_id)
        if "wiring" in roles and scan_without_outlines(unit):
            scan_review.append(unit_id)
    return {"units": len(ledger["units"]), "decisions": len(stored),
            "regions": sum(len(value.get("regions") or []) for value in stored.values()),
            "wiring_units": selected["wiring"], "access_units": selected["access"], "duplicate_of": duplicates,
            **({"access_review": access_review} if access_review else {}),
            **({"scan_review": scan_review} if scan_review else {}),
            "pending": counts["pending"], **{role: counts[role] for role in DECISIONS}}


def _normalize_region(unit_id, entry):
    if not isinstance(entry, dict):
        raise ValueError(f"unit {unit_id}: each region must be an object")
    role = entry.get("role")
    if role not in ROLES:
        raise ValueError(f"unit {unit_id}: region role {role!r} must be one of {list(ROLES)}")
    region_id = entry.get("region_id")
    if region_id is not None and not _safe_region_id(region_id):
        raise ValueError(f"unit {unit_id}: unsafe region_id {region_id!r}")
    label = f"unit {unit_id} region {region_id}" if region_id else f"unit {unit_id} {role} region"
    value = {"region_id": region_id, "role": role}
    bounds = _bounds(entry.get("bounds"), label)
    if bounds is not None:
        value["bounds"] = bounds
    if entry.get("parameters") is not None:
        if not isinstance(entry["parameters"], str):
            raise ValueError(f"{label}: parameters must be a parameter-group name")
        value["parameters"] = entry["parameters"]
    if entry.get("access") is not None:
        if not isinstance(entry["access"], dict) or role != "access":
            raise ValueError(f"{label}: access must be an object on an access region")
        value["access"] = entry["access"]
    if entry.get("labels") is not None:
        _validate_labels(entry["labels"], (role,), label)
        value["labels"] = entry["labels"]
    if entry.get("physical_id") is not None:
        if not isinstance(entry["physical_id"], str):
            raise ValueError(f"{label}: physical_id must be a string")
        value["physical_id"] = entry["physical_id"]
    if entry.get("transform") is not None:
        value["transform"] = _transform(entry["transform"], label)
    if entry.get("mode") is not None:
        if not isinstance(entry["mode"], str):
            raise ValueError(f"{label}: mode must be a string")
        value["mode"] = entry["mode"]
    if entry.get("duplicate_of") is not None:
        target = entry["duplicate_of"]
        if not isinstance(target, str) or target in (region_id, unit_id):
            raise ValueError(f"{label}: duplicate_of must name another unit or region")
        value["duplicate_of"] = target
    return value


def _merge_regions(existing, submitted, unit_id):
    if submitted is None:
        return list(existing or [])
    merged = list(existing or [])
    index = {region["region_id"]: position for position, region in enumerate(merged) if region.get("region_id")}
    for entry in submitted:
        if isinstance(entry, dict) and entry.get("remove"):
            region_id = entry.get("region_id")
            if not region_id or region_id not in index:
                raise ValueError(f"unit {unit_id}: remove needs an existing region_id")
            del merged[index[region_id]]
            index = {region["region_id"]: position for position, region in enumerate(merged)
                     if region.get("region_id")}
            continue
        region_id = entry.get("region_id") if isinstance(entry, dict) else None
        if region_id in index:
            previous = merged[index[region_id]]
            merged[index[region_id]] = _normalize_region(unit_id, {**previous, **entry})
        else:
            region = _normalize_region(unit_id, entry)
            region_id = region_id or _next_region_id(unit_id, index)
            region["region_id"] = region_id
            index[region_id] = len(merged)
            merged.append(region)
    return merged


def _check_region_ids(decisions, units):
    seen = {}
    for unit_id, value in decisions.items():
        for region in value.get("regions") or []:
            region_id = region.get("region_id")
            if region_id is None:
                continue
            if region_id in units:
                raise ValueError(f"region_id {region_id!r} collides with a unit_id")
            if region_id in seen:
                raise ValueError(f"region_id {region_id!r} is used by {seen[region_id]} and {unit_id}")
            seen[region_id] = unit_id


def _check_duplicates(decisions, units):
    edges = {}
    for unit_id, value in decisions.items():
        edges[unit_id] = value.get("duplicate_of")
        for region in value.get("regions") or []:
            if region.get("region_id"):
                edges[region["region_id"]] = region.get("duplicate_of")
    known = set(units) | set(edges)
    for node, target in edges.items():
        if target is not None and (target not in known or target == node):
            raise ValueError(f"duplicate_of {target!r} for {node!r} must name another unit or region")
    for start in edges:
        seen = set()
        node = start
        while node in edges:
            if node in seen:
                raise ValueError(f"duplicate_of cycle at {node!r}")
            seen.add(node)
            node = edges[node]


def _default_region_entries(decision):
    roles = decision.get("roles") or []
    return [{"role": role} for role in ("wiring", "access") if role in roles]


def _stored_regions(unit_id, decision, used):
    entries = decision.setdefault("regions", _default_region_entries(decision))
    for index, entry in enumerate(entries, 1):
        entry.setdefault("region_id", _region_id_default(unit_id, index))
        used.add(entry["region_id"])
    return entries


def _scope_targets(entry):
    if not isinstance(entry, dict):
        raise ValueError("each scope region must be an object")
    common = {}
    for key in ("parameters", "access", "labels", "physical_id", "source_id", "region_id", "decision", "duplicate_of",
                "transform", "mode"):
        if entry.get(key) is not None:
            common[key] = entry[key]
    common["role"] = entry.get("role") or ("access" if entry.get("access") else "wiring")
    common.setdefault("decision", "extract")
    bounds = entry.get("bounds_pt") or entry.get("bounds")
    if entry.get("pages"):
        return [{**common, "page": page, "bounds": bounds} for page in entry["pages"]]
    if entry.get("page") is not None:
        return [{**common, "page": entry["page"], "bounds": bounds}]
    if entry.get("layout") is not None:
        return [{**common, "layout": entry["layout"], "bounds": bounds}]
    raise ValueError("each scope region needs pages, page or layout")


def _find_unit(units, page=None, layout=None, source_id=None):
    if page is None and layout is None:
        return None
    for unit in units:
        reference = unit.get("source_ref") or {}
        if reference.get("source_id", "main") != (source_id or "main"):
            continue
        if page is not None and reference.get("page") == page:
            return unit
        if layout is not None and reference.get("layout") == layout:
            return unit
    return None


def _plan_region(unit, decision, entry, counters, registry):
    unit_id = unit["unit_id"]
    source_ref = unit.get("source_ref") or {}
    role = entry.get("role")
    if role is None:
        roles = (decision or {}).get("roles") or ["wiring"]
        role = "wiring" if "wiring" in roles else roles[0]
    if role not in ROLES:
        raise ValueError(f"unit {unit_id}: region role {role!r} must be one of {list(ROLES)}")
    counters[unit_id] = counters.get(unit_id, 0) + 1
    region_id = entry.get("region_id") or _region_id_default(unit_id, counters[unit_id])
    if not _safe_region_id(region_id):
        raise ValueError(f"unsafe region_id {region_id!r} for unit {unit_id}")
    if region_id in registry:
        raise ValueError(f"region_id {region_id!r} is used more than once")
    registry.add(region_id)
    region = {"region_id": region_id, "unit_id": unit_id, "source_id": source_ref.get("source_id", "main"),
              "role": role, "decision": decision["decision"]}
    if "page" in source_ref:
        region["page"] = source_ref["page"]
    if "layout" in source_ref:
        region["layout"] = source_ref["layout"]
    bounds = entry.get("bounds")
    if bounds is None:
        bounds = (unit.get("signals") or {}).get("bounds")
    region["bounds"] = _bounds(bounds, f"unit {unit_id} region {region_id}")
    fields = ("parameters", "labels", "physical_id", "transform", "mode") if role == "wiring" else ("access",)
    for key in (*fields, "duplicate_of", "reason"):
        value = entry.get(key)
        if value is None and decision:
            value = decision.get(key)
        if value is not None:
            region[key] = value
    return region


def _pending_region(region):
    if region.get("duplicate_of"):
        return False
    if region["role"] == "wiring":
        return region.get("decision") == "extract"
    if region["role"] == "access":
        return region.get("decision") in ("extract", "reference")
    return False


def access_spec_error(region):
    try:
        region_spec({"access": {}, **region})
    except ValueError as error:
        return str(error)


def parameter_group_name(region, config):
    presets = config.get("parameters", {})
    name = (region.get("parameters") or config.get("unit_parameters", {}).get(region["unit_id"])
            or config.get("by_role", {}).get("wiring"))
    if name and name not in presets:
        raise ValueError(f"Unknown parameters group {name!r} for {region['region_id']}. "
                         f"Define config.parameters.{name} or remove the selector for automatic measurement.")
    return next(iter(presets)) if name is None and len(presets) == 1 and not config.get("unit_parameters") else name


def scan_without_outlines(unit):
    signals = unit["signals"]
    return signals.get("raster_fraction") == 1 and not signals["module_like"]


def plan_regions(directory, config):
    """Normalize scope regions, unit bounds and access tables into the ledger; return (regions, pending, duplicates)."""
    ledger = read_json(directory / "units.json")
    units = ledger.get("units") or []
    decisions = ledger.get("decisions") or {}
    config = dict(config or {})
    scope_regions = list((config.get("scope") or {}).get("regions") or [])
    unit_bounds = config.get("unit_bounds") or {}
    access_tables = list((config.get("calibration") or {}).get("access_tables") or [])

    _apply_scope_regions(decisions, units, scope_regions)
    _apply_unit_bounds(decisions, unit_bounds)
    _apply_access_tables(decisions, units, access_tables)
    _check_region_ids(decisions, {unit["unit_id"] for unit in units})
    _check_duplicates(decisions, {unit["unit_id"] for unit in units})

    regions, pending, duplicates = [], [], []
    counters, registry = {}, set()

    for unit in units:
        unit_id = unit["unit_id"]
        decision = decisions.get(unit_id)
        if not _classified(decision):
            pending.append(unit_id)
            continue
        if decision.get("duplicate_of"):
            duplicates.append(unit_id)
            continue
        for entry in decision.get("regions") or _default_region_entries(decision):
            region = _plan_region(unit, decision, entry, counters, registry)
            if region.get("duplicate_of"):
                duplicates.append(region["region_id"])
            if not _pending_region(region):
                continue
            if region["role"] == "wiring" and config.get("mode") != "manual_pdf":
                name = parameter_group_name(region, config)
                if name:
                    region["parameters"] = name
                if (scan_without_outlines(unit) and region["bounds"] == unit["signals"]["bounds"]
                        and not (name and config["parameters"][name].get("raster_wiring"))):
                    if unit_id not in pending:
                        pending.append(unit_id)
                    continue
            regions.append(region)

    ledger["decisions"] = decisions
    ledger["regions"] = regions
    write_json(directory / "units.json", ledger)
    return regions, pending, duplicates


def _region_ids(decisions):
    return {region["region_id"] for decision in decisions.values()
            for region in decision.get("regions") or [] if region.get("region_id")}


def _next_region_id(unit_id, used):
    index = 1
    while f"{unit_id}-R{index}" in used:
        index += 1
    return f"{unit_id}-R{index}"


def _apply_scope_regions(decisions, units, scope_regions):
    used = _region_ids(decisions)
    positions = {}
    for entry in scope_regions:
        for target in _scope_targets(entry):
            unit = _find_unit(units, target.get("page"), target.get("layout"), target.get("source_id"))
            if unit is None:
                raise ValueError(f"scope region names an unknown page or layout: {target}")
            unit_id = unit["unit_id"]
            decided = decisions.setdefault(unit_id, {})
            roles = list(decided.get("roles") or [])
            stored = _stored_regions(unit_id, decided, used)
            if target["role"] not in roles:
                roles.append(target["role"])
            decided["roles"] = roles
            if target["decision"] not in DECISIONS:
                raise ValueError(f"Unknown decision for {unit_id}")
            decided.setdefault("decision", target["decision"])
            positions[unit_id] = positions.get(unit_id, 0) + 1
            region_id = target.get("region_id") or _region_id_default(unit_id, positions[unit_id])
            if not _safe_region_id(region_id):
                raise ValueError(f"unit {unit_id}: unsafe region_id {region_id!r}")
            existing = next((region for region in stored if region.get("region_id") == region_id), None)
            if existing and existing["role"] != target["role"] and "region_id" not in target:
                region_id = _next_region_id(unit_id, used)
                existing = None
            if existing is None and region_id in used:
                raise ValueError(f"region_id {region_id!r} is used more than once")
            used.add(region_id)
            value = _normalize_region(unit_id, target)
            value["region_id"] = region_id
            if existing is not None:
                existing.update(value)
            else:
                stored.append(value)


def _apply_unit_bounds(decisions, unit_bounds):
    used = _region_ids(decisions)
    for unit_id, value in unit_bounds.items():
        decision = decisions.get(unit_id)
        if decision is None:
            continue
        bounds = _bounds(value, f"unit_bounds {unit_id}")
        roles = list(decision.get("roles") or [])
        if "wiring" not in roles:
            roles.append("wiring")
        decision["roles"] = roles
        stored = _stored_regions(unit_id, decision, used)
        existing = next((region for region in stored if region.get("role") == "wiring"), None)
        if existing is not None:
            existing["bounds"] = bounds
            continue
        region_id = _next_region_id(unit_id, used)
        used.add(region_id)
        stored.append({"region_id": region_id, "role": "wiring", "bounds": bounds})


def _apply_access_tables(decisions, units, access_tables):
    used = _region_ids(decisions)
    for spec in access_tables:
        wanted = {key: item for key, item in spec.items()
                  if key not in ("page", "layout", "source_id", "region_id")}
        unit = _find_unit(units, spec.get("page"), spec.get("layout"), spec.get("source_id"))
        if unit is None:
            raise ValueError(f"Access table names an unknown page or layout: {spec}")
        unit_id = unit["unit_id"]
        decided = decisions.setdefault(unit_id, {"decision": "reference"})
        stored = _stored_regions(unit_id, decided, used)
        roles = list(decided.get("roles") or [])
        if "access" not in roles:
            roles.append("access")
        decided["roles"] = roles
        region_id = spec.get("region_id")
        matches = [entry for entry in stored if entry["role"] == "access"
                   and (not region_id or entry["region_id"] == region_id)]
        if len(matches) > 1:
            raise ValueError(f"Select an access region_id for {unit_id}.")
        if matches:
            matches[0]["access"] = {**(matches[0].get("access") or decided.get("access") or {}), **wanted}
            continue
        region_id = region_id or _next_region_id(unit_id, used)
        used.add(region_id)
        stored.append({"region_id": region_id, "role": "access", "access": wanted})
