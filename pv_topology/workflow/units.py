"""Unit ledger for PDF pages and CAD layouts, plus agent triage decisions."""
from typing import Any

import json
import re
from collections import Counter
from copy import deepcopy
from functools import lru_cache
from math import isfinite
from pathlib import Path

from pv_topology.workspace.freeze import require_unfrozen
from pv_topology.workspace.io import read_json, write_json_atomic as write_json
from pv_topology.extract.access import merge_access_tiles
from pv_topology.extract.discovery import module_size_like
from pv_topology.contracts.geometry import clamp_bbox, same_bbox
from pv_topology.extract.access.region import access_spec_error as access_spec_error
from pv_topology.extract.sources import _dxf_document_cached, load_dxf_document
from pv_topology.contracts.units import UNIT_DECISIONS as DECISIONS, UNIT_ROLES as ROLES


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


def _view_priority(roles):
    for index, role in enumerate(("wiring", "access", "system")):
        if role in roles:
            return index
    return 3


def _suggestion(roles, reason):
    return {"roles": roles, "priority": _view_priority(roles), "reason": reason}


def _resolved_unit_id(ledger, unit_id):
    unit_ids = {unit.get("unit_id") for unit in ledger.get("units") or [] if isinstance(unit, dict)}
    if isinstance(unit_id, str) and unit_id in unit_ids:
        return unit_id
    if isinstance(unit_id, str):
        try:
            decoded = json.loads(unit_id)
        except (TypeError, ValueError):
            decoded = None
        if isinstance(decoded, str) and decoded in unit_ids:
            return decoded
    return unit_id


def view_matches_unit(ledger, view, unit_id):
    if not isinstance(view, dict):
        return False
    recorded = view.get("unit_id")
    if _resolved_unit_id(ledger, recorded) != unit_id:
        return False
    if recorded == unit_id:
        return True
    source = view.get("source_ref")
    return isinstance(source, dict) and source.get("unit_id") == unit_id


def _viewed(ledger, unit_id):
    return any(view_matches_unit(ledger, view, unit_id)
               and view.get("full") is True and view.get("overlay") is False
               for view in ledger.get("views") or [])


def _heading_reviewed(ledger, unit_id, decision):
    bbox = ledger.get("questions", {}).get(unit_id, {}).get("bbox")
    if (not bbox or decision["decision"] != "extract" or decision["roles"] != ["wiring"]
            or decision.get("duplicate_of") or decision.get("regions") or decision.get("labels")):
        return False
    return any(view_matches_unit(ledger, view, unit_id) and view["overlay"] is False
               and not view.get("overview") and same_bbox(clamp_bbox(bbox, view["source_ref"]["bbox"]), bbox)
               for view in ledger.get("views", []))


def _evidenced(decision):
    reason = (decision or {}).get("reason")
    return isinstance(reason, str) and bool(reason.strip())


def _classified(ledger, unit_id, decision):
    return _pending_cause(ledger, unit_id, decision) is None


PENDING_ACTIONS = {
    "heading_review": "view the assigned bbox at scale >= 1 to retain wiring, or view the full unit for other decisions",
    "unclassified": "view the whole page or layout, then classify_units with roles and reason",
    "unviewed": "view the whole page or layout, then classify_units with roles and reason",
    "stale_view": "this page was viewed after its decision was saved; re-send classify_units for these ids",
    "overview_only": "inspect the array or linework at scale >= 1 on the original page or a detailed crop",
    "missing_reason": "add a visible-purpose reason to the saved decision in classify_units",
    "view_missing": "view the whole page or layout again, then classify_units",
    "scan_without_outlines": ("give this wiring region a parameters group with raster_wiring, "
                              "or trim bounds to the outlined array"),
}


