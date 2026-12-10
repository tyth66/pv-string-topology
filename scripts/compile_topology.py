#!/usr/bin/env python3
"""Compile a source-evidence manifest into PV string topology; no image recognition."""
import argparse
from collections import Counter, defaultdict
from html import escape
import json
import math
from pathlib import Path
import sys


class ManifestError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise ManifestError(message)


def obj(value, where):
    require(isinstance(value, dict), f"{where}: expected object")
    return value


def arr(value, where):
    require(isinstance(value, list), f"{where}: expected array")
    return value


def nonempty(value):
    return isinstance(value, str) and bool(value.strip())


def text_id(value, where):
    require(nonempty(value), f"{where}: expected nonempty string")
    return value


def integer(value, where, minimum=1):
    require(type(value) is int and value >= minimum, f"{where}: expected integer >= {minimum}")
    return value


def number(value, where):
    require(type(value) in (int, float) and math.isfinite(value), f"{where}: expected finite number")
    return float(value)


def pair(value, where):
    require(isinstance(value, list) and len(value) == 2, f"{where}: expected pair")
    return [number(x, where) for x in value]


def triple(value, where):
    require(isinstance(value, list) and len(value) == 3, f"{where}: expected [row, from, to]")
    return [integer(x, where) for x in value]


def polygon_centroid(poly, where):
    # Translate first to improve numerical behavior for large CAD offsets.
    ox, oy = poly[0]
    points = [(x - ox, y - oy) for x, y in poly]
    area2 = cx = cy = 0.0
    for (x1, y1), (x2, y2) in zip(points, points[1:] + points[:1]):
        a = x1 * y2 - x2 * y1
        area2 += a
        cx += (x1 + x2) * a
        cy += (y1 + y2) * a
    require(math.isfinite(area2) and abs(area2) > 1e-12, f"{where}: zero/invalid polygon area")
    center = [ox + cx / (3 * area2), oy + cy / (3 * area2)]
    require(all(math.isfinite(x) for x in center), f"{where}: invalid polygon centroid")
    return center


def bounds(values, where):
    result = [pair(v, where) for v in arr(values, where)]
    require(result and all(a < b for a, b in result), f"{where}: empty or nonpositive intervals")
    ordered = sorted(result)
    require(all(a[1] <= b[0] for a, b in zip(ordered, ordered[1:])), f"{where}: overlapping intervals")
    return result


def inverter_options(group_devices, string_devices):
    if len(string_devices) == 1 and (not group_devices or string_devices <= group_devices):
        return string_devices
    return group_devices | string_devices


