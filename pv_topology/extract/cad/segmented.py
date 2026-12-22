#!/usr/bin/env python3
"""Extract CAD string paths drawn as colored LINE segments without per-string counts."""

import argparse
from collections import Counter, defaultdict
from itertools import pairwise
from math import dist, isfinite
from pathlib import Path
import re
import sys
from unicodedata import normalize

from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

from pv_topology.workspace.io import write_json_atomic as write_json
from pv_topology.extract.sources import load_dxf_document, source_info
from pv_topology.extract.linework_chains import endpoint_chains, interior_passages


CLOSE_TOLERANCE = 1e-7
LABEL_REACH_FACTOR = 2.0
COUNT = re.compile(r"([^(（]+)[(（]([0-9]+)[)）]")


def label_candidates(axis, labels, limit=2):
    ranking = sorted(((axis.distance(anchor), label) for anchor, label in labels), key=lambda pair: pair[0])[:limit]
    return [{"string_id": label["string_id"], "distance_to_cable": distance,
             "source_ref": label.get("source_ref")} for distance, label in ranking]


def needs_label(axis, labels, match_distance):
    if not labels:
        return True
    return min(axis.distance(anchor) for anchor, _ in labels) > match_distance * LABEL_REACH_FACTOR


def component_outline(entity, size, tolerance):
    if entity.dxftype() != "LWPOLYLINE":
        return None
    vertices = [tuple(point)[:2] for point in entity.vertices_in_wcs()]
    if len(vertices) < 4:
        return None
    if dist(vertices[0], vertices[-1]) <= CLOSE_TOLERANCE:
        vertices.pop()
    elif not entity.closed:
        return None
    if len(vertices) != 4 or any(bulge for bulge, in entity.get_points("b")):
        return None
    sides = sorted(dist(a, b) for a, b in pairwise([*vertices, vertices[0]]))
    short, long = size
    if any(abs(a - b) > tolerance for a, b in zip(sides, (short, short, long, long))):
        return None
    return Polygon(vertices)


def scan(layout, args, pattern):
    scope = box(*args.bounds)
    modules, labels, segments, handles, issues = [], [], [], [], []
    for entity in layout:
        kind, layer, handle = entity.dxftype(), entity.dxf.layer, entity.dxf.handle
        if kind in ("TEXT", "MTEXT") and layer in args.label_layer:
            raw = entity.plain_text()
            text = raw.strip()
            location = entity.ocs().to_wcs(entity.get_placement()[1]) if kind == "TEXT" else entity.dxf.insert
            anchor = Point(location.x, location.y)
            if not scope.covers(anchor):
                continue
            normalized = normalize("NFKC", text)
            match = pattern.fullmatch(normalized)
            value = normalized
            if match is None:
                match = pattern.fullmatch(text)
                value = text
            if match is None:
                if getattr(args, "label_unmatched", "issue") == "ignore":
                    continue
                issues.append({"description": f"Label {handle} does not match the string pattern.",
                               "label_text": raw, "source_section": "label",
                               "source_ref": {"layout": layout.name, "layer": layer,
                                              "entity_handles": [handle]}})
                continue
            counted = COUNT.fullmatch(value)
            labels.append((anchor, {
                "string_id": value if counted is None else counted[1],
                "group_id": match["group"], "label_text": raw,
                "expected_count": None if counted is None else int(counted[2]),
                "evidence": f"DXF {layout.name}/{layer} {handle}.",
                "source_ref": {"layout": layout.name, "layer": layer, "entity_handles": [handle]},
            }))
            continue
        if layer == args.module_layer:
            block = args.module_block
            direct = block is None and kind == "LWPOLYLINE"
            inserted = block is not None and kind == "INSERT" and entity.dxf.name == block
            if direct or inserted:
                members = entity.virtual_entities() if inserted else [entity]
                outlines = [outline for member in members
                            if (outline := component_outline(member, args.module_size, args.size_tolerance)) is not None]
                if inserted or outlines:
                    if not any(scope.intersects(p) for p in outlines):
                        continue
                    if len(outlines) != 1:
                        issues.append({"description": f"Module block {handle} has multiple dimension-matched outlines.",
                                       "source_section": "geometry"})
                        continue
                    panel, = outlines
                    short, long = args.module_size
                    if not scope.covers(panel) or not panel.is_valid or abs(panel.area / (short * long) - 1) > 0.02:
                        issues.append({"description": f"Module outline {handle} is clipped or not rectangular.",
                                       "source_section": "geometry"})
                        continue
                    modules.append((handle, panel))
                    continue
        if (layer != args.wire_layer or entity.dxf.color != args.wire_color
                or kind not in ("LINE", "LWPOLYLINE") or (kind == "LWPOLYLINE" and entity.closed)):
            continue
        points = ([tuple(entity.dxf.start)[:2], tuple(entity.dxf.end)[:2]] if kind == "LINE"
                  else [tuple(point)[:2] for point in entity.vertices_in_wcs()])
        if len(points) < 2 or (kind == "LWPOLYLINE" and dist(points[0], points[-1]) <= CLOSE_TOLERANCE):
            continue
        if not scope.intersects(LineString(points)):
            continue
        if not scope.covers(LineString(points)) or (kind == "LWPOLYLINE"
                and any(bulge for bulge, in entity.get_points("b"))):
            issues.append({"description": f"Cable entity {handle} is clipped or contains an arc."})
            continue
        for a, b in pairwise(points):
            if dist(a, b) > 0:
                segments.append((a, b))
                handles.append(handle)
    return modules, labels, segments, handles, issues