def _pending_cause(ledger, unit_id, decision):
    """The real condition blocking an effective classification, or None when the unit is classified."""
    if not decision:
        return "unclassified"
    if not _evidenced(decision):
        return "missing_reason"
    if decision.get("origin") == "automatic":
        return None
    if decision.get("origin") == "heading_review" and _heading_reviewed(ledger, unit_id, decision):
        return None
    if decision.get("viewed") is not True:
        return "stale_view" if _viewed(ledger, unit_id) else "unviewed"
    if not _viewed(ledger, unit_id):
        return "view_missing"
    if not any(view_matches_unit(ledger, view, unit_id) and view.get("overlay") is False
               and not view.get("overview") for view in ledger["views"]):
        unit = next(u for u in ledger["units"] if u["unit_id"] == unit_id)
        signals = unit["signals"]
        if signals.get("array_like") or signals.get("linework") or signals.get("module_layer"):
            return "overview_only"
    return None


def pending_review(ledger, pending):
    """Group pending unit ids by the real blocking condition, each with the action that clears it."""
    decisions = ledger.get("decisions") or {}
    groups: dict[Any, Any] = {}
    for unit_id in pending:
        cause = _pending_cause(ledger, unit_id, decisions.get(unit_id)) or "scan_without_outlines"
        if cause in {"unclassified", "unviewed"} and ledger.get("questions", {}).get(unit_id, {}).get("bbox"):
            cause = "heading_review"
        groups.setdefault(cause, []).append(unit_id)
    return {cause: {"ids": ids, "action": PENDING_ACTIONS[cause]} for cause, ids in groups.items()}


def _write_ledger(directory, ledger):
    require_unfrozen(directory)
    write_json(directory / "units.json", ledger)


def record_view(directory, unit_id, source_ref, full, overlay, *, overview=False):
    ledger = read_json(directory / "units.json")
    views = ledger.setdefault("views", [])
    view = {"unit_id": _resolved_unit_id(ledger, unit_id), "source_ref": source_ref,
            "full": full, "overlay": overlay}
    if overview:
        view["overview"] = True
    if view not in views:
        views.append(view)
    _write_ledger(directory, ledger)


def _pdf_unit(page):
    clusters = page.get("outline_clusters") or page.get("outline_signatures") or []
    arrays = [item for item in clusters if module_size_like(item.get("size_pt") or [])]
    array = max(arrays, key=lambda item: item.get("count", 0), default=None)
    module_like = sum(item.get("count", 0) for item in clusters)
    array_like = array.get("count", 0) if array else 0
    linework = sum(item.get("count", 0) for item in page.get("linework_signatures") or [])
    headings = page.get("access_headings") or []
    access_titles = page.get("access_title_hints") or []
    directory = page.get("directory_page", False)
    mppt = page.get("mppt_port_mentions", 0)
    system = page.get("system_tokens", 0)
    titles = page.get("topology_title_hints") or []
    words = page.get("word_count", 0)
    raster = page.get("raster_coverage_fraction", 0)
    strokes = page.get("stroke_paths", 0)
    roles, reasons = [], []
    access_parts = []
    if len(headings) >= 2 or (headings and mppt >= 2):
        access_parts.append(f"{max(len(headings), mppt)} access heading/MPPT hints")
    if access_titles and not directory:
        access_parts.append(f"{len(access_titles)} access title hints")
    if access_parts:
        roles.append("access")
        reasons.append(", ".join(access_parts))
    wiring = page.get("wiring_candidate")
    if wiring is None:
        wiring = ((array_like >= 20 and raster < .45) or (titles and array_like >= 8)
                  or (array_like >= 8 and linework >= 50 and page.get("string_label_count", 0) >= 2))
    if wiring:
        roles.insert(0, "wiring")
        if page.get("raster_candidate"):
            evidence = page["raster_candidate"]["raster_evidence"]
            reasons.insert(0, f'{evidence["traced"]}/{evidence["rows"]} scanned rows traced to MPPT brackets')
        else:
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
    signals = {"bounds": page.get("bounds_pt"), "rotation_deg": page.get("rotation", 0), "module_like": module_like, "array_like": array_like,
               "linework": linework, "stroke_paths": strokes, "label_count": page.get("string_label_count"),
               "access_headings": len(headings), "mppt_tokens": mppt, "system_tokens": page.get("system_tokens"),
               "word_count": words, "raster_fraction": raster, "title_hints": titles,
               **{key: page[key] for key in ("wiring_primary", "directory_page", "reference_title_hints",
                                            "access_title_hints", "heading_bounds", "vector_title",
                                            "string_legend", "raster_candidate") if page.get(key)},
               **({"wiring_review": True} if page.get("wiring_review") else {}),
               "visual_hash": page.get("visual_hash")}
    return {"unit_id": f"P{page['page']}", "kind": "page", "source_ref": {"page": page["page"]},
            "signals": signals, "suggested": _suggestion(roles, "; ".join(reasons) or "no signal")}


