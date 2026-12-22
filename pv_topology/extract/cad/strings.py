#!/usr/bin/env python3
"""Extract a DXF view with one straight-segment polyline and two terminal blocks per string."""
from typing import Any
import argparse
from collections import Counter
import json
from math import isfinite
from pathlib import Path
import re
from statistics import median
import sys
from unicodedata import normalize

from ezdxf import bbox
from shapely.geometry import LineString, Point, Polygon, box
from shapely.ops import substring
from shapely.strtree import STRtree

from pv_topology.workspace.io import write_json_atomic as write_json
from pv_topology.extract.sources import load_dxf_document, source_info
from pv_topology.extract.linework_chains import interior_passages
from pv_topology.extract.access.region import apply_region_access, read_region_access


LABEL = re.compile(r"(?P<group>[A-Za-z0-9]+)-(?P<serial>[0-9]+)\s*\(\s*(?P<count>[1-9][0-9]*)\s*\)")
LABEL_REACH_FACTOR = 2.0


def xy(point):
    return tuple(point)[:2]


def polygon_width(polygon):
    corners = list(polygon.minimum_rotated_rectangle.exterior.coords)
    return min(Point(a).distance(Point(b)) for a, b in zip(corners, corners[1:]))


def inspect_view(layout, args, issues):
    region = box(*args.bounds)
    modules, wires, terminals, labels = [], [], [], []
    for entity in layout:
        kind, layer, handle = entity.dxftype(), entity.dxf.layer, entity.dxf.handle
        if kind == "LWPOLYLINE" and layer in (args.module_layer, args.wire_layer):
            points = [xy(p) for p in entity.vertices_in_wcs()]
            if len(points) < 2 or not region.intersects(LineString(points)):
                continue
            if any(bulge for _, _, bulge in entity.get_points("xyb")):
                issues.append({"description": f"Polyline {handle} uses arcs outside this extraction pattern.",
                               "source_section": "geometry" if layer == args.module_layer else "route"})
                continue
            if layer == args.module_layer:
                polygon = Polygon(points) if len(points) >= 3 else None
                closed = Point(points[0]).distance(Point(points[-1])) <= 1e-7
                if (polygon is None or not (entity.closed or closed) or not polygon.is_valid
                        or polygon.area == 0):
                    issues.append({"description": f"Module outline {handle} is open or invalid.",
                                   "source_section": "geometry"})
                    continue
                if not region.covers(polygon):
                    issues.append({"description": f"Module outline {handle} crosses the selected bounds.",
                                   "source_section": "geometry", "reason": "clipped_by_bounds",
                                   "entity_bounds": list(polygon.bounds),
                                   "source_ref": {"layout": layout.name, "layer": layer, "entity_handles": [handle]}})
                    continue
                modules.append((handle, polygon))
            else:
                line = LineString(points)
                if entity.closed or line.is_ring or not line.is_simple:
                    issues.append({"description": f"Cable {handle} is closed or self-crossing."})
                    continue
                if not region.covers(line):
                    issues.append({"description": f"Cable {handle} crosses the selected bounds.",
                                   "source_section": "route", "reason": "clipped_by_bounds",
                                   "entity_bounds": list(line.bounds),
                                   "source_ref": {"layout": layout.name, "layer": layer, "entity_handles": [handle]}})
                    continue
                wires.append((handle, line))
        elif (kind == "INSERT" and layer == args.wire_layer and args.terminal_blocks
              and entity.dxf.name in args.terminal_blocks):
            circles = [item for item in entity.virtual_entities() if item.dxftype() == "CIRCLE"]
            if len(circles) != 1:
                issues.append({"description": f"Terminal {handle} does not resolve to one circle."})
                continue
            circle, = circles
            center = Point(xy(circle.ocs().to_wcs(circle.dxf.center)))
            if region.covers(center):
                terminals.append((handle, entity.dxf.name, center, circle.dxf.radius))
        elif kind in ("TEXT", "MTEXT") and layer in args.label_layer:
            extent = bbox.extents([entity])
            if not extent.has_data or not region.covers(Point(xy(extent.center))):
                continue
            raw_text = entity.plain_text()
            match = LABEL.fullmatch(normalize("NFKC", raw_text).strip())
            if not match:
                issues.append({"description": f"Label {handle} does not match the group-number(count) pattern.",
                               "label_text": raw_text, "source_section": "label"})
                continue
            group = match["group"]
            labels.append((Point(xy(extent.center)), {
                "string_id": f"{group}-{match['serial']}", "group_id": group,
                "expected_count": int(match["count"]), "label_text": raw_text,
                "evidence": f"DXF {layout.name}/{layer} {handle}",
                "source_ref": {"layout": layout.name, "layer": layer, "entity_handles": [handle]},
            }))
    return modules, wires, terminals, labels


