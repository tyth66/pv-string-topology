"""Unit ledger for PDF pages and CAD layouts, plus agent triage decisions."""

from collections import Counter

from minimal_compile import read_json, write_json


ROLES = ("wiring", "access", "system", "drawing", "notes")
DECISIONS = ("extract", "reference", "ignore")


def _module_size(size):
    try:
        short, long = sorted(float(value) for value in size)
    except (TypeError, ValueError):
        return False
    return short >= 3.0 and long >= 4.0 and long / short <= 6.0


def _suggestion(roles, reason):
    if "wiring" in roles:
        decision = "extract"
    elif roles:
        decision = "reference"
    else:
        decision = "ignore"
    return {"roles": roles, "decision": decision, "reason": reason}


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
    if (array_like >= 50 or (module_like >= 20 and linework >= 100)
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
               "linework": linework, "stroke_paths": strokes, "label_count": page.get("string_label_count", 0),
               "access_headings": len(headings), "mppt_tokens": mppt, "system_tokens": system,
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
               "mppt_tokens": mppt, "module_layer": module_layer, "visual_hash": None}
    return {"unit_id": f"L{index}", "kind": "layout", "source_ref": {"layout": layout["layout"]},
            "signals": signals, "suggested": _suggestion(roles, "; ".join(reasons) or "no signal")}


def build_units(discovery):
    units = []
    for page in discovery.get("pages") or []:
        units.append(_pdf_unit(page))
    for index, layout in enumerate(discovery.get("layouts") or [], 1):
        units.append(_cad_unit(index, layout))
    return units


def render_layout(drawing, layout_name, bounds=None, module_layer=None):
    """Render one CAD layout to PNG, cropped to the module layer when no bounds are given."""
    import io

    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from ezdxf import recover
    from ezdxf.colors import aci2rgb
    from matplotlib.collections import LineCollection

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
        points = [point for segment in segments.get(module_layer, []) for point in segment]
        if not points:
            points = [point for layer in segments.values() for segment in layer for point in segment]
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
        else:
            aci = document.layers.get(layer).color
            rgb = aci2rgb(aci) if aci not in (7, 256) else (0, 0, 0)
            color = tuple(value / 255 for value in rgb)
        axes.add_collection(LineCollection(visible, colors=[color], linewidths=.35))
    for x, y, text in texts[:200]:
        if x0 <= x <= x1 and y0 <= y <= y1 and text and not any(ord(char) > 127 for char in text):
            axes.text(x, y, text[:40], fontsize=3, color="black")
    for x, y in inserts[:500]:
        if x0 <= x <= x1 and y0 <= y <= y1:
            axes.plot([x], [y], marker=".", markersize=1, color="#c0392b")
    buffer = io.BytesIO()
    figure.savefig(buffer, format="png", bbox_inches="tight", pad_inches=.05)
    plt.close(figure)
    return buffer.getvalue(), {"layout": layout_name, "bounds": [round(value, 2) for value in bounds],
                               "layers": len(segments)}


def classify_units(directory, decisions):
    ledger = read_json(directory / "units.json")
    units = {unit["unit_id"]: unit for unit in ledger["units"]}
    for unit_id, item in decisions.items():
        if unit_id not in units:
            raise ValueError(f"Unknown unit_id {unit_id!r}")
        roles = item.get("roles") or []
        unknown = [role for role in roles if role not in ROLES]
        if unknown:
            raise ValueError(f"Unknown roles for {unit_id}: {unknown}; use {list(ROLES)}")
        decision = item.get("decision")
        if decision not in DECISIONS:
            raise ValueError(f"Decision for {unit_id} must be one of {list(DECISIONS)}")
        duplicate_of = item.get("duplicate_of")
        if duplicate_of and (duplicate_of not in units or duplicate_of == unit_id):
            raise ValueError(f"duplicate_of for {unit_id} must name another unit")
        parameters = item.get("parameters")
        if parameters is not None and not isinstance(parameters, str):
            raise ValueError(f"parameters for {unit_id} must be a parameter-group name")
        access = item.get("access")
        if access is not None and (not isinstance(access, dict) or "access" not in roles):
            raise ValueError(f"access for {unit_id} must be an object on a unit with role=access")
        labels = item.get("labels")
        if labels is not None:
            valid = (isinstance(labels, list) and "wiring" in roles
                     and all(isinstance(entry, dict) and isinstance(entry.get("id"), str)
                             and isinstance(entry.get("bbox"), list) and len(entry["bbox"]) == 4
                             for entry in labels))
            if not valid:
                raise ValueError(f"labels for {unit_id} must be a list of {{id, bbox}} on a wiring unit")
        ledger["decisions"][unit_id] = {"roles": roles, "decision": decision,
                                        **({"duplicate_of": duplicate_of} if duplicate_of else {}),
                                        **({"parameters": parameters} if parameters else {}),
                                        **({"access": access} if access else {}),
                                        **({"labels": labels} if labels else {}),
                                        **({"reason": item["reason"]} if item.get("reason") else {})}
    write_json(directory / "units.json", ledger)
    counts = Counter()
    for unit in ledger["units"]:
        entry = ledger["decisions"].get(unit["unit_id"])
        counts[entry["decision"] if entry else "unclassified"] += 1
    return {"units": len(ledger["units"]), "decisions": len(ledger["decisions"]), **dict(counts)}