def _cad_unit(index, layout):
    frames = layout.get("frame_candidates") or []
    access_tables = layout.get("access_table_candidates") or []
    access_layers = layout.get("access_layer_candidates") or {}
    if not access_layers.get("access_text_layer_candidates"):
        access_layers = {}
    insert_blocks = [
        {"layer": item.get("layer"), "block": item.get("block"), "count": item.get("count")}
        for item in layout.get("insert_candidates") or []
    ]
    frame_sizes = {(item["layer"], *item["size"]) for item in frames if item.get("size")}
    outlines = layout.get("outline_candidates") or []
    outlines = [item for item in outlines
                if (item["layer"], item.get("short"), item.get("long")) not in frame_sizes]
    peak = max((item.get("count", 0) for item in outlines), default=0)
    outlines = [item for item in outlines if item.get("count", 0) >= max(1, peak * .5)]
    by_layer: Counter[Any] = Counter()
    for item in outlines:
        by_layer[item["layer"]] += item.get("count", 0)
    module_layer, module_like = (by_layer.most_common(1)[0] if by_layer else (None, 0))
    wires = sum(item.get("count", 0) for item in layout.get("wire_candidates") or [])
    labels = len(layout.get("string_anchors") or [])
    roles_by_text: Counter[Any] = Counter()
    for item in layout.get("text_candidates") or []:
        roles_by_text[item["role"]] += item.get("count", 0)
    headings = roles_by_text.get("access_header", 0)
    mppt = roles_by_text.get("mppt", 0)
    roles, reasons = [], []
    if headings >= 2 or (headings and mppt >= 2):
        roles.append("access")
        reasons.append(f"{headings} access headings / {mppt} MPPT tokens")
    if layout.get("wiring_frames") or (module_like >= 1 and wires >= 1 and labels >= 1) or module_like >= 50:
        roles.insert(0, "wiring")
        reasons.insert(0, f"{module_like} module outlines, {wires} wires, {labels} labels")
    if not roles:
        if mppt >= 2:
            roles.append("system")
            reasons.append(f"{mppt} MPPT tokens")
        elif wires or module_like:
            roles.append("drawing")
            reasons.append("CAD geometry without string labels")
    signals = {"bounds": layout.get("sheet_bounds"), "module_like": module_like, "array_like": module_like,
               **({"empty_sheet": True} if layout.get("empty_sheet") else {}),
               **({"paper_view": layout["paper_view"]} if layout.get("paper_view") else {}),
               **({"repeated_arrays": layout["repeated_arrays"]} if layout.get("repeated_arrays") else {}),
               **({"wiring_frames": layout["wiring_frames"]} if layout.get("wiring_frames") else {}),
               **({"wiring_review": True} if layout.get("wiring_review") else {}),
               "linework": wires, "label_count": labels, "access_headings": headings,
               "mppt_tokens": mppt, "module_layer": module_layer, "visual_hash": layout.get("visual_hash"),
               "system_tokens": layout.get("system_tokens"), "insert_blocks": insert_blocks,
               **({"access_layer_candidates": access_layers} if access_layers else {}),
               **({"access_table_candidates": access_tables[:20],
                   "access_table_candidate_count": len(access_tables),
                   **({"access_table_candidates_truncated": True} if len(access_tables) > 20 else {})}
                  if access_tables else {}),
               **({"access_table_candidate_errors": layout["access_table_candidate_errors"]}
                  if layout.get("access_table_candidate_errors") else {}),
               "frame_candidates": frames}
    return {"unit_id": f"L{index}", "kind": "layout", "source_ref": {"layout": layout["layout"]},
            "signals": signals, "suggested": _suggestion(roles, "; ".join(reasons) or "no signal")}