def nearby_label_evidence(ranking, labels):
    evidence = []
    for distance, i in ranking[:2]:
        _, label = labels[i]
        evidence.append({"string_id": label["string_id"], "expected_count": label["expected_count"],
                         "distance_to_cable": distance, "source_ref": label["source_ref"]})
    return evidence


def match_routes(modules, wires, terminals, labels, terminal_blocks, issues,
                 label_distance=None, label_margin=None):
    width = median(polygon_width(poly) for _, poly in modules)
    tolerance = width * 0.01
    maximum_distance = width * 1.5 if label_distance is None else label_distance
    minimum_margin = width * 0.25 if label_margin is None else label_margin
    geometries = [poly for _, poly in modules]
    interiors = [poly.buffer(-tolerance) for poly in geometries]
    index = STRtree(interiors)
    matches: list[Any] = []
    unlabeled: list[Any] = []
    pending_bindings: list[Any] = []
    first: Any = None
    last: Any = None

    for handle, line in wires:
        ranked = sorted((line.distance(center), i) for i, (center, _) in enumerate(labels))
        nearest = ranked[:2]
        distance, label_index = nearest[0] if nearest else (None, None)
        label = labels[label_index][1] if label_index is not None else None
        missing_label = distance is None or distance > maximum_distance * LABEL_REACH_FACTOR

        if terminal_blocks is None:
            first, last = None, None
            points = list(line.coords)
        else:
            ends = [
                [t for t in terminals if point.distance(t[2]) <= tolerance
                 or abs(point.distance(t[2]) - t[3]) <= tolerance]
                for point in (Point(line.coords[0]), Point(line.coords[-1]))
            ]
            if any(len(end) != 1 for end in ends) or {end[0][1] for end in ends} != set(terminal_blocks):
                issues.append({"description": f"Cable {handle} has no unique positive/negative terminal pair.",
                               "label_candidates": nearby_label_evidence(nearest, labels),
                               "candidate_paths": [{
                                   "source_line_handle": handle, "source_polyline_xy": list(line.coords),
                                   "terminal_candidates": [[{"handle": t[0], "block": t[1]} for t in end]
                                                           for end in ends],
                               }]})
                continue
            first, last = (end[0] for end in ends)
            points = list(line.coords)
            if first[1] != terminal_blocks[0]:
                first, last = last, first
                points.reverse()
            points = [xy(first[2].coords[0]), *points, xy(last[2].coords[0])]
        if terminal_blocks is None:
            path_evidence = f"DXF cable {handle}; endpoint order taken from the source polyline."
            direction = "canonical"
            direction_evidence = None
        else:
            path_evidence = f"DXF cable {handle}; terminals {first[0]} ({first[1]}) and {last[0]} ({last[1]})."
            direction = "verified_polarity"
            direction_evidence = path_evidence
        path = LineString(points)

        hits, ambiguous_crossings = [], []
        for j in index.query(path, predicate="intersects"):
            intersection = path.intersection(interiors[j])
            if intersection.length <= tolerance:
                continue
            passages = interior_passages(path, intersection, geometries[j].centroid)
            offset, start, end = passages[0]
            hits.append((start, end, int(j), end - start))
            if len(passages) > 1 and passages[1][0] - offset <= tolerance:
                ambiguous_crossings.append({"module_id": modules[j][0], "passages": [
                    {"center_offset": distance, "stations": [a, b]} for distance, a, b in passages]})
        hits.sort()
        candidate = {
            "ordered_module_ids": [modules[j][0] for _, _, j, _ in hits],
            "source_line_handle": handle, "source_polyline_xy": points,
            "terminal_handles": [first[0], last[0]] if terminal_blocks is not None else [],
            "direction_basis": direction, "direction_evidence": direction_evidence,
        }
        if ambiguous_crossings:
            issues.append({"description": f"Cable {handle} has multiple equally close interior crossings of a component.",
                           "candidate_paths": [candidate], "candidate_crossings": ambiguous_crossings})
            continue
        transitions = []
        for (a0, a1, a, _), (b0, b1, b, _) in zip(hits, hits[1:]):
            section = substring(path, (a0 + a1) / 2, (b0 + b1) / 2)
            bent = section.length > Point(section.coords[0]).distance(Point(section.coords[-1])) + tolerance
            if bent or geometries[a].distance(geometries[b]) > width * 0.1:
                transitions.append({"from": modules[a][0], "to": modules[b][0],
                                    "kind": "turn" if bent else "cross-gap", "evidence": path_evidence})
        ambiguous_label = (missing_label or distance > maximum_distance
                           or (len(nearest) > 1 and nearest[1][0] - distance < minimum_margin))
        margin_only = (not missing_label and distance is not None and distance <= maximum_distance
                       and len(nearest) > 1 and nearest[1][0] - distance < minimum_margin)
        if ambiguous_label or (label is not None and len(hits) != label["expected_count"]):
            evidence = nearby_label_evidence(nearest, labels)
            candidate["module_intersections"] = [
                {"module_id": modules[j][0], "length": length, "stations": [start, end],
                 "center_offset": path.distance(geometries[j].centroid)}
                for start, end, j, length in hits
            ]
            if missing_label:
                route = {"string_id": f"W{handle}", "status": "traced", "trace_evidence": [path_evidence],
                         **candidate}
                issues.append({"description": f"Cable {handle} carries no printed string label in the selected bounds.",
                               "reason": "missing_label", "string_id": route["string_id"],
                               "candidate_string_ids": [entry["string_id"] for entry in evidence],
                               "label_candidates": evidence, "candidate_paths": [route]})
                unlabeled.append(route)
                continue
            if ambiguous_label:
                issue = {"description": f"Cable {handle} has no unique nearby label.",
                         "distance": distance,
                         "second_distance": nearest[1][0] if len(nearest) > 1 else None,
                         "margin": nearest[1][0] - distance if len(nearest) > 1 else None,
                         "maximum_distance": maximum_distance, "minimum_margin": minimum_margin,
                         "candidate_string_ids": [entry["string_id"] for entry in evidence]}
                if margin_only and label is not None and len(hits) == label["expected_count"]:
                    pending_bindings.append({
                        "handle": handle, "label_index": label_index, "distance": distance,
                        "competitors": [(d, i) for d, i in ranked
                                        if i != label_index and d <= distance + minimum_margin],
                        "candidate": candidate, "transitions": transitions,
                        "path_evidence": path_evidence,
                    })
            else:
                if label is None:
                    continue
                issue = {"description": f"Cable {handle} does not cover the printed module count.",
                         "string_id": label["string_id"], "declared_count": label["expected_count"],
                         "candidate_module_ids": candidate["ordered_module_ids"]}
            issues.append({**issue, "candidate_paths": [candidate], "label_candidates": evidence})
            continue

        if label is None:
            continue
        matches.append((label_index, first[0] if first is not None else None,
                        last[0] if last is not None else None, {
            "string_id": label["string_id"], "status": "traced",
            "trace_evidence": [path_evidence, f"Label center to cable: {distance:.3f} drawing units."],
            **candidate, "transitions": transitions,
        }))

    # A cable can end inside a neighbouring string module. Resolve those
    # traces only after the unambiguous routes have claimed their modules.
    owner_by_module = {mid: route["string_id"] for _, _, _, route in matches
                       for mid in route["ordered_module_ids"]}
    polygons = {mid: poly for mid, poly in modules}
    resolved_handles = set()
    changed = True
    while changed:
        changed = False
        for issue in issues:
            if issue.get("declared_count") is None or not issue.get("string_id"):
                continue
            paths = issue.get("candidate_paths") or []
            if len(paths) != 1:
                continue
            path = paths[0]
            handle = path.get("source_line_handle")
            if not handle or handle in resolved_handles:
                continue
            bridge_hits = path.get("module_intersections") or []
            keep: list[Any] = []
            excluded: list[Any] = []
            for hit_record in bridge_hits:
                mid = hit_record["module_id"]
                if mid in owner_by_module:
                    excluded.append({"module_id": mid, "owner": owner_by_module[mid]})
                else:
                    keep.append(hit_record)
            if len(keep) != issue["declared_count"] or not keep:
                continue
            label_index = next((i for i, (_, label) in enumerate(labels)
                                if label["string_id"] == issue["string_id"]), None)
            if label_index is None or any(i == label_index for i, _, _, _ in matches):
                continue
            points = path.get("source_polyline_xy") or []
            if len(points) < 2:
                continue
            line = LineString(points)
            evidence = (f"DXF cable {handle}; excluded neighbourhood modules "
                        f"{[item['module_id'] for item in excluded]} already owned by other strings.")
            transitions = []
            for first_record, second_record in zip(keep, keep[1:]):
                a0, a1 = first_record["stations"]
                b0, b1 = second_record["stations"]
                if b0 <= a1:
                    continue
                section = substring(line, (a0 + a1) / 2, (b0 + b1) / 2)
                bent = section.length > Point(section.coords[0]).distance(Point(section.coords[-1])) + tolerance
                if bent or polygons[first_record["module_id"]].distance(
                        polygons[second_record["module_id"]] ) > width * 0.1:
                    transitions.append({"from": first_record["module_id"], "to": second_record["module_id"],
                                        "kind": "turn" if bent else "cross-gap", "evidence": evidence})
            terminals = path.get("terminal_handles") or []
            matches.append((label_index, terminals[0] if len(terminals) == 2 else None,
                            terminals[-1] if len(terminals) == 2 else None, {
                "string_id": issue["string_id"], "status": "traced",
                "direction_basis": path["direction_basis"],
                "direction_evidence": path["direction_evidence"],
                "trace_evidence": [evidence, "All modules are exclusively owned by this trace."],
                "ordered_module_ids": [hit_record["module_id"] for hit_record in keep],
                "source_line_handle": handle, "source_polyline_xy": points,
                "terminal_handles": terminals,
                "bridge_exclusions": excluded, "transitions": transitions,
            }))
            for hit_record in keep:
                owner_by_module[hit_record["module_id"]] = issue["string_id"]
            resolved_handles.add(handle)
            changed = True

    label_uses = Counter(i for i, _, _, _ in matches)
    terminal_uses = Counter(h for _, a, b, _ in matches for h in (a, b) if h is not None)
    component_uses = Counter(mid for _, _, _, route in matches for mid in route["ordered_module_ids"])
    inferred_routes = []

    # A margin-only ambiguity can be resolved when the cable's own nearest label
    # is free and every label competing inside its margin band is already owned by
    # a conflict-free trace. The geometry stays as traced; only the label binding
    # is inferred, so the route records that explicitly. The route never reuses a
    # terminal of an existing trace, which would otherwise invalidate that trace.
    if pending_bindings:
        claimed_labels = {i for i, first, last, route in matches
                          if label_uses[i] == 1
                          and not any(h is not None and terminal_uses[h] > 1 for h in (first, last))
                          and not any(component_uses[mid] > 1 for mid in route["ordered_module_ids"])}
        claimants = Counter(item["label_index"] for item in pending_bindings)
        module_claims = Counter(mid for item in pending_bindings
                                for mid in item["candidate"]["ordered_module_ids"])
        terminal_claims = Counter(h for item in pending_bindings
                                  for h in item["candidate"]["terminal_handles"] if h is not None)
        for item in pending_bindings:
            label_index = item["label_index"]
            terminals = item["candidate"]["terminal_handles"]
            competitors = item["competitors"]
            if label_uses[label_index] > 0 or claimants[label_index] > 1:
                continue
            if any(module_claims[mid] > 1 or component_uses[mid] for mid in item["candidate"]["ordered_module_ids"]):
                continue
            if any(terminal_uses[h] > 0 or terminal_claims[h] > 1 for h in terminals if h is not None):
                continue
            if not competitors or any(i not in claimed_labels for _, i in competitors):
                continue
            if any(abs(d - item["distance"]) <= tolerance for d, _ in competitors):
                continue
            label = labels[item["label_index"]][1]
            margin = item["competitors"][0][0] - item["distance"]
            competing = ", ".join(f"{labels[i][1]['string_id']} at {d:.1f}" for d, i in item["competitors"])
            label["match_evidence"] = {
                "method": "margin_only_claimed_competitors",
                "declared_count": label["expected_count"],
                "distance_to_cable": item["distance"],
                "margin": margin,
                "competitors": [
                    {"string_id": labels[i][1]["string_id"],
                     "expected_count": labels[i][1].get("expected_count"),
                     "distance_to_cable": d,
                     "source_ref": labels[i][1].get("source_ref")}
                    for d, i in item["competitors"]
                ],
            }
            inferred_routes.append({
                "string_id": label["string_id"], "status": "inferred",
                "trace_evidence": [
                    item["path_evidence"],
                    f"Label binding inferred: nearest label {label['string_id']} at {item['distance']:.1f} "
                    f"drawing units, competing labels {competing} (margin {margin:.1f} drawing units) are "
                    f"already owned by unambiguous traces."],
                **item["candidate"], "transitions": item["transitions"]})
            resolved_handles.add(item["handle"])
    if resolved_handles:
        issues[:] = [issue for issue in issues
                     if not any(path.get("source_line_handle") in resolved_handles
                                for path in issue.get("candidate_paths", []))]

    routes = []
    for i, first, last, route in matches:
        shared_modules = [mid for mid in route["ordered_module_ids"] if component_uses[mid] > 1]
        shared_terminals = [handle for handle in (first, last)
                            if handle is not None and terminal_uses[handle] > 1]
        if label_uses[i] > 1 or shared_terminals or shared_modules:
            issues.append({"description": f"Cable {route['source_line_handle']} shares a label, terminal, or module.",
                           "string_id": route["string_id"], "candidate_paths": [route],
                           "shared_entities": {
                               "label_handles": labels[i][1]["source_ref"]["entity_handles"] if label_uses[i] > 1 else [],
                               "terminal_handles": shared_terminals, "module_ids": shared_modules,
                           }})
        else:
            routes.append(route)
    return routes + inferred_routes + unlabeled