def trace(modules, labels, segments, handles, args, issues):
    panels = [p for _, p in modules]
    index = STRtree(panels)
    cables = []
    for points, indices in endpoint_chains(segments, args.join_tolerance):
        refs = list(dict.fromkeys(handles[i] for i in indices))
        if points is None or not LineString(points).is_simple:
            issues.append({"description": "CAD segments have a branch, loop or self-intersection.",
                           "source_entity_handles": refs})
            continue
        axis = LineString(points)
        hits, ambiguous_crossings = [], []
        for i in index.query(axis, predicate="intersects"):
            crossing = axis.intersection(panels[i])
            if crossing.length <= args.min_intersection:
                continue
            passages = interior_passages(axis, crossing, panels[i].centroid)
            distance, start, _ = passages[0]
            if distance >= args.max_center_offset:
                continue
            mid = modules[i][0]
            hits.append((start, mid))
            if len(passages) > 1 and passages[1][0] - distance <= CLOSE_TOLERANCE:
                ambiguous_crossings.append({"module_id": mid, "passages": passages})
        hits.sort()
        if len(hits) >= args.min_members:
            cables.append((axis, refs, [mid for _, mid in hits], ambiguous_crossings))

    proposed = defaultdict(list)
    for anchor, label in labels:
        rank = sorted((axis.distance(anchor), i) for i, (axis, _, _, _) in enumerate(cables))[:2]
        if (not rank or rank[0][0] > args.match_distance
                or (len(rank) == 2 and rank[1][0] - rank[0][0] < args.match_margin)):
            issues.append({"description": f'Label {label["string_id"]} has no unique nearby cable.',
                           "source_section": "label",
                           "string_id": label["string_id"], "source_ref": label["source_ref"],
                           "candidate_paths": [
                               {"distance": distance, "entity_handles": cables[i][1], "module_ids": cables[i][2]}
                               for distance, i in rank
                           ]})
        else:
            proposed[rank[0][1]].append((label["string_id"], rank[0][0]))
    # Short unlabeled strokes inside a longer, labeled run can be inverter leaders.
    # Keep any passage offering a competing centre-to-centre connection.
    centers = {mid: p.centroid for mid, p in modules}
    runs = [(axis, set(members)) for i, (axis, _, members, crossings) in enumerate(cables)
            if len(proposed[i]) == 1 and len(members) >= 3 and not crossings]
    embedded = set()
    for i, (axis, _, members, crossings) in enumerate(cables):
        if proposed[i] or crossings or len(members) > 2 or axis.length > args.module_size[1] * 1.05:
            continue
        if len(members) == 2 and any(axis.distance(centers[m]) <= args.module_size[0] * .3 for m in members):
            continue
        if sum(set(members) < group and all(line.distance(centers[m]) <= args.module_size[0] * .1 for m in members)
               for line, group in runs) == 1:
            embedded.add(i)
    uses = Counter(mid for i, (_, _, members, _) in enumerate(cables) if i not in embedded for mid in members)
    routes = []
    for i, (axis, refs, members, ambiguous_crossings) in enumerate(cables):
        if i in embedded:
            continue
        matched = proposed[i]
        if len(matched) != 1 or any(uses[mid] != 1 for mid in members):
            if not matched and not any(uses[mid] != 1 for mid in members):
                if needs_label(axis, labels, args.match_distance):
                    temp = f"W{refs[0]}"
                    candidates = label_candidates(axis, labels)
                    route = {"string_id": temp, "status": "traced", "direction_basis": "canonical",
                             "ordered_module_ids": members, "source_entity_handles": refs,
                             "source_polyline_xy": list(axis.coords),
                             "trace_evidence": [f"DXF cable segments {refs} carry no printed string label."]}
                    issues.append({"description": f"CAD cable {refs[0]} carries no printed string label in the "
                                                  "selected region.", "reason": "missing_label", "string_id": temp,
                                   "source_entity_handles": refs, "candidate_module_ids": members,
                                   "candidate_string_ids": [entry["string_id"] for entry in candidates],
                                   "label_candidates": candidates,
                                   "candidate_paths": [route]})
                    routes.append(route)
                    continue
            issues.append({"description": "CAD cable has ambiguous label or overlapping component membership.",
                           "source_section": "label",
                           "source_entity_handles": refs, "candidate_module_ids": members,
                           "candidate_string_ids": [sid for sid, _ in matched]})
            continue
        (sid, distance), = matched
        if ambiguous_crossings:
            issues.append({"description": "CAD cable has equally close interior passages of a component.",
                           "source_entity_handles": refs, "string_id": sid,
                           "candidate_module_ids": members, "candidate_crossings": ambiguous_crossings})
            continue
        routes.append({"string_id": sid, "status": "traced", "direction_basis": "canonical",
                       "ordered_module_ids": members, "source_entity_handles": refs,
                       "source_polyline_xy": list(axis.coords),
                       "trace_evidence": [f"DXF cable segments {refs}; label anchor {distance:.3f} drawing units away."]})
    return routes


