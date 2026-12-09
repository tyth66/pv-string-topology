#!/usr/bin/env python3
"""Propose repairs for DXF cable candidates using locked routes and access-table rows."""

import argparse
from collections import Counter, defaultdict
import json
from math import dist
from pathlib import Path
import sys

from shapely.geometry import LineString, Polygon
from shapely.ops import substring

from compile_topology import compile_file, topology_output_paths, write_json
from extract_dxf_strings import polygon_width
from read_dxf_access_tables import apply_access_tables


def propose(manifest, access):
    planning = {label["string_id"]: label for label in manifest["labels"]}
    locked = {route["string_id"]: route for route in manifest["routes"]}
    owner = {mid: sid for sid, route in locked.items() for mid in route["ordered_module_ids"]}
    axes = {sid: LineString(route["source_polyline_xy"]) for sid, route in locked.items()}
    modules = {item["module_id"]: item for item in manifest["inventory"]["modules"]}
    table_rows = defaultdict(list)
    for table in access["tables"]:
        for row in table["rows"]:
            table_rows[row["string_id"]].append((table["group_id"], table["header_handle"], row))
    eligible = {sid: refs[0] for sid, refs in table_rows.items()
                if sid not in locked and len(refs) == 1 and len(refs[0][2]["count_candidates"]) == 1}

    proposals = []
    for issue in manifest["unresolved"]:
        ranking = issue.get("label_candidates", [])
        paths = issue.get("candidate_paths", [])
        if not ranking or len(paths) != 1 or "module_intersections" not in paths[0]:
            continue
        path, = paths
        excluded, stations = [], []
        for hit in path["module_intersections"]:
            mid = hit["module_id"]
            if mid not in owner:
                start, end = hit["stations"]
                stations.append((start, end, mid))
                continue
            panel = Polygon(modules[mid]["polygon"])
            sid = owner[mid]
            offset = hit["center_offset"]
            locked_offset = axes[sid].distance(panel.centroid)
            excluded.append({"module_id": mid, "owner": sid, "owner_line_handle": locked[sid]["source_line_handle"],
                             "candidate_center_offset": offset, "owner_center_offset": locked_offset})
        if not stations:
            continue
        stations.sort()
        if any(next_start <= end + 1e-6 for (_, end, _), (next_start, _, _) in zip(stations, stations[1:])):
            continue
        members = [mid for _, _, mid in stations]
        ranked = {candidate["string_id"] for candidate in ranking}
        possible = [sid for sid in ranked & eligible.keys()
                    if eligible[sid][2]["count_candidates"][0]["count"] == len(members)
                    and planning[sid]["expected_count"] == len(members)]
        if not possible and ranked <= locked.keys():
            groups = {planning[sid]["group_id"] for sid in ranked}
            if len(groups) == 1:
                possible = [sid for sid, (group_id, _, row) in eligible.items()
                            if sid not in planning and group_id in groups
                            and row["count_candidates"][0]["count"] == len(members)]
        if len(possible) != 1:
            continue
        sid, = possible
        group, header, row = eligible[sid]
        proposals.append({
            "source_line_handle": path["source_line_handle"], "string_id": sid, "group_id": group,
            "source_polyline_xy": path["source_polyline_xy"], "terminal_handles": path["terminal_handles"],
            "direction_basis": path.get("direction_basis", "canonical"),
            "direction_evidence": path.get("direction_evidence"),
            "ordered_module_ids": members, "excluded_bridge_intersections": excluded,
            "member_center_stations": [{"module_id": mid, "station": (start + end) / 2}
                                       for start, end, mid in stations],
            "label_candidates": ranking, "table_header_handle": header, "table_row": row,
            "label_in_plan": sid in planning,
        })
    label_uses = Counter(p["string_id"] for p in proposals)
    module_uses = Counter(mid for p in proposals for mid in p["ordered_module_ids"])
    return {p["source_line_handle"]: p for p in proposals
            if label_uses[p["string_id"]] == 1 and all(module_uses[mid] == 1 for mid in p["ordered_module_ids"])}