def parser_for():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drawing", type=Path)
    parser.add_argument("--layout", default="Model")
    parser.add_argument("--bounds", type=float, nargs=4, required=True, metavar=("XMIN", "YMIN", "XMAX", "YMAX"))
    parser.add_argument("--module-layer", required=True)
    parser.add_argument("--wire-layer", required=True)
    parser.add_argument("--label-layer", action="append", required=True, help="Label layer, repeatable")
    parser.add_argument("--terminal-blocks", nargs=2, metavar=("POSITIVE", "NEGATIVE"),
                        help="Terminal block names at cable ends; omit when the source has no terminal blocks")
    parser.add_argument("--label-distance", type=float,
                        help="Maximum label-to-cable distance; defaults to 1.5 module widths")
    parser.add_argument("--label-margin", type=float,
                        help="Minimum gap to the second-nearest cable; defaults to 0.25 module widths")
    parser.add_argument("--out-dir", type=Path, help="New directory for the manifest, topology, report and preview")
    parser.add_argument("--access-table-layer", help="Layer containing the access-table grid lines")
    parser.add_argument("--access-text-layer", action="append", default=[],
                        help="Additional access-table text layer, repeatable")
    parser.add_argument("--access-line-tolerance", type=float, default=0.05)
    parser.add_argument("--inverter-group", action="append", default=[], metavar="GROUP=INVERTER",
                        help="Explicit access-table group to inverter mapping, repeatable")
    return parser