def build_units(discovery):
    units = []
    for page in discovery.get("pages") or []:
        units.append(_pdf_unit(page))
    for index, layout in enumerate(discovery.get("layouts") or [], 1):
        unit = _cad_unit(index, layout)
        unit["signals"]["drawing_unit"] = {1: "in", 2: "ft", 4: "mm", 5: "cm", 6: "m"}.get(
            discovery.get("insunits_code"), "drawing_unit")
        units.append(unit)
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
    return [entry for entry in _visible_points(texts, bounds) if entry[2]]


def _read_last_drawing(path, mtime_ns=None, size=None):
    document, _ = load_dxf_document(path)
    return document


setattr(_read_last_drawing, "cache_clear", _dxf_document_cached.cache_clear)
setattr(_read_last_drawing, "cache_info", _dxf_document_cached.cache_info)


def _drawing_document(drawing):
    return load_dxf_document(drawing)[0]


@lru_cache(maxsize=1)
def _cjk_font():
    from matplotlib.font_manager import FontProperties, findSystemFonts

    names = ("notosanscjk-regular", "sourcehansanssc", "notosanssc", "wqy-zenhei", "simhei")
    for font_path in findSystemFonts():
        name = Path(font_path).name.lower()
        if any(token in name for token in names):
            return FontProperties(fname=font_path)
    return None


def _viewport_rect(viewport):
    center = viewport.dxf.center
    width, height = viewport.dxf.width, viewport.dxf.height
    return (center.x - width / 2, center.y - height / 2,
            center.x + width / 2, center.y + height / 2)


def _printable_viewports(layout):
    return [item for item in layout.query("VIEWPORT")
            if item.dxf.get("id", 0) != 1 and item.dxf.status >= 0 and item.is_top_view
            and item.dxf.width > 0 and item.dxf.height > 0 and item.get_scale() > 0]


def _intersects(points, bounds):
    x0, y0, x1, y1 = bounds
    xs, ys = [point[0] for point in points], [point[1] for point in points]
    return not (max(xs) < x0 or min(xs) > x1 or max(ys) < y0 or min(ys) > y1)


def _transformed(matrix, point):
    value = matrix.transform((point[0], point[1], 0))
    return value[0], value[1]


def _geometry_points(entity):
    kind = entity.dxftype()
    if kind == "LINE":
        return [entity.dxf.start, entity.dxf.end]
    if kind == "LWPOLYLINE":
        points = list(entity.vertices_in_wcs())
        if entity.closed and points:
            points.append(points[0])
        return points
    if kind == "CIRCLE":
        points = list(entity.vertices(range(0, 360, 10)))
        if points:
            points.append(points[0])
        return points
    return None


def _add_geometry(entity, segments, clip=None, matrix=None, inherited_layer=None):
    points = _geometry_points(entity)
    if not points:
        return False
    layer = entity.dxf.layer
    if layer == "0" and inherited_layer:
        layer = inherited_layer
    if matrix:
        points = [_transformed(matrix, point) for point in points]
    else:
        points = [tuple(point)[:2] for point in points]
    if len(points) < 2 or (clip is not None and not _intersects(points, clip)):
        return False
    segments.setdefault((layer, clip), []).extend(
        [(points[index], points[index + 1]) for index in range(len(points) - 1)])
    return True


def _block_geometry_bounds(block):
    points: list[Any] = []
    for entity in block:
        points.extend(_geometry_points(entity) or ())
    if not points:
        return None
    return (min(point.x for point in points), min(point.y for point in points),
            max(point.x for point in points), max(point.y for point in points))