def electrical_topology(source, labels, strings, unresolved):
    inverters, mppts, assignments = {}, {}, []
    device_refs = defaultdict(list)
    terminals = defaultdict(list)
    terminal_conflicts = []
    connected_mppts = set()
    by_group = defaultdict(set)
    candidate_groups = defaultdict(set)
    pending_access = set()
    pending_terminals = defaultdict(set)
    for index, claim in enumerate(arr(source.get("inverter_groups", []), "source.inverter_groups")):
        claim = obj(claim, f"source.inverter_groups[{index}]")
        gid = text_id(claim.get("group_id"), "source.inverter_groups.group_id")
        iid = text_id(claim.get("inverter_id"), "source.inverter_groups.inverter_id")
        refs = arr(claim.get("source_refs"), "source.inverter_groups.source_refs")
        require(refs and all(isinstance(ref, dict) and ref for ref in refs), f"{iid}: inverter source evidence required")
        by_group[gid].add(iid)
        device = inverters.setdefault(iid, {"inverter_id": iid, "source_refs": []})
        for ref in refs:
            if ref not in device["source_refs"]:
                device["source_refs"].append(ref)
            if ref not in device_refs[gid, iid]:
                device_refs[gid, iid].append(ref)
    declared_devices = {}
    for string in strings:
        sid = string["string_id"]
        declared = defaultdict(list)
        for index, claim in enumerate(arr(labels[sid].get("inverter_claims", []), f"{sid}.inverter_claims")):
            claim = obj(claim, f"{sid}.inverter_claims[{index}]")
            iid = text_id(claim.get("inverter_id"), f"{sid}.inverter_claims[{index}].inverter_id")
            ref = obj(claim.get("source_ref"), f"{sid}.inverter_claims[{index}].source_ref")
            require(ref, f"{sid}/{iid}: inverter source evidence required")
            if ref not in declared[iid]:
                declared[iid].append(ref)
        declared_devices[sid] = declared
        for iid, refs in declared.items():
            device = inverters.setdefault(iid, {"inverter_id": iid, "source_refs": []})
            for ref in refs:
                if ref not in device["source_refs"]:
                    device["source_refs"].append(ref)
    scoped_devices = any(declared_devices[sid] for sid in declared_devices)
    for index, entry in enumerate(arr(source.get("mppt_inventory", []), "source.mppt_inventory")):
        entry = obj(entry, f"source.mppt_inventory[{index}]")
        iid = text_id(entry.get("inverter_id"), "source.mppt_inventory.inverter_id")
        mppt = text_id(entry.get("mppt"), "source.mppt_inventory.mppt")
        ref = obj(entry.get("source_ref"), "source.mppt_inventory.source_ref")
        require(iid in inverters and ref, f"{iid}/{mppt}: known inverter and original evidence required")
        port = mppts.setdefault((iid, mppt), {"inverter_id": iid, "mppt": mppt, "source_refs": []})
        if ref not in port["source_refs"]:
            port["source_refs"].append(ref)
    for issue in unresolved:
        if issue.get("kind") == "access_evidence":
            candidates = issue.get("candidate_string_ids", [])
            pending_access.update(candidates)
            if terminal := issue.get("terminal"):
                for sid in candidates:
                    pending_terminals[sid].add(text_id(terminal, "unresolved.terminal"))
        if "candidate_group_ids" in issue and "string_id" in issue:
            candidate_groups[text_id(issue["string_id"], "unresolved.string_id")].update(
                text_id(value, "unresolved.candidate_group_ids[]")
                for value in arr(issue["candidate_group_ids"], "unresolved.candidate_group_ids"))
    for string in strings:
        sid, gid = string["string_id"], string["group_id"]
        declared = declared_devices[sid]
        choices = by_group.get(gid, set())
        options = inverter_options(choices, set(declared))
        inverter = next(iter(options)) if len(options) == 1 else None
        inverter_refs = []
        if inverter is not None:
            for ref in [*device_refs.get((gid, inverter), ()), *declared.get(inverter, ())]:
                if ref not in inverter_refs:
                    inverter_refs.append(ref)
        access = obj(labels[sid].get("electrical_assignment", {}), f"{sid}.electrical_assignment")
        claims = arr(access.get("claims", []), f"{sid}.electrical_assignment.claims")
        for index, claim in enumerate(claims):
            obj(claim, f"{sid}.electrical_assignment.claims[{index}]")
            if claim.get("mppt") is not None:
                text_id(claim["mppt"], f"{sid}.electrical_assignment.claims[{index}].mppt")
            if claim.get("source_ref") is not None:
                obj(claim["source_ref"], f"{sid}.electrical_assignment.claims[{index}].source_ref")
        if access.get("mppt") is not None:
            text_id(access["mppt"], f"{sid}.electrical_assignment.mppt")
        if access.get("status") is not None:
            require(access["status"] in ("confirmed", "conflict", "unknown"),
                    f"{sid}.electrical_assignment.status is invalid")
        mppt = access.get("mppt")
        evidence = [claim for claim in claims if mppt and claim.get("mppt") == mppt and claim.get("source_ref")]
        confirmed = inverter is not None and access.get("status") == "confirmed" and bool(evidence)
        status = "confirmed" if confirmed else "inverter_unknown" if inverter is None else (
            "conflict" if access.get("status") == "conflict" else
            "ambiguous" if sid in pending_access or any(claim.get("mppt") for claim in claims) else "not_stated")
        if confirmed:
            key = inverter, mppt
            connected_mppts.add(key)
            port = mppts.setdefault(key, {"inverter_id": inverter, "mppt": mppt, "source_refs": []})
            for claim in evidence:
                ref = claim.get("mppt_source_ref", claim["source_ref"])
                if ref not in port["source_refs"]:
                    port["source_refs"].append(ref)
        candidates = (options
                      | {iid for group in candidate_groups[sid] for iid in by_group.get(group, ())})
        declared_terminals = {text_id(claim["terminal"], f"{sid}.electrical_assignment.claims.terminal")
                              for claim in evidence if confirmed and claim.get("terminal") is not None}
        terminal = access.get("terminal") if confirmed else None
        if terminal is not None:
            declared_terminals.add(text_id(terminal, f"{sid}.electrical_assignment.terminal"))
        unbound_terminals = set(pending_terminals[sid])
        if not confirmed:
            unbound_terminals.update(text_id(claim["terminal"], f"{sid}.electrical_assignment.claims.terminal")
                                     for claim in claims if claim.get("terminal") is not None)
        terminal_status = ("conflict" if len(declared_terminals) > 1 else "confirmed" if terminal is not None
                           else "unresolved" if declared_terminals or unbound_terminals else "not_stated")
        assignment = {
            "string_id": sid, "inverter_id": inverter, "mppt": mppt if confirmed else None,
            "terminal": terminal if terminal_status == "confirmed" else None, "status": status,
            "terminal_status": terminal_status,
            "candidate_terminals": (sorted(declared_terminals | unbound_terminals)
                                    if terminal_status in ("conflict", "unresolved") else []),
            "candidate_inverter_ids": sorted(candidates) if inverter is None else [],
            "candidate_mppts": sorted({claim["mppt"] for claim in claims if claim.get("mppt")}) if not confirmed else [],
            "claims": claims,
        }
        if scoped_devices:
            assignment["inverter_refs"] = inverter_refs
        assignments.append(assignment)
        if terminal_status == "conflict":
            terminal_conflicts.append({
                "description": f"{sid}: source claims disagree on the terminal for {inverter}/{mppt}.",
                "reason": "conflicting_string_terminals", "string_id": sid, "inverter_id": inverter, "mppt": mppt,
                "candidate_terminals": sorted(declared_terminals),
                "source_refs": [claim.get("terminal_source_ref") or claim["source_ref"]
                                for claim in evidence if claim.get("terminal") is not None],
            })
        if terminal_status in ("confirmed", "conflict"):
            for claimed_terminal in sorted(declared_terminals):
                terminals[inverter, mppt, claimed_terminal].append(assignment)
    string_terminal_conflict_count = len(terminal_conflicts)
    for (inverter, mppt, terminal), contenders in terminals.items():
        if len(contenders) < 2:
            continue
        ids = sorted(row["string_id"] for row in contenders)
        terminal_conflicts.append({
            "description": f"{inverter}/{mppt}/{terminal}: multiple strings claim the same terminal: {', '.join(ids)}.",
            "reason": "duplicate_electrical_terminal", "inverter_id": inverter, "mppt": mppt,
            "terminal": terminal, "candidate_string_ids": ids,
            "source_refs": [
                claim.get("terminal_source_ref") or claim["source_ref"]
                for row in contenders for claim in row["claims"]
                if claim.get("mppt") == mppt and claim.get("terminal") == terminal and claim.get("source_ref")
            ],
        })
        for row in contenders:
            row.update(terminal=None, terminal_status="conflict",
                       candidate_terminals=sorted({terminal, *row["candidate_terminals"]}))
    summary = {"inverter_count": len(inverters), "identified_mppt_count": len(mppts),
               "confirmed_mppt_count": len(connected_mppts),
               "strings_with_confirmed_inverter": sum(a["inverter_id"] is not None for a in assignments),
               "strings_with_confirmed_mppt": sum(a["mppt"] is not None for a in assignments),
               "strings_with_confirmed_terminal": sum(a["terminal"] is not None for a in assignments),
               "terminal_conflict_count": len(terminal_conflicts),
               "string_terminal_conflict_count": string_terminal_conflict_count,
               "duplicate_terminal_conflict_count": len(terminal_conflicts) - string_terminal_conflict_count,
               "terminal_status_counts": dict(sorted(Counter(a["terminal_status"] for a in assignments).items())),
               "assignment_status_counts": dict(sorted(Counter(a["status"] for a in assignments).items()))}
    return {"inverters": list(inverters.values()), "mppts": list(mppts.values()),
            "string_connections": assignments}, summary, terminal_conflicts