def build_manifest(args):
    """Read one layout region and return its extraction manifest."""
    doc, audit = load_dxf_document(args.drawing)
    layout = doc.layout(args.layout)
    diagnostics = [{"kind": "dxf_audit", "message": item.message} for item in audit.errors]
    issues: list[Any] = []
    modules, wires, terminals, labels = inspect_view(layout, args, issues)
    if not modules or not wires:
        raise ValueError("Selected view must contain module outlines and cable polylines")
    label_ids = Counter(label["string_id"] for _, label in labels)
    if any(count > 1 for count in label_ids.values()):
        raise ValueError("Duplicate string IDs in selected view. Inspect repeated views or labels.")
    routes = match_routes(modules, wires, terminals, labels, args.terminal_blocks, issues,
                          args.label_distance, args.label_margin)
    label_entries = [label for _, label in labels]
    known = {label["string_id"] for label in label_entries}
    label_entries += [{"string_id": route["string_id"], "group_id": None, "expected_count": None,
                       "source_ref": {"layout": layout.name, "layer": args.wire_layer,
                                      "entity_handles": [route["source_line_handle"]]},
                       "evidence": f"Provisional string id for DXF cable {route['source_line_handle']}; "
                                   "no printed label."}
                      for route in routes if route["string_id"] not in known]
    incomplete = {issue.get("source_section") for issue in issues}
    manifest = {
        "source": {"name": args.drawing.name, **source_info(args.drawing),
                   "coordinate_frame": "drawing_xy", "layout": layout.name, "crop_xy": args.bounds,
                   "layer_roles": {"module": args.module_layer, "wire": args.wire_layer,
                                   "label": args.label_layer},
                   "insunits_code": doc.units, "audit_fix_count": len(audit.fixes),
                   "diagnostics": diagnostics,
                   "geometry_completeness": "partial" if "geometry" in incomplete else "complete",
                   "label_completeness": "partial" if "label" in incomplete else "complete",
                   "geometry_evidence": f"Closed component outlines in selected view on {args.module_layer}.",
                   "label_evidence": f"Original DXF string labels in selected view on {', '.join(args.label_layer)}."},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": handle, "polygon": [xy(p) for p in poly.exterior.coords[:-1]],
             "source_entity_handle": handle} for handle, poly in modules
        ]},
        "labels": label_entries, "routes": routes, "unresolved": issues,
    }
    return manifest