def _insert_intersects_bounds(insert, clip, matrix, block_bounds):
    name = insert.dxf.name
    if name not in block_bounds:
        block = insert.block()
        block_bounds[name] = None if block is None else _block_geometry_bounds(block)
    bounds = block_bounds[name]
    if bounds is None:
        return False
    block_matrix = insert.matrix44()
    x0, y0, x1, y1 = bounds
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1)]
    points = []
    for x, y in corners:
        world = block_matrix.transform((x, y, 0))
        point = (world[0], world[1])
        points.append(_transformed(matrix, point) if matrix is not None else point)
    return _intersects(points, clip)


def render_layout(drawing, layout_name, bounds=None, module_layer=None, overlay=None, *, inventory_bounds=False):
    """Render one CAD layout to PNG, cropping to bounds when given and overlaying optional shapes."""
    import io

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf.colors import aci2rgb
    from matplotlib.collections import LineCollection

    overlay_shapes = _overlay_shapes(overlay)
    document = _drawing_document(drawing)
    layout = document.layout(layout_name)
    if bounds is None and inventory_bounds:
        from .fact_inventory import layout_bounds

        bounds = layout_bounds(layout)
    cropped = bounds is not None
    segments: dict[Any, Any] = {}
    texts, inserts, block_refs = [], [], []
    for entity in layout:
        kind = entity.dxftype()
        if kind == "INSERT":
            point = entity.dxf.insert
            inserts.append((point.x, point.y))
            block_refs.append(entity)
        elif kind in ("TEXT", "MTEXT"):
            point = entity.dxf.insert
            texts.append((point.x, point.y, entity.plain_text().strip(), entity))
        else:
            _add_geometry(entity, segments)
    block_bounds: dict[Any, Any] = {}
    if bounds is None:
        visible_blocks = [] if segments else block_refs
    else:
        visible_blocks = [block_ref for block_ref in block_refs
                          if _insert_intersects_bounds(block_ref, bounds, None, block_bounds)]
    blocks_expanded = len(visible_blocks)
    for block_ref in visible_blocks:
        for child in block_ref.virtual_entities():
            _add_geometry(child, segments, inherited_layer=block_ref.dxf.layer)
    viewports = _printable_viewports(layout)
    modelspace = list(document.modelspace())
    for viewport in viewports:
        clip = _viewport_rect(viewport)
        matrix = viewport.get_transformation_matrix()
        model_blocks = []
        for entity in modelspace:
            kind = entity.dxftype()
            if kind == "INSERT":
                point = _transformed(matrix, entity.dxf.insert)
                if (_intersects([point], clip)
                        or _insert_intersects_bounds(entity, clip, matrix, block_bounds)):
                    inserts.append(point)
                    model_blocks.append(entity)
            elif kind in ("TEXT", "MTEXT"):
                point = _transformed(matrix, entity.dxf.insert)
                if _intersects([point], clip):
                    texts.append((point[0], point[1], entity.plain_text().strip(), None))
            else:
                _add_geometry(entity, segments, clip, matrix)
        blocks_expanded += len(model_blocks)
        for block_ref in model_blocks:
            for child in block_ref.virtual_entities():
                _add_geometry(child, segments, clip, matrix, block_ref.dxf.layer)
    if bounds is None:
        points = [point for layer_segments in segments.values()
                  for segment in layer_segments for point in segment]
        if overlay_shapes:
            points = [*points, *[point for shape, _ in overlay_shapes for point in shape]]
        if not points:
            points = [(0.0, 0.0), (1.0, 1.0)]
        xs, ys = [point[0] for point in points], [point[1] for point in points]
        pad = max(max(xs) - min(xs), max(ys) - min(ys)) * .03 or 1
        bounds = [min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad]
    x0, y0, x1, y1 = bounds
    figure, axes = plt.subplots(figsize=(12, 8), dpi=110)
    try:
        axes.set_xlim(x0, x1)
        axes.set_ylim(y0, y1)
        axes.set_aspect("equal")
        axes.axis("off")
        figure.subplots_adjust(left=0, right=1, bottom=0, top=1)
        for (layer, clip), layer_segments in segments.items():
            visible = [segment for segment in layer_segments
                       if not (max(point[0] for point in segment) < x0 or min(point[0] for point in segment) > x1
                               or max(point[1] for point in segment) < y0 or min(point[1] for point in segment) > y1)]
            if not visible:
                continue
            if layer == module_layer:
                color: Any = "#9aa0a6"
            elif layer in document.layers:
                aci = document.layers.get(layer).color
                rgb = aci2rgb(aci) if aci not in (7, 256) else (0, 0, 0)
                color = tuple(value / 255 for value in rgb)
            else:
                color = (0, 0, 0)
            collection = LineCollection(visible, colors=[color], linewidths=.35)
            axes.add_collection(collection)
            if clip is not None:
                rectangle = plt.Rectangle((clip[0], clip[1]), clip[2] - clip[0], clip[3] - clip[1],
                                          facecolor="none", edgecolor="none")
                axes.add_patch(rectangle)
                collection.set_clip_path(rectangle)
        font = _cjk_font()
        font_size = min(8, max(3, 180 / max(x1 - x0, y1 - y0)))
        visible_texts = _visible_texts(texts, bounds)
        detail = {}
        if len(visible_texts) > 1:
            xs = [row[0] for row in visible_texts]
            ys = [row[1] for row in visible_texts]
            span = max(max(xs) - min(xs), max(ys) - min(ys))
            pixels_per_unit = figure.dpi * min(12 / (x1 - x0), 8 / (y1 - y0))
            if 0 < span * pixels_per_unit < 1:
                pad = span * .1
                detail["text_cluster_bbox"] = clamp_bbox(
                    [min(xs)-pad, min(ys)-pad, max(xs)+pad, max(ys)+pad], bounds,
                )
        rendered_texts = 0
        points_per_unit = 72 * min(12 / (x1 - x0), 8 / (y1 - y0))
        for x, y, text, entity in visible_texts:
            safe_text = text.encode("utf-8", "ignore").decode("utf-8").strip()
            if not safe_text:
                continue
            size = font_size
            ha, va = "left", "baseline"
            if cropped and entity is not None:
                if entity.dxftype() == "MTEXT":
                    height = entity.dxf.char_height
                    row, col = divmod(entity.dxf.attachment_point - 1, 3)
                    ha = ("left", "center", "right")[col]
                    va = ("top", "center", "bottom")[row]
                else:
                    height = entity.dxf.height
                size = max(font_size, min(14, points_per_unit * height * .8))
            axes.text(x, y, safe_text[:40], fontsize=size, ha=ha, va=va, color="black", fontproperties=font, clip_on=True)
            rendered_texts += 1
        visible_inserts = _visible_points(inserts, bounds)
        if visible_inserts:
            axes.plot([x for x, _ in visible_inserts], [y for _, y in visible_inserts],
                      linestyle="none", marker=".", markersize=1, color="#c0392b")
        for shape, color in overlay_shapes:
            if (max(point[0] for point in shape) < x0 or min(point[0] for point in shape) > x1
                    or max(point[1] for point in shape) < y0 or min(point[1] for point in shape) > y1):
                continue
            axes.add_collection(LineCollection([shape], colors=[color], linewidths=1.0))
        buffer = io.BytesIO()
        figure.savefig(buffer, format="png", bbox_inches="tight" if cropped else None, pad_inches=.02)
        data = buffer.getvalue()
    finally:
        plt.close(figure)
    return data, {"layout": layout_name, "bounds": list(bounds), **detail,
                  "layers": len({layer for layer, _ in segments}),
                  "viewports": len(viewports), "overlays": len(overlay_shapes),
                  "texts_visible": len(visible_texts), "texts_rendered": rendered_texts,
                  "texts_omitted": len(visible_texts) - rendered_texts,
                  "blocks_expanded": blocks_expanded}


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
        if previous.get("origin") == "automatic":
            if not _viewed(ledger, unit_id):
                if all(previous.get(key) == value for key, value in item.items() if key != "reason"):
                    continue
                raise ValueError(f"{unit_id}: view the whole original before changing automatic classification")
            if "roles" in item or "decision" in item:
                previous = {"decision": previous["decision"], "roles": previous["roles"]}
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
                           **({"access": merge_access_tiles(access)} if access else {}),
                           **({"labels": labels} if labels else {}),
                           **({"regions": regions} if regions else {}),
                           **({"reason": reason} if reason else {})}
        if not stored[unit_id]["viewed"] and _heading_reviewed(ledger, unit_id, stored[unit_id]):
            stored[unit_id]["origin"] = "heading_review"
    _check_region_ids(stored, units)
    _check_duplicates(stored, units)
    ledger.pop("regions", None)
    _write_ledger(directory, ledger)
    counts: Counter[Any] = Counter()
    pending_ids: list[Any] = []
    scan_review = []
    access_review = {}
    access_clue_units = set()
    counters: dict[Any, Any] = {}
    registry: set[Any] = set()
    selected: dict[str, list[Any]] = {"wiring": [], "access": []}
    duplicates = {}
    for unit in ledger["units"]:
        unit_id = unit["unit_id"]
        entry = stored.get(unit_id)
        if not _classified(ledger, unit_id, entry):
            counts["pending"] += 1
            pending_ids.append(unit_id)
            continue
        counts[entry["decision"]] += 1
        if entry.get("duplicate_of"):
            duplicates[unit_id] = entry["duplicate_of"]
            continue
        roles = set()
        for item in entry.get("regions") or _default_region_entries(entry, unit):
            region = _plan_region(unit, entry, item, counters, registry)
            if region.get("duplicate_of"):
                duplicates[region["region_id"]] = region["duplicate_of"]
            elif _pending_region(region):
                roles.add(region["role"])
                if region["role"] == "access" and (error := access_spec_error(region)):
                    access_review[region["region_id"]] = error
                    access_clue_units.add(unit_id)
        for role in roles:
            selected[role].append(unit_id)
        if "wiring" in roles and scan_without_outlines(unit) and not unit["signals"].get("raster_candidate"):
            scan_review.append(unit_id)
    summary = {"units": len(ledger["units"]), "decisions": len(stored),
               "classified": len(ledger["units"]) - counts["pending"],
               "regions": sum(len(value.get("regions") or []) for value in stored.values()),
               "wiring_units": selected["wiring"], "access_units": selected["access"], "duplicate_of": duplicates,
               **({"access_review": access_review} if access_review else {}),
               **({"scan_review": scan_review} if scan_review else {}),
               "pending": counts["pending"], **{role: counts[role] for role in DECISIONS}}
    if pending_ids:
        summary["pending_review"] = pending_review(ledger, pending_ids)
    if clues := _access_layer_candidates(directory, ledger["units"], access_clue_units):
        summary["access_layer_candidates"] = clues
    return summary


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
    if entry.get("bbox") is not None:
        raise ValueError(f"{label}: use bounds [xmin, ymin, xmax, ymax], not bbox")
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
        value["access"] = merge_access_tiles(entry["access"])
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
    seen: dict[Any, Any] = {}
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


