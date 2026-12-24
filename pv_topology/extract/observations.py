"""Bind algorithm-selected wiring to original drawing primitives on every replay."""

from math import dist
import re
from unicodedata import normalize

from shapely.geometry import LineString, Point, Polygon, box

from pv_topology.contracts.geometry import as_bbox
from pv_topology.extract.pdf.linework import filled_cables, join_strips, ribbon_axes
from pv_topology.extract.pdf.split_shapes import rectangle_locators
from pv_topology.extract.pdf.strings import apply_plan_claims
from pv_topology.extract.sources import _load_pdf_page_readonly, cad_entity, load_dxf_document


def _vertices(primitive):
    if "items" in primitive:
        points: list = []
        for item in primitive["items"]:
            if item[0] == "re" and len(primitive["items"]) == 1:
                x, y, u, v = item[1]
                return [[x, y], [u, y], [u, v], [x, v], [x, y]]
            if item[0] == "qu" and len(primitive["items"]) == 1:
                return [*item[1:], item[1]]
            if item[0] != "l" or (points and points[-1] != item[1]):
                raise ValueError("Expected a continuous straight-line PDF path")
            if not points:
                points.append(item[1])
            points.append(item[2])
        if primitive["close_path"] and points:
            points.append(points[0])
        return points
    if primitive["type"] == "LINE":
        return [primitive["start"][:2], primitive["end"][:2]]
    if "vertices" in primitive and not any(primitive["bulges"]):
        points = [p[:2] for p in primitive["vertices"]]
        if primitive["closed"] and points:
            points.append(points[0])
        return points
    raise ValueError("Expected LINE or straight CAD polyline")


def _cable_vertices(primitive):
    if primitive["type"] == "f" or (primitive["type"] == "fs" and primitive["width_pt"] == 0):
        axes = ribbon_axes(primitive["items"])
        if axes:
            points = join_strips([ends for ends, _ in axes], tolerance=0)
            if not points or not LineString(points).is_simple or points[0] == points[-1]:
                raise ValueError("Expected one continuous open PDF ribbon")
            return [list(point) for point in points]
    return _vertices(primitive)


def _pairs(seqnos):
    if len(seqnos) % 2:
        raise ValueError("Expected pairs of triangle seqnos")
    return tuple(sorted(zip(seqnos[::2], seqnos[1::2])))


def _connected_path(parts, sid):
    segments = [_cable_vertices(part) for part in parts]
    if any(len(segment) < 2 for segment in segments):
        raise ValueError(f"{sid}: empty path")
    points = join_strips(segments, tolerance=0)
    if not points:
        raise ValueError(f"{sid}: disconnected path")
    return [list(p) for p in points]


def _cad_poles(entities, area):
    """Resolve explicit polarity blocks in drawing coordinates, including rotation and scale."""
    signs = {"正": "+", "负": "-", "+": "+", "-": "-"}
    for key, entity in entities.items():
        if entity.dxftype() != "INSERT" or entity.dxf.name not in signs or entity.mcount != 1:
            continue
        parts = list(entity.virtual_entities())
        circles = [e for e in parts if e.dxftype() == "CIRCLE"]
        bars = [e for e in parts if e.dxftype() == "LINE"]
        sign = signs[entity.dxf.name]
        if len(circles) != 1 or len(bars) != (2 if sign == "+" else 1) or len(parts) != len(bars) + 1:
            continue
        circle, = circles
        center = circle.ocs().to_wcs(circle.dxf.center).xy
        radius = circle.dxf.radius
        if radius <= 0 or not area.covers(Point(center).buffer(radius).envelope):
            continue
        tolerance = radius * 1e-5
        if any((bar.dxf.start.xy.lerp(bar.dxf.end.xy) - center).magnitude > tolerance
               or abs(bar.dxf.start.xy.distance(bar.dxf.end.xy) - 2 * radius) > tolerance for bar in bars):
            continue
        if sign == "+" and abs((bars[0].dxf.start.xy - center).dot(bars[1].dxf.start.xy - center)) > radius*tolerance:
            continue
        yield key, sign, tuple(center)[:2], radius