def compile_manifest(manifest):
    m = obj(manifest, "manifest")
    require(m.get("document_type") != "pv_topology_manifest",
            "Use the original compiler input indexed as audit_manifest for this publication.")
    require(m.get("schema_version") == "1.0", "unsupported schema_version; use 1.0")
    source = obj(m.get("source"), "source")
    text_id(source.get("name"), "source.name")
    frame = source.get("coordinate_frame")
    require(frame in ("image_px", "drawing_xy"), "source.coordinate_frame must be image_px or drawing_xy")
    diagnostics = arr(source.get("diagnostics", []), "source.diagnostics")
    for index, entry in enumerate(diagnostics):
        entry = obj(entry, f"source.diagnostics[{index}]")
        text_id(entry.get("message"), f"source.diagnostics[{index}].message")
        if entry.get("kind") is not None:
            text_id(entry["kind"], f"source.diagnostics[{index}].kind")
    errors, review = [], []
    for k in ("geometry", "label"):
        completeness = source.get(k + "_completeness")
        require(completeness in ("complete", "partial", "unknown"), f"source.{k}_completeness invalid")
        if completeness != "complete":
            review.append(f"source {k} completeness: {completeness}")
        if not nonempty(source.get(k + "_evidence")):
            review.append(f"source {k}: independent observation evidence missing")
    size = source.get("image_size_px")
    if size is not None:
        require(frame == "image_px" and isinstance(size, list) and len(size) == 2, "invalid image_size_px")
        size = [integer(v, "image_size_px") for v in size]
    inv = obj(m.get("inventory"), "inventory")
    mode = inv.get("type")
    require(mode in ("grid", "explicit"), "inventory.type must be grid or explicit")
    modules, grid_index, geometry_keys = {}, {}, {}
    prefix = inv.get("id_prefix", "")
    require(isinstance(prefix, str), "inventory.id_prefix must be string")

    def grid_id(r, c):
        return f"{prefix}R{r:02d}C{c:02d}"

    def add_module(mid, poly, center, row=None, col=None, source_ref=None):
        if mid in modules:
            errors.append(f"duplicate module ID: {mid}")
            return
        require(len(poly) >= 3 and len({tuple(p) for p in poly}) >= 3, f"{mid}: invalid polygon")
        calculated = polygon_centroid(poly, mid)
        center = calculated if center is None else center
        xs, ys = zip(*poly)
        bbox = [min(xs), min(ys), max(xs), max(ys)]
        if not (bbox[0] <= center[0] <= bbox[2] and bbox[1] <= center[1] <= bbox[3]):
            errors.append(f"{mid}: center outside geometry bounding box")
        if size and (bbox[0] < 0 or bbox[1] < 0 or bbox[2] > size[0] or bbox[3] > size[1]):
            errors.append(f"{mid}: geometry outside source image")
        key = ((source_ref or {}).get("layout"), tuple(sorted(set(tuple(p) for p in poly))))
        if key in geometry_keys:
            errors.append(f"duplicate module geometry: {geometry_keys[key]}, {mid}")
        geometry_keys[key] = mid
        if row is not None:
            if (row, col) in grid_index:
                errors.append(f"duplicate row/column: {grid_index[row, col]}, {mid}")
            grid_index[row, col] = mid
        modules[mid] = {"row": row, "column": col, "polygon": poly, "bbox": bbox,
                        "center": center, "string_id": None, "group_id": None, "series_index": None}
        if source_ref is not None:
            modules[mid]["source_ref"] = source_ref

    if mode == "grid":
        rb = bounds(inv.get("row_bounds"), "row_bounds")
        cb = bounds(inv.get("column_bounds"), "column_bounds")
        for entry in arr(inv.get("occupied_runs"), "occupied_runs"):
            r, a, b = triple(entry, "occupied_runs")
            require(r <= len(rb) and a <= b <= len(cb), f"invalid occupied run: {entry}")
            for c in range(a, b + 1):
                x0, x1 = cb[c - 1]
                y0, y1 = rb[r - 1]
                add_module(grid_id(r, c), [[x0,y0],[x1,y0],[x1,y1],[x0,y1]], None, r, c)
    else:
        for entry in arr(inv.get("modules"), "inventory.modules"):
            entry = obj(entry, "module")
            mid = text_id(entry.get("module_id"), "module_id")
            require(("polygon" in entry) != ("bbox" in entry), f"{mid}: provide polygon or bbox, not both")
            if "polygon" in entry:
                poly = [pair(p, mid) for p in arr(entry["polygon"], mid)]
                if len(poly) > 1 and poly[-1] == poly[0]:
                    poly.pop()
            else:
                bb = arr(entry["bbox"], mid)
                require(len(bb) == 4, f"{mid}: bbox requires 4 numbers")
                x0, y0, x1, y1 = [number(v, mid) for v in bb]
                require(x0 < x1 and y0 < y1, f"{mid}: invalid bbox")
                poly = [[x0,y0],[x1,y0],[x1,y1],[x0,y1]]
            r, c = entry.get("row"), entry.get("column")
            require((r is None) == (c is None), f"{mid}: row/column must be provided together")
            if r is not None:
                r, c = integer(r, mid), integer(c, mid)
            center = None if entry.get("center") is None else pair(entry["center"], mid)
            add_module(mid, poly, center, r, c, entry.get("source_ref"))
    if not modules:
        review.append("no modules in independent inventory")

    labels = {}
    unknown_counts = []
    for raw in arr(m.get("labels"), "labels"):
        l = obj(raw, "label")
        sid = text_id(l.get("string_id"), "label.string_id")
        if sid in labels:
            errors.append(f"duplicate string label ID: {sid}")
            continue
        count = l.get("expected_count")
        if count is None:
            unknown_counts.append(sid)
        else:
            integer(count, f"{sid}.expected_count")
        gid = l.get("group_id")
        if gid is None:
            review.append(f"{sid}: group ID unknown")
        else:
            text_id(gid, f"{sid}.group_id")
        for field in ("label_text", "evidence"):
            if not nonempty(l.get(field)):
                review.append(f"{sid}: label {field} missing")
        labels[sid] = dict(l, expected_count=count, group_id=gid)
    if unknown_counts:
        review.append(f"{len(unknown_counts)} string labels have no verified declared count")
    if not labels:
        review.append("no independently observed labels")
    if (source["geometry_completeness"] == source["label_completeness"] == "complete"
            and labels and all(l["expected_count"] is not None for l in labels.values())):
        n_expected = sum(l["expected_count"] for l in labels.values())
        if n_expected != len(modules):
            errors.append(f"independent inventory {len(modules)} != sum of label counts {n_expected}")

    by_string, claims = {}, defaultdict(list)
    for raw in arr(m.get("routes"), "routes"):
        route = obj(raw, "route")
        sid = text_id(route.get("string_id"), "route.string_id")
        if sid not in labels:
            errors.append(f"route without independently observed label: {sid}")
            continue
        if sid in by_string:
            errors.append(f"duplicate route for {sid}")
            continue
        status = route.get("status")
        require(status in ("traced", "inferred", "membership_only", "partial"), f"{sid}: invalid route status")
        if status != "traced":
            review.append(f"{sid}: {status}")
        ev = route.get("trace_evidence", [])
        if not isinstance(ev, list) or not ev or not all(nonempty(v) for v in ev):
            review.append(f"{sid}: trace evidence missing or invalid")
        ordered = status in ("traced", "inferred")
        direction = route.get("direction_basis") if ordered else None
        if ordered:
            require(("row_runs" in route) != ("ordered_module_ids" in route) and "member_ids" not in route,
                    f"{sid}: provide exactly one ordered path representation")
            require(direction in ("canonical", "source_direction", "verified_polarity"), f"{sid}: invalid direction_basis")
            if direction != "canonical" and not nonempty(route.get("direction_evidence")):
                review.append(f"{sid}: claimed direction/polarity has no supporting evidence")
            if "row_runs" in route:
                require(mode == "grid", f"{sid}: row_runs requires grid inventory")
                ids = []
                for entry in arr(route["row_runs"], f"{sid}.row_runs"):
                    r, a, b = triple(entry, f"{sid}.row_runs")
                    require(r <= len(rb) and a <= len(cb) and b <= len(cb), f"{sid}: row run outside grid {entry}")
                    step = 1 if b >= a else -1
                    ids.extend(grid_id(r,c) for c in range(a,b+step,step))
            else:
                ids = arr(route["ordered_module_ids"], f"{sid}.ordered_module_ids")
        else:
            require("ordered_module_ids" not in route and "row_runs" not in route, f"{sid}: unordered route cannot declare edges")
            ids = arr(route.get("member_ids"), f"{sid}.member_ids")
        ids = [text_id(v, f"{sid}.member ID") for v in ids]
        if not ids:
            review.append(f"{sid}: no known members")
        route_valid = True
        repeated = [v for v, n in Counter(ids).items() if n > 1]
        if repeated:
            errors.append(f"{sid}: repeated nodes: {repeated}")
            route_valid = False
        unknown = [v for v in ids if v not in modules]
        if unknown:
            errors.append(f"{sid}: nodes absent from geometry inventory: {unknown}")
            route_valid = False
        expected = labels[sid]["expected_count"]
        if expected is not None and len(ids) != expected:
            if status == "partial" and len(ids) < expected:
                review.append(f"{sid}: only {len(ids)} of {expected} members known")
            else:
                errors.append(f"{sid}: observed count {len(ids)} != expected {expected}")
                route_valid = False
        edges = list(zip(ids, ids[1:])) if ordered and route_valid else []
        edge_keys = {frozenset(e) for e in edges}
        transition_records = arr(route.get("transitions", []), f"{sid}.transitions")
        transition_keys = set()
        for t in transition_records:
            t = obj(t, f"{sid}.transition")
            a = text_id(t.get("from"), f"{sid}.transition.from")
            b = text_id(t.get("to"), f"{sid}.transition.to")
            key = frozenset((a,b))
            if key not in edge_keys or key in transition_keys:
                errors.append(f"{sid}: transition not a unique consecutive edge: {a} -> {b}")
            elif nonempty(t.get("kind")) and nonempty(t.get("evidence")):
                transition_keys.add(key)
            else:
                review.append(f"{sid}: transition lacks kind/evidence: {a} -> {b}")
        for a,b in edges:
            ma, mb = modules[a], modules[b]
            if ma["row"] is not None and mb["row"] is not None:
                same_run = ma["row"] == mb["row"] and abs(ma["column"] - mb["column"]) == 1
                if not same_run and frozenset((a,b)) not in transition_keys:
                    review.append(f"{sid}: special transition lacks evidence: {a} -> {b}")
        members = list(dict.fromkeys(v for v in ids if v in modules))
        for index, mid in enumerate(ids, 1):
            if mid in modules:
                claims[mid].append((sid, index if ordered and route_valid else None))
        by_string[sid] = {
            "string_id": sid, "group_id": labels[sid]["group_id"], "status": status,
            "expected_count": expected, "module_count": len(members), "member_ids": members,
            "ordered_module_ids": ids if ordered and route_valid else None,
            "edges": [list(e) for e in edges], "edge_semantics": "undirected_series_adjacency",
            "direction_basis": direction, "direction_evidence": route.get("direction_evidence"),
            "trace_evidence": ev, "transitions": transition_records,
            "bridge_exclusions": route.get("bridge_exclusions", []),
            "label_text": labels[sid].get("label_text"), "label_evidence": labels[sid].get("evidence"),
        }
        if "raster_trace" in route:
            by_string[sid]["raster_trace"] = route["raster_trace"]
    for sid, label in labels.items():
        if sid not in by_string:
            review.append(f"{sid}: no route")
            by_string[sid] = {
                "string_id": sid, "group_id": label["group_id"], "status": "unresolved",
                "expected_count": label["expected_count"], "module_count": 0, "member_ids": [],
                "ordered_module_ids": None, "edges": [], "edge_semantics": "undirected_series_adjacency",
                "direction_basis": None, "direction_evidence": None, "trace_evidence": [], "transitions": [],
                "label_text": label.get("label_text"), "label_evidence": label.get("evidence"),
            }
    conflicts = []
    group_counts = Counter()
    for mid, memberships in claims.items():
        if len(memberships) > 1:
            conflicts.append(mid)
            modules[mid]["candidate_string_ids"] = sorted(set(sid for sid,_ in memberships))
            errors.append(f"{mid}: repeated/conflicting memberships: {memberships}")
        else:
            sid, index = memberships[0]
            gid = labels[sid]["group_id"]
            modules[mid].update(string_id=sid, group_id=gid, series_index=index)
            if gid is not None:
                group_counts[gid] += 1
    unassigned = [mid for mid in modules if mid not in claims]
    if unassigned:
        review.append(f"{len(unassigned)} inventory modules unassigned")
    unresolved = list(arr(m.get("unresolved"), "unresolved"))
    for issue in unresolved:
        text_id(obj(issue, "unresolved issue").get("description"), "unresolved.description")
    if unresolved:
        review.append(f"{len(unresolved)} explicitly unresolved source issues")
    strings = [by_string[sid] for sid in labels]
    electrical = None
    if ("inverter_groups" in source
            or any("electrical_assignment" in label or label.get("inverter_claims") for label in labels.values())):
        electrical, electrical_summary, terminal_conflicts = electrical_topology(source, labels, strings, unresolved)
        unresolved.extend(terminal_conflicts)
        review.extend(issue["description"] for issue in terminal_conflicts)
    edge_count = sum(len(s["edges"]) for s in strings)
    summary = {
        "module_count": len(modules), "assigned_module_count": len(modules)-len(unassigned)-len(conflicts),
        "string_count": len(labels), "group_count": len({l["group_id"] for l in labels.values() if l["group_id"] is not None}),
        "group_module_counts": dict(sorted(group_counts.items())), "series_edge_count": edge_count,
        "conflicting_module_count": len(conflicts), "unassigned_module_count": len(unassigned),
        "traced_string_count": sum(s["status"] == "traced" for s in strings),
        "unresolved_issue_count": len(unresolved), "source_diagnostic_count": len(diagnostics),
    }
    structurally_complete = (not errors and not unassigned and not conflicts
                             and all(s["ordered_module_ids"] for s in strings))
    if structurally_complete and edge_count != len(modules)-len(labels):
        errors.append("complete topology violates E = N - S")
    validation_status = "invalid" if errors else "review_required" if review else "complete"
    report = {"status": validation_status, "summary": summary, "errors": errors, "review_items": review,
              "limitations": "Structural validation only. Verify labels, inventory, path evidence and all crossings against source. No field wiring, polarity, MPPT, or world-coordinate verification."}
    if diagnostics:
        report["source_diagnostics"] = diagnostics
    if unknown_counts:
        report["strings_without_verified_declared_count"] = unknown_counts
    topology = {"schema_version": "1.0", "source": source, "validation_status": validation_status,
                "edge_semantics": "undirected_series_adjacency", "summary": summary,
                "labels": list(labels.values()), "modules": modules, "strings": strings,
                "unassigned_module_ids": unassigned, "conflicting_module_ids": conflicts, "unresolved": unresolved}
    if electrical is not None:
        topology["electrical_topology"], report["electrical_summary"] = electrical, electrical_summary
    return topology, report