def parser_for():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drawing", type=Path)
    parser.add_argument("--layout", default="Model")
    parser.add_argument("--bounds", type=float, nargs=4, required=True)
    parser.add_argument("--module-layer", required=True)
    parser.add_argument("--module-block", help="Name of the INSERT block containing one module outline")
    parser.add_argument("--module-size", type=float, nargs=2, required=True, metavar=("SHORT", "LONG"))
    parser.add_argument("--size-tolerance", type=float, required=True)
    parser.add_argument("--wire-layer", required=True)
    parser.add_argument("--wire-color", type=int, required=True, help="CAD ACI color, measured in the source")
    parser.add_argument("--label-layer", action="append", required=True)
    parser.add_argument("--label-pattern", required=True, help="Regex with a named group called group")
    parser.add_argument("--label-unmatched", choices=("issue", "ignore"), default="issue")
    parser.add_argument("--join-tolerance", type=float, required=True)
    parser.add_argument("--min-intersection", type=float, required=True)
    parser.add_argument("--max-center-offset", type=float, required=True)
    parser.add_argument("--min-members", type=int, default=1)
    parser.add_argument("--match-distance", type=float, required=True)
    parser.add_argument("--match-margin", type=float, required=True)
    parser.add_argument("--out-dir", type=Path, required=True)
    return parser


def build_manifest(args):
    """Scan one layout region and return its extraction manifest."""
    pattern = re.compile(args.label_pattern)
    if "group" not in pattern.groupindex:
        raise ValueError("--label-pattern requires a named group called group")
    doc, audit = load_dxf_document(args.drawing)
    layout = doc.layout(args.layout)
    modules, anchors, segments, handles, issues = scan(layout, args, pattern)
    diagnostics = [{"kind": "dxf_audit", "message": item.message} for item in audit.errors]
    if not modules or not segments:
        raise ValueError("Selected region must contain modules and cable segments")
    labels = [label for _, label in anchors]
    if any(n > 1 for n in Counter(l["string_id"] for l in labels).values()):
        raise ValueError("Duplicate string IDs in selected region. Inspect overlapping drawing views.")
    routes = trace(modules, anchors, segments, handles, args, issues)
    known = {label["string_id"] for label in labels}
    labels += [{"string_id": route["string_id"], "group_id": None, "expected_count": None,
                "source_ref": {"layout": layout.name, "layer": args.wire_layer,
                               "entity_handles": route["source_entity_handles"]},
                "evidence": f"Provisional string id for DXF cable segments {route['source_entity_handles']}; "
                            "no printed label."}
               for route in routes if route["string_id"] not in known]
    manifest = {
        "source": {"name": args.drawing.name, **source_info(args.drawing), "coordinate_frame": "drawing_xy",
                   "layout": layout.name, "crop_xy": args.bounds, "insunits_code": doc.units,
                   "diagnostics": diagnostics,
                   "geometry_completeness": ("partial" if any(i.get("source_section") == "geometry" for i in issues)
                                             else "complete"),
                   "label_completeness": ("partial" if any(i.get("source_section") == "label" for i in issues)
                                          else "complete"),
                   "geometry_evidence": f"Closed, dimension-matched quadrilaterals on {args.module_layer}.",
                   "label_evidence": f"Native text in {', '.join(args.label_layer)}."},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": h, "polygon": list(p.exterior.coords[:-1]), "source_entity_handle": h}
            for h, p in modules
        ]},
        "labels": labels, "routes": routes, "unresolved": issues,
    }
    if args.module_block is not None:
        manifest["source"]["module_block"] = args.module_block
        manifest["source"]["geometry_evidence"] = (
            f"One dimension-matched outline transformed from each {args.module_block} INSERT on {args.module_layer}.")
    return manifest


def run(args):
    x0, y0, x1, y1 = args.bounds
    positive = (*args.module_size, args.size_tolerance, args.join_tolerance, args.min_intersection,
                args.max_center_offset, args.match_distance, args.match_margin)
    if (not all(isfinite(v) for v in args.bounds) or not (x0 < x1 and y0 < y1)
            or not all(isfinite(v) and v > 0 for v in positive) or args.module_size[0] > args.module_size[1]
            or not 0 <= args.wire_color <= 256 or args.min_members < 1):
        raise SystemExit("Use ordered bounds and sizes, positive tolerances and a valid ACI color")
    manifest = build_manifest(args)
    try:
        args.out_dir.mkdir(parents=True)
    except FileExistsError:
        raise SystemExit("--out-dir must be a new directory") from None
    path = args.out_dir / "extraction_manifest.json"
    write_json(path, manifest)
    return 0


def main():
    return run(parser_for().parse_args())


if __name__ == "__main__":
    sys.exit(main())