def observed_wiring(drawing, region, observation):
    """The supplied ids select source geometry. The service owns coordinates, UIDs and status."""
    pdf = "page" in region
    height = None
    source = {"coordinate_frame": "drawing_xy", "mode": region["mode"], "name": drawing.name}
    if pdf:
        page = _load_pdf_page_readonly(drawing, region["page"])
        shapes = {path["seqno"]: path for path in page["paths"]}
        texts = dict(enumerate(page["words"]))
        height = page["display_bbox_pt"][3]
        source.update(units="PDF display pt", page_height_pt=height, unrotated_to_display=page["unrotated_to_display"])
    else:
        doc, _ = load_dxf_document(drawing)
        entities = {e.dxf.handle: e for e in doc.layout(region["layout"])}
        shapes = {k: cad_entity(e) for k, e in entities.items() if e.dxftype() in {"LINE", "LWPOLYLINE", "POLYLINE"}}
        texts = {k: cad_entity(e) for k, e in entities.items() if e.dxftype() in {"TEXT", "MTEXT"}}

    def original(records, key):
        if type(key) is not (int if pdf else str) or key not in records:
            raise ValueError(f"Unknown original primitive {key!r} in {region['region_id']}")
        return records[key]

    def xy(points):
        return [[x, height - y] for x, y in points] if height is not None else points

    area = box(*observation["source_ref"]["bbox"])
    if region["bounds"]:
        area = area.intersection(box(*region["bounds"]))
    modules, labels, routes = [], [], []
    unresolved = []
    used = set()
    used_paths: set[int | str] = set()
    rectangles = cables = None
    used_labels = set()
    outlines = None
    poles = None
    used_poles: set[str] = set()
    locator = "seqnos" if pdf else "entity_handles"
    for row in observation["strings"]:
        required = {"string_id", "label", "modules", "path"}
        allowed = required | {"group_id"} if pdf else required | {"group_id", "terminal_handles"}
        if not isinstance(row, dict) or not required <= row.keys() <= allowed:
            raise ValueError("Expected string_id, label, modules, path and optional group_id")
        sid = row["string_id"]
        if not all(isinstance(row[k], list) and row[k] for k in ("modules", "path")):
            raise ValueError(f"{sid}: empty modules or path")
        label = row["label"]
        mppt = None
        if pdf and label is None and sid is None and "group_id" not in row:
            sid = f"P{region['page']}-wire{row['path'][0]}"
            ref = {"seqnos": row["path"]}
            printed = count = None
            unresolved.append(dict(reason="missing_label", description="No verified PDF string label",
                                   string_id=sid, source_ref=ref, candidate_labels=[]))
        elif not isinstance(sid, str) or not sid.strip() or not isinstance(row.get("group_id", sid), str):
            raise ValueError("Expected string identifiers")
        elif pdf and isinstance(label, dict):
            from pv_topology.extract.glyph.recognition import original_labels

            ids = label.get("seqnos")
            if (label.keys() != {"seqnos"} or not isinstance(ids, list) or not ids
                    or any(type(n) is not int for n in ids)):
                raise ValueError(f"{sid}: expected original label seqnos")
            if outlines is None:
                outlines = list(original_labels(page))
            matches = [r for r in outlines if r["seqnos"] == ids]
            if len(matches) != 1 or matches[0]["code"] != sid or not area.covers(box(*matches[0]["bbox"])):
                raise ValueError(f"{sid}: label differs from viewed original")
            item, = matches
            printed, count, mppt = item["text"], item["count"], item.get("mppt")
            ref = {"seqnos": ids, "bbox": item["bbox"]}
            label = tuple(ids)
        else:
            word = original(texts, label)
            anchor = Point(word["bbox_pt"][:2] if pdf else word["anchor"][:2])
            printed = normalize("NFKC", word["text"]).strip()
            code = re.fullmatch(r"(.+?)(?:\((\d+)\))?", printed)
            if not code or code[1] != sid or not area.covers(anchor):
                raise ValueError(f"{sid}: label differs from viewed original")
            count = int(code[2]) if code[2] else None
            printed = word["text"]
            ref = {"bbox": word["bbox_pt"]} if pdf else {"entity_handles": [label]}
        if label is not None:
            if label in used_labels:
                raise ValueError(f"{sid}: reused original label {label}")
            used_labels.add(label)
        record = dict(string_id=sid, group_id=row.get("group_id"), label_text=printed,
                      expected_count=None if pdf else count, evidence=observation["basis"], source_ref=ref)
        path = row["path"]
        parts = [original(shapes, key) for key in path]
        if len(set(path)) != len(path) or used_paths.intersection(path):
            raise ValueError(f"{sid}: reused cable primitive")
        used_paths.update(path)
        if pdf and any(part["type"] == "f" and len(part["items"]) == 3 for part in parts):
            if cables is None:
                cables = {_pairs(c["seqnos"]): c for c in filled_cables(page["paths"])}
            cable = cables.get(_pairs(path))
            if cable is None or not area.covers(box(*cable["bbox"])):
                raise ValueError(f"{sid}: expected one complete viewed filled cable")
            points = cable["points"]
        else:
            points = _connected_path(parts, sid)
        if "terminal_handles" in row:
            if poles is None:
                poles = list(_cad_poles(entities, area))
            ends = [[(key, sign) for key, sign, center, radius in poles
                     if abs(dist(point, center) - radius) <= radius * 1e-5] for point in (points[0], points[-1])]
            if any(len(end) != 1 for end in ends):
                raise ValueError(f"{sid}: expected one viewed polarity block per cable endpoint")
            first, last = (end[0] for end in ends)
            if first[1] == "-":
                points.reverse()
                first, last = last, first
            handles = [first[0], last[0]]
            if ((first[1], last[1]) != ("+", "-") or row["terminal_handles"] != handles
                    or used_poles.intersection(handles)):
                raise ValueError(f"{sid}: expected unused original positive and negative terminal handles in order")
            used_poles.update(handles)
        line = LineString(points)
        if not line.length or not area.covers(line):
            raise ValueError(f"{sid}: cable outside viewed region or empty")
        members, positions = [], []
        for key in row["modules"]:
            if pdf and isinstance(key, dict):
                if rectangles is None:
                    rectangles = {tuple(r["bbox"]): r["seqnos"] for r in rectangle_locators(page)}
                bounds = as_bbox(key.get("bbox"))
                ids = key.get("seqnos")
                if (key.keys() != {"seqnos", "bbox"} or not bounds or not isinstance(ids, list)
                        or any(type(n) is not int for n in ids) or rectangles.get(tuple(bounds)) != ids):
                    raise ValueError(f"{sid}: expected exact original rectangle seqnos and bbox")
                polygon = box(*bounds)
                outline = list(polygon.exterior.coords)
                mid = f"{region['region_id']}-rect-" + ",".join(map(str, bounds))
            else:
                outline = _vertices(original(shapes, key))
                if len(outline) < 4 or dist(outline[0], outline[-1]) > 1e-7:
                    raise ValueError(f"{sid}: open module outline {key}")
                polygon = Polygon(outline)
                ids = [key]
                mid = f"{region['region_id']}-{key}"
            identity = frozenset((round(x, 2), round(y, 2)) for x, y in outline) if pdf else key
            if identity in used:
                raise ValueError(f"{sid}: repeated module outline {key}")
            if not polygon.is_valid or not area.covers(polygon) or not line.relate_pattern(polygon, "T********"):
                raise ValueError(f"{sid}: cable must cross each viewed module interior")
            crossing = polygon.intersection(line)
            positions.append(line.project(crossing.interpolate(0.5, normalized=True)))
            used.add(identity)
            members.append(mid)
            modules.append(dict(module_id=mid, polygon=xy(outline[:-1]),
                                source_ref={locator: ids, "bbox": list(polygon.bounds)}))
        if not (all(a < b for a, b in zip(positions, positions[1:]))
                or all(a > b for a, b in zip(positions, positions[1:]))):
            raise ValueError(f"{sid}: module order disagrees with cable crossings")
        route = dict(string_id=sid, status="traced", direction_basis="canonical",
                     trace_evidence=[observation["basis"]], ordered_module_ids=members,
                     source_ref={locator: row["path"]}, source_polyline_xy=xy(points))
        if "terminal_handles" in row:
            if positions[0] > positions[-1]:
                members.reverse()
            route.update(direction_basis="verified_polarity", terminal_handles=handles,
                         direction_evidence=f"DXF positive {first[0]} and negative {last[0]} at cable endpoints")
        if pdf:
            route["source_polyline_pt"] = points
            apply_plan_claims(record, route, unresolved, count, mppt)
        labels.append(record)
        routes.append(route)
    manifest = dict(source=source, inventory=dict(type="explicit", modules=modules),
                    labels=labels, routes=routes, unresolved=unresolved)
    return dict(status="done", manifest=manifest, parameters={"method": "original_primitives"})