def render_svg(t):
    modules = t["modules"]
    if not modules:
        return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 100"><text x="10" y="30">No modules</text></svg>\n'
    source = t["source"]
    shifts = {}
    layouts = defaultdict(list)
    for mid, module in modules.items():
        layouts[module.get("source_ref", {}).get("layout")].append(mid)
    if len(layouts) > 1:
        right = 0
        for ids in layouts.values():
            left = min(modules[mid]["bbox"][0] for mid in ids)
            width = max(modules[mid]["bbox"][2] for mid in ids) - left
            shifts.update({mid: right - left for mid in ids})
            right += width * 1.1
    minx = min(m["bbox"][0] + shifts.get(mid, 0) for mid, m in modules.items())
    miny = min(m["bbox"][1] for m in modules.values())
    maxx = max(m["bbox"][2] + shifts.get(mid, 0) for mid, m in modules.items())
    maxy = max(m["bbox"][3] for m in modules.values())
    if source.get("image_size_px"):
        minx, miny = 0, 0
        maxx, maxy = source["image_size_px"]
    width, height = maxx-minx, maxy-miny
    size = sorted(min(m["bbox"][2]-m["bbox"][0],m["bbox"][3]-m["bbox"][1]) for m in modules.values())
    u = max(size[len(size)//2], 1e-6)
    margin = 0.6*u
    def xy(mid, p):
        return (p[0]+shifts.get(mid, 0)-minx, (maxy-p[1]) if source["coordinate_frame"] == "drawing_xy" else p[1]-miny)
    def fmt(v):
        return f"{v:.8g}"
    def esc(v):
        return escape(str(v), quote=True)
    parts = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="{fmt(-margin)} {fmt(-margin)} {fmt(width+2*margin)} {fmt(height+2*margin)}">',
             '<title>PV string topology: schematic, not cable geometry</title>',
             f'<desc>{esc(t["validation_status"])}, {len(modules)} inventory modules. Gray: unassigned; magenta: conflict.</desc>',
             f'<rect x="{fmt(-margin)}" y="{fmt(-margin)}" width="{fmt(width+2*margin)}" height="{fmt(height+2*margin)}" fill="#fff"/>']
    groups = sorted({s["group_id"] for s in t["strings"] if s["group_id"] is not None})
    group_hue = {g:(i*137.508+45)%360 for i,g in enumerate(groups)}
    colors = {}
    for i,s in enumerate(t["strings"]):
        h = group_hue.get(s["group_id"], 210)
        colors[s["string_id"]] = (f'hsl({h:.1f},65%,{72+(i%3)*5}%)', f'hsl({h:.1f},65%,28%)')
    for mid,m in modules.items():
        conflict = "candidate_string_ids" in m
        fill, stroke = ("#f0a", "#a05") if conflict else colors.get(m["string_id"], ("#ddd", "#777"))
        points = ' '.join(f'{fmt(x)},{fmt(y)}' for x,y in (xy(mid, p) for p in m["polygon"]))
        title = f'{mid} | {m["string_id"] or "unassigned/conflict"} | index={m["series_index"]}'
        parts.append(f'<polygon points="{points}" fill="{fill}" stroke="{stroke}" stroke-width="{fmt(u*.025)}"><title>{esc(title)}</title></polygon>')
    for s in t["strings"]:
        _, stroke = colors[s["string_id"]]
        for a,b in s["edges"]:
            x1,y1 = xy(a, modules[a]["center"]); x2,y2 = xy(b, modules[b]["center"])
            dash = f' stroke-dasharray="{fmt(u*.15)} {fmt(u*.1)}"' if s["status"] == "inferred" else ""
            parts.append(f'<line x1="{fmt(x1)}" y1="{fmt(y1)}" x2="{fmt(x2)}" y2="{fmt(y2)}" stroke="{stroke}" stroke-width="{fmt(u*.06)}"{dash}><title>{esc(s["string_id"]+": "+a+" - "+b)}</title></line>')
    for s in t["strings"]:
        ids = s["ordered_module_ids"] or s["member_ids"]
        if ids:
            x,y = xy(ids[0], modules[ids[0]]["center"])
            _,stroke = colors[s["string_id"]]
            parts.append(f'<circle cx="{fmt(x)}" cy="{fmt(y)}" r="{fmt(u*.12)}" fill="white" stroke="{stroke}" stroke-width="{fmt(u*.04)}"/>')
            parts.append(f'<text x="{fmt(x+u*.13)}" y="{fmt(y-u*.2)}" font-family="sans-serif" font-size="{fmt(u*.28)}" fill="{stroke}">{esc(s["string_id"])}</text>')
    parts.append('</svg>')
    return '\n'.join(parts)+'\n'


def write_json(path, data):
    text = json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False)+"\n"
    staged = path.with_name(path.name + ".tmp")
    staged.write_text(text, encoding="utf-8")
    staged.replace(path)