def run(args):
    x0, y0, x1, y1 = args.bounds
    if not (all(isfinite(v) for v in args.bounds) and x0 < x1 and y0 < y1):
        raise SystemExit("--bounds requires finite, ordered X and Y limits")
    if args.terminal_blocks is not None and len(set(args.terminal_blocks)) != 2:
        raise SystemExit("--terminal-blocks requires two distinct block names")
    if args.module_layer == args.wire_layer:
        raise SystemExit("Choose different module and cable layers")
    if args.access_text_layer and args.access_table_layer is None:
        raise SystemExit("--access-text-layer requires --access-table-layer")
    if args.inverter_group and args.access_table_layer is None:
        raise SystemExit("--inverter-group requires --access-table-layer")
    if not isfinite(args.access_line_tolerance) or args.access_line_tolerance <= 0:
        raise SystemExit("--access-line-tolerance must be finite and positive")
    for name, value in (("--label-distance", args.label_distance), ("--label-margin", args.label_margin)):
        if value is not None and (not isfinite(value) or value <= 0):
            raise SystemExit(f"{name} must be finite and positive")
    manifest = build_manifest(args)
    if args.access_table_layer is not None:
        region = {"region_id": args.layout, "layout": args.layout, "bounds": list(args.bounds),
                  "access": {"access_table_layer": args.access_table_layer,
                             "access_text_layer": args.access_text_layer,
                             "access_line_tolerance": args.access_line_tolerance,
                             "inverter_group": args.inverter_group}}
        apply_region_access(manifest, [read_region_access(args.drawing, region)])
    if args.out_dir is not None:
        try:
            args.out_dir.mkdir(parents=True)
        except FileExistsError:
            raise SystemExit("--out-dir must be a new directory") from None
        write_json(args.out_dir / "extraction_manifest.json", manifest)
        return 0
    json.dump(manifest, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
    print()
    return 0


def main():
    return run(parser_for().parse_args())


if __name__ == "__main__":
    sys.exit(main())