def wiring_entries(unit):
    frames = unit["signals"].get("wiring_frames")
    if frames:
        return [{"role": "wiring", "bounds": frame["bbox"]} for frame in frames]
    return [{"role": "wiring"}]


def _default_region_entries(decision, unit=None):
    roles = decision.get("roles") or []
    entries: list[Any] = []
    if "wiring" in roles:
        entries = wiring_entries(unit) if unit else [{"role": "wiring"}]
    if "access" in roles:
        entries.append({"role": "access"})
    return entries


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
    signals = unit.get("signals") or {}
    if role == "wiring" and signals.get("raster_candidate") and region["bounds"] == signals["bounds"]:
        region["raster_candidate"] = signals["raster_candidate"]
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


def _access_layer_candidates(directory, units, unit_ids):
    if not unit_ids:
        return {}
    layouts = None
    clues = {}
    for unit in units:
        if unit["unit_id"] not in unit_ids:
            continue
        candidate = (unit.get("signals") or {}).get("access_layer_candidates")
        if not candidate:
            if layouts is None:
                path = directory / "discovery.json"
                layouts = ({item.get("layout"): item for item in read_json(path).get("layouts") or []}
                           if path.is_file() else {})
            layout = layouts.get((unit.get("source_ref") or {}).get("layout"))
            if layout is None:
                continue
            by_role: dict[str, Counter[Any]] = {role: Counter() for role in ("access_header", "mppt", "count")}
            for item in layout.get("text_candidates") or []:
                if item.get("role") in by_role:
                    by_role[item["role"]][item["layer"]] += item.get("count", 0)
            text_layers = sorted({layer for counts in by_role.values() for layer in counts})
            grid = layout.get("grid_candidates") or []
            candidate = {
                "access_text_layer_candidates": text_layers,
                "access_table_layer_candidates": [item["layer"] for item in grid if item["layer"] in text_layers],
                "evidence": {
                    "header_layers": dict(by_role["access_header"]),
                    "mppt_layers": dict(by_role["mppt"]),
                    "count_layers": dict(by_role["count"]),
                    "grid_candidates": grid,
                },
            }
        if not candidate.get("access_text_layer_candidates"):
            continue
        clues[unit["unit_id"]] = {
            "source_ref": unit["source_ref"],
            **candidate,
        }
    return clues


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