def compile_file(manifest_path, output_paths, overwrite=False, quiet=False, *, preview=True):
    topology_path, report_path, preview_path = output_paths
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        topology, report = compile_manifest(manifest)
    except (ManifestError, OSError, UnicodeError, json.JSONDecodeError, OverflowError) as exc:
        error = str(exc)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        error = f"malformed manifest: {type(exc).__name__}: {exc}"
    else:
        error = None
    if error is not None:
        report = {"status": "invalid", "errors": [error], "review_items": [], "summary": {}}
        # Remove stale deliverables if overwriting a previously valid result.
        if overwrite:
            for p in (topology_path, preview_path):
                p.unlink(missing_ok=True)
        write_json(report_path, report)
        print(json.dumps(report, ensure_ascii=False), file=sys.stderr)
        return 1
    write_json(topology_path, topology)
    write_json(report_path, report)
    if preview:
        preview_path.write_text(render_svg(topology), encoding="utf-8")
    if not quiet:
        print(json.dumps({"status": report["status"], **report["summary"], "errors": len(report["errors"]), "review_items": len(report["review_items"])}, ensure_ascii=False))
    return {"complete": 0, "invalid": 1, "review_required": 2}[report["status"]]


def topology_output_paths(out_dir):
    return [out_dir / name for name in ("pv_string_topology.json", "validation_report.json", "topology_preview.svg")]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--out-dir", type=Path, required=True)
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args()
    args.out_dir.mkdir(parents=True, exist_ok=True)
    paths = topology_output_paths(args.out_dir)
    if not args.overwrite and any(p.exists() for p in paths):
        parser.error("output exists; choose new --out-dir or explicitly use --overwrite")
    return compile_file(args.manifest, paths, overwrite=args.overwrite)


if __name__ == "__main__":
    sys.exit(main())