def apply_review(manifest, access, accepted, proposals, inverter_groups=None, source=None):
    tables = access["tables"]
    refs = {"layout": access["layout"], "layer": access["table_layer"]}
    remaining = [issue for issue in manifest["unresolved"]
                 if not any(path["source_line_handle"] in accepted for path in issue.get("candidate_paths", []))]
    manifest["unresolved"] = remaining
    outlines = {p["module_id"]: Polygon(p["polygon"]) for p in manifest["inventory"]["modules"]}
    for handle in accepted:
        proposal = proposals[handle]
        sid, row = proposal["string_id"], proposal["table_row"]
        terminals = proposal["terminal_handles"]
        evidence = f"Reviewed cable {handle}, terminals {terminals}, and access-table row {row['label_handle']}."
        if not proposal["label_in_plan"]:
            manifest["labels"].append({
                "string_id": sid, "group_id": proposal["group_id"], "label_text": row["label_text"],
                "expected_count": row["count_candidates"][0]["count"], "evidence": evidence,
                "source_ref": {**refs, "entity_handles": [row["label_handle"]]},
            })
        line = LineString(proposal["source_polyline_xy"])
        transitions = []
        stations = proposal["member_center_stations"]
        for start, end in zip(stations, stations[1:]):
            a, b = start["module_id"], end["module_id"]
            first, second = outlines[a], outlines[b]
            tolerance = polygon_width(first) * 0.01
            section = substring(line, start["station"], end["station"])
            bend = section.length > dist(section.coords[0], section.coords[-1]) + tolerance
            if bend or first.distance(second) > tolerance * 10:
                transitions.append({"from": a, "to": b, "kind": "turn" if bend else "cross-gap",
                                    "evidence": evidence})
        manifest["routes"].append({
            "string_id": sid, "status": "inferred",
            "trace_evidence": [evidence], "transitions": transitions,
            "bridge_exclusions": proposal["excluded_bridge_intersections"],
            **{key: proposal[key] for key in (
                "source_line_handle", "terminal_handles", "source_polyline_xy", "ordered_module_ids",
                "direction_basis", "direction_evidence",
            )},
        })
    apply_access_tables(manifest, tables, access["unresolved"], access["layout"], access["table_layer"],
                        source=source, inverter_groups=inverter_groups)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path, help="Raw DXF manifest before joining the access table")
    parser.add_argument("access", type=Path, help="read_dxf_access_tables.py output from the same DXF")
    parser.add_argument("--accept", nargs="+", metavar="CABLE", help="Cable handles reviewed against the source")
    parser.add_argument("--out-dir", type=Path, help="New directory for the reviewed topology")
    args = parser.parse_args()
    if (args.accept is None) != (args.out_dir is None):
        parser.error("--accept and --out-dir are used together")
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    access = json.loads(args.access.read_text(encoding="utf-8"))
    if (manifest["source"]["sha256"] != access["source"]["sha256"]
            or manifest["source"]["layout"] != access["layout"] or "access_tables" in manifest["source"]):
        parser.error("Use the raw manifest and table export from the same DXF and layout")
    proposals = propose(manifest, access)
    if args.accept is None:
        print(json.dumps({"proposals": list(proposals.values())}, ensure_ascii=False, indent=2))
        return 0
    accepted = list(dict.fromkeys(args.accept))
    if missing := set(accepted) - proposals.keys():
        parser.error("No unique proposal for: " + ", ".join(sorted(missing)))
    try:
        args.out_dir.mkdir(parents=True)
    except FileExistsError:
        parser.error("--out-dir must be a new directory")
    apply_review(manifest, access, accepted, proposals)
    path = args.out_dir / "extraction_manifest.json"
    write_json(path, manifest)
    return compile_file(path, topology_output_paths(args.out_dir))


if __name__ == "__main__":
    sys.exit(main())