def plan_regions(ledger, config):
    """Apply scope, bounds and access tables to a loaded ledger without writing it."""
    units = ledger.get("units") or []
    decisions = ledger.get("decisions") or {}
    config = dict(config or {})
    scope_regions = list((config.get("scope") or {}).get("regions") or [])
    unit_bounds = config.get("unit_bounds") or {}
    access_tables = list((config.get("calibration") or {}).get("access_tables") or [])

    if scope_regions or unit_bounds or access_tables:
        # Scope overrides are persisted with the plan. They must not inherit program evidence.
        protected = {uid: d for uid, d in decisions.items() if d.get("origin") in ("automatic", "heading_review")}
        if protected:
            decisions = deepcopy(decisions)
        _apply_scope_regions(decisions, units, scope_regions)
        _apply_unit_bounds(decisions, unit_bounds)
        _apply_access_tables(decisions, units, access_tables)
        for uid, original in protected.items():
            if decisions[uid] != original:
                raise ValueError(f"{uid}: view the whole original and change scope with classify_units first")
    _check_region_ids(decisions, {unit["unit_id"] for unit in units})
    _check_duplicates(decisions, {unit["unit_id"] for unit in units})

    regions, pending, duplicates = [], [], []
    counters: dict[Any, Any] = {}
    registry: set[Any] = set()

    for unit in units:
        unit_id = unit["unit_id"]
        decision = decisions.get(unit_id)
        if not _classified(ledger, unit_id, decision):
            pending.append(unit_id)
            draft_roles = ledger.get("questions", {}).get(unit_id, {}).get("draft_roles")
            if decision or not draft_roles:
                continue
            # Measure located wiring without recording a decision about the unresolved heading.
            decision = {"decision": "extract", "roles": draft_roles}
        if decision is None:
            continue
        if decision.get("duplicate_of"):
            duplicates.append(unit_id)
            continue
        for entry in decision.get("regions") or _default_region_entries(decision, unit):
            region = _plan_region(unit, decision, entry, counters, registry)
            if region.get("duplicate_of"):
                duplicates.append(region["region_id"])
            if not _pending_region(region):
                continue
            if region["role"] == "wiring" and config.get("mode") != "manual_pdf":
                name = parameter_group_name(region, config)
                if name:
                    region["parameters"] = name
                    region.pop("raster_candidate", None)
                if (scan_without_outlines(unit) and region["bounds"] == unit["signals"]["bounds"]
                        and not region.get("raster_candidate")
                        and not (name and config["parameters"][name].get("raster_wiring"))):
                    if unit_id not in pending:
                        pending.append(unit_id)
                    continue
            regions.append(region)

    ledger["decisions"] = decisions
    ledger["regions"] = regions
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
    positions: dict[Any, Any] = {}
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
