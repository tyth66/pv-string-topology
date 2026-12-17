"""Compile one extraction manifest into PV topology; keep ownership conflicts and path gaps."""

from copy import deepcopy
import hashlib
import json
from collections import Counter, defaultdict
from pathlib import Path

from pv_topology.topology.string_identity import derive_string_uid
from pv_topology.workspace import write_json_atomic


def write_json(path, data):
    write_json_atomic(path, data)


def read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def _polygon(entry):
    if entry.get("polygon"):
        return [list(point) for point in entry["polygon"]]
    x0, y0, x1, y1 = entry["bbox"]
    return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]


def _bounds(polygon):
    xs, ys = zip(*polygon)
    return [min(xs), min(ys), max(xs), max(ys)]


def _inventory_modules(inventory):
    modules = {}
    if inventory.get("type") == "grid":
        prefix = inventory.get("id_prefix", "")
        rows = inventory.get("row_bounds", [])
        columns = inventory.get("column_bounds", [])
        for row, start, stop in inventory.get("occupied_runs", []):
            y0, y1 = rows[row - 1]
            for column in range(start, stop + 1):
                x0, x1 = columns[column - 1]
                mid = f"{prefix}R{row:02d}C{column:02d}"
                modules[mid] = {"row": row, "column": column,
                                "polygon": [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]}
        return modules
    for entry in inventory.get("modules", []):
        polygon = _polygon(entry)
        modules[entry["module_id"]] = {**{k: entry[k] for k in ("module_uid", "original_code") if k in entry},
                                       "row": entry.get("row"), "column": entry.get("column"),
                                       "polygon": polygon, "source_ref": entry.get("source_ref"),
                                       "source_refs": entry.get("source_refs", [])}
    return modules


def _ordered_ids(route, prefix):
    if route.get("status") == "membership_only":
        return None
    if route.get("ordered_module_ids") is not None:
        return list(route["ordered_module_ids"])
    ordered = []
    for row, start, stop in route.get("row_runs") or []:
        step = 1 if start <= stop else -1
        ordered.extend(f"{prefix}R{row:02d}C{column:02d}" for column in range(start, stop + step, step))
    return ordered or None


def polarity_state(string):
    """Classify a string's DC polarity, keeping geometric order apart from a source pair."""
    basis = string.get("direction_basis")
    if basis == "verified_polarity":
        return "verified"
    if basis == "inferred_polarity":
        return "inferred"
    return "unknown"


_POLARITY_HINTS = {
    "cad": ("Strings have an ordered path but no verified DC polarity. Recheck the original positive/negative INSERT "
            "blocks and pass parameters[<group>].terminal_blocks as [positive, negative]; cable geometry alone is not "
            "a confirmed terminal pair."),
    "other": ("Strings have an ordered path but no verified DC polarity and stay unknown. Confirm from the original "
              "only when it marks a positive/negative pair."),
}


def _string_node_name(uid):
    digest = hashlib.sha256(uid.encode("utf-8")).hexdigest()[:32]
    return f"station.string.{digest}"


def _string_node_dependencies(label, route, ordered, members, absent, shared, modules, prefix, uid):
    referenced = set(ordered or []) | set(members) | set(absent)
    referenced.update(route.get("member_ids") or [])
    referenced.update(route.get("ordered_module_ids") or [])
    return {
        "string_uid": uid,
        "label": deepcopy(label),
        "route": deepcopy(route),
        "prefix": prefix,
        "modules": {mid: deepcopy(module) for mid, module in modules.items() if mid in referenced},
        "shared": [mid for mid in sorted(shared) if mid in referenced],
    }


def _compile_string_payload(sid, label, route, ordered, members, absent, shared, modules, uid):
    isolated = list(dict.fromkeys(mid for mid in [*(ordered or []), *(route.get("member_ids") or [])]
                                  if mid in shared))
    confirmed_members, confirmed_ordered, edges = _confirmed_path(ordered, members, shared, modules)
    conflicts = _string_conflicts(sid, ordered, absent, route, label)
    if ordered and set(ordered).intersection(modules) != set(members):
        conflicts.append({"type": "inconsistent_route_members", "string_id": sid,
                          "route_id": route.get("route_id", sid), "source_ref": route.get("source_ref"),
                          "description": "The listed members and ordered trace disagree."})
    path_evidence = _path_evidence(route, ordered, members, absent, isolated,
                                   confirmed_ordered, edges)
    record = _string_record(sid, label, route, confirmed_ordered, confirmed_members, absent,
                            isolated, edges, path_evidence, string_uid=uid)
    return {"string": record, "conflicts": conflicts,
            "series": [[mid, index] for index, mid in enumerate(confirmed_ordered or [], 1)]}


def _build_string_node(dependencies):
    label = deepcopy(dependencies["label"])
    route = deepcopy(dependencies["route"])
    modules = deepcopy(dependencies["modules"])
    ordered, members, absent = _string_claims(route, dependencies["prefix"], modules)
    return _compile_string_payload(
        label["string_id"], label, route, ordered, members, absent,
        set(dependencies["shared"]), modules, dependencies["string_uid"],
    )


def expand_grid(manifest):
    inventory = manifest["inventory"]
    if inventory.get("type") != "grid":
        return
    modules = _inventory_modules(inventory)
    manifest["inventory"] = {"type": "explicit", "modules": [
        {"module_id": module_id, **module} for module_id, module in modules.items()]}
    for route in manifest["routes"]:
        if route.get("row_runs"):
            route["ordered_module_ids"] = _ordered_ids(route, inventory.get("id_prefix", ""))
            route.pop("row_runs")


_ELECTRICAL_STATUS = ("confirmed", "inferred", "unresolved")
_ASSIGNMENT_STATUS = {"confirmed": "confirmed", "inferred": "inferred",
                      "unknown": "unresolved", "unresolved": "unresolved"}
_ACCESS_CELL_BASES = ("access_table", "access_row_inferred")
_SOURCE_REGION_FIELDS = (
    "source_id", "unit_id", "region_id", "role", "page", "layout", "physical_id",
    "coordinate_frame", "offset_x_pt", "page_height_pt", "unrotated_to_display",
    "transform", "bounds", "bounds_pt", "bbox", "crop_xy",
)
_SOURCE_LOCATOR_FIELDS = (
    "source_id", "unit_id", "region_id", "page", "layout", "coordinate_frame",
    "layer", "entity_handles", "seqnos", "bbox",
)


def _locator(reference, fields):
    if not isinstance(reference, dict):
        return {}
    return {key: reference[key] for key in fields if reference.get(key) is not None}


def _region_id(*refs):
    for ref in refs:
        if ref and ref.get("region_id"):
            return ref["region_id"]
    return None


def _explicit_field(label, route, value_key, status_key, basis_key):
    record = label if value_key in label or status_key in label else route
    value = record.get(value_key)
    status = record.get(status_key)
    if status == "conflict" or status == "unresolved" or (status and value is None):
        return None, "unresolved", record.get(basis_key)
    return value, status, record.get(basis_key)


def _inverter_relation(label, route, groups):
    value, status, basis = _explicit_field(label, route, "inverter_id", "inverter_status", "inverter_basis")
    if status in _ELECTRICAL_STATUS:
        return value, status, basis or "explicit"
    if value is not None:
        return value, "confirmed", basis or "explicit"
    for claim in label.get("inverter_claims") or []:
        if claim.get("inverter_id"):
            return claim["inverter_id"], "inferred", claim.get("source") or "inverter_claim"
    group = groups.get(label.get("group_id"))
    if group and group.get("inverter_id"):
        if group.get("source_refs") or group.get("source_ref"):
            return group["inverter_id"], "confirmed", "access_table_map"
        return group["inverter_id"], "inferred", "group_inverter_map"
    return None, "unresolved", basis or "inverter_unresolved"


def _assignment_relation(label, route, field):
    value, status, basis = _explicit_field(label, route, field, f"{field}_status", f"{field}_basis")
    if status in _ELECTRICAL_STATUS:
        return value, status, basis or "access_assignment"
    if value is not None:
        return value, "confirmed", basis or "access_assignment"
    assignment = label.get("electrical_assignment") or route.get("electrical_assignment") or {}
    value = assignment.get(field)
    basis = assignment.get(f"{field}_basis") or "access_assignment"
    if value is None:
        return None, "unresolved", basis
    status = _ASSIGNMENT_STATUS.get(assignment.get("status"), "confirmed")
    return (None if status == "unresolved" else value), status, basis


def _connections(strings, labels, routes, groups, *, local_terminals=False):
    inverters, mppts, connections = [], [], []
    terminal_users = defaultdict(list)
    for string in strings:
        sid = string["string_id"]
        label = labels[sid]
        route = routes.get(sid, {})
        inverter, inverter_status, inverter_basis = _inverter_relation(label, route, groups)
        mppt, mppt_status, mppt_basis = _assignment_relation(label, route, "mppt")
        terminal, terminal_status, terminal_basis = _assignment_relation(label, route, "terminal")
        if inverter and inverter not in inverters:
            inverters.append(inverter)
        if inverter and mppt and {"inverter_id": inverter, "mppt": mppt} not in mppts:
            mppts.append({"inverter_id": inverter, "mppt": mppt})
        connection = {"string_id": sid, "string_uid": string.get("string_uid"),
                      "inverter_id": inverter, "mppt": mppt, "terminal": terminal,
                      "inverter_status": inverter_status, "inverter_basis": inverter_basis,
                      "mppt_status": mppt_status, "mppt_basis": mppt_basis,
                      "terminal_status": terminal_status, "terminal_basis": terminal_basis,
                      "label_status": label.get("status"), "label_evidence": label.get("evidence"),
                      "region_id": string.get("region_id"), "route_id": string.get("route_id"),
                      "source_ref": string.get("source_ref"), "source_refs": string["source_refs"]}
        if label.get("access_row_correction_ids"):
            connection["access_row_correction_ids"] = list(label["access_row_correction_ids"])
        connections.append(connection)
        if inverter_status == "confirmed" and terminal is not None:
            parent = mppt if local_terminals and mppt_status == "confirmed" else None
            terminal_users[inverter, parent, terminal].append(connections[-1])
    for users in terminal_users.values():
        if len(users) > 1:
            for connection in users:
                connection.update(terminal_candidate=connection["terminal"], terminal=None,
                                  terminal_status="unresolved", terminal_basis="terminal_conflict")
    return inverters, mppts, connections


def _attach_access_sources(strings, labels, connections, access_rows):
    rows = defaultdict(list)
    for row in access_rows:
        if row.get("row_id"):
            rows[row["row_id"]].append(row)
    owners = defaultdict(set)
    label_rows = {}
    for sid, label in labels.items():
        row_ids = {claim.get("row_id")
                   for claim in (label.get("electrical_assignment") or {}).get("claims") or []
                   if claim.get("row_id")}
        for row_id in row_ids:
            owners[row_id].add(sid)
        if len(row_ids) == 1:
            label_rows[sid] = next(iter(row_ids))
    strings_by_id = {item["string_id"]: item for item in strings}
    for connection in connections:
        sid = connection["string_id"]
        row_id = label_rows.get(sid)
        matches = rows.get(row_id) or []
        if len(matches) != 1 or owners[row_id] != {sid}:
            continue
        row, string, label = matches[0], strings_by_id[sid], labels[sid]
        corrected = row.get("corrected") or {}
        for field in ("mppt", "terminal"):
            if (field in corrected or connection.get(field) is None
                    or connection.get(field) != row.get(field)
                    or connection.get(f"{field}_status") not in ("confirmed", "inferred")
                    or connection.get(f"{field}_basis") not in _ACCESS_CELL_BASES):
                continue
            locator = _locator(row.get(f"{field}_source_ref"), _SOURCE_LOCATOR_FIELDS)
            if locator:
                connection[f"{field}_source_ref"] = locator
        raw_count_ref = row.get("count_source_ref")
        locator = _locator(raw_count_ref, _SOURCE_LOCATOR_FIELDS)
        count = string.get("declared_module_count")
        if (count is not None and count == row.get("count") and "count" not in corrected
                and locator and any(claim.get("count") == count
                                    and claim.get("source_ref") == raw_count_ref
                                    for claim in label.get("count_claims") or [])):
            connection["count_source_ref"] = locator


def _string_claims(route, prefix, modules):
    ordered = _ordered_ids(route, prefix)
    listed = route.get("member_ids")
    source = listed if listed is not None else (ordered or route.get("ordered_module_ids") or [])
    members = list(dict.fromkeys(mid for mid in source if mid in modules))
    absent = list(dict.fromkeys(mid for mid in [*(ordered or []), *(listed or [])] if mid not in modules))
    return ordered, members, absent


def _source_refs(label, route):
    refs = []
    for ref in (label.get("source_ref"), route.get("source_ref"),
                *label.get("source_refs", []), *route.get("source_refs", [])):
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def _access_row_corrections(manifest):
    records = []
    for row in manifest.get("access_rows") or []:
        corrected = row.get("corrected")
        if not corrected:
            continue
        record = {
            "row_id": row.get("row_id"),
            "region_id": row.get("region_id"),
            "source_ref": row.get("source_ref"),
            "original": row.get("original") or {},
            "corrected": corrected,
            "basis": row.get("basis"),
            "correction_status": row.get("correction_status", "confirmed"),
        }
        if row.get("correction_source_ref") is not None:
            record["correction_source_ref"] = row["correction_source_ref"]
        records.append(record)
    return records


def _string_conflicts(sid, ordered, absent, route, label):
    ref = route.get("source_ref") or label.get("source_ref")
    region = _region_id(route.get("source_ref"), label.get("source_ref"))
    route_id = route.get("route_id", sid)
    conflicts = []
    repeated = sorted(mid for mid, count in Counter(ordered or route.get("member_ids") or []).items() if count > 1)
    if repeated:
        conflicts.append({"type": "duplicate_member_in_route", "reason": "duplicate_member_in_route",
                          "description": f"String {sid} lists module(s) {repeated} more than once.",
                          "string_id": sid, "route_id": route_id, "module_ids": repeated,
                          "region_id": region, "source_ref": ref})
    if absent:
        conflicts.append({"type": "path_gap", "reason": "path_gap",
                          "description": f"String {sid} skips module(s) {absent}; the break is kept and no crossing edge is drawn.",
                          "string_id": sid, "route_id": route_id, "module_ids": absent,
                          "region_id": region, "source_ref": ref})
    return conflicts


def _confirmed_path(ordered, members, shared, modules):
    confirmed_members = [mid for mid in members if mid not in shared]
    if ordered and (len(set(ordered)) != len(ordered) or set(ordered).intersection(modules) != set(members)):
        return confirmed_members, None, []
    confirmed_ordered = [mid for mid in ordered or [] if mid in modules and mid not in shared]
    if ordered is None or not confirmed_ordered:
        confirmed_ordered = None
    edges = [[a, b] for a, b in zip(ordered or [], (ordered or [])[1:])
             if a in modules and b in modules and a not in shared and b not in shared and a != b]
    return confirmed_members, confirmed_ordered, edges


def _text_evidence(value):
    return isinstance(value, str) and bool(value.strip())


def _reference_evidence(value):
    return isinstance(value, dict) and bool(value)


def _label_evidence(label):
    text = label.get("label_text")
    evidence = label.get("evidence") or label.get("basis")
    if not (_text_evidence(text) and _text_evidence(evidence)
            and _reference_evidence(label.get("source_ref"))):
        return "unresolved"
    status = label.get("status")
    if status == "inferred":
        return "inferred"
    if status in (None, "confirmed"):
        return "inferred" if label.get("match_evidence") else "confirmed"
    return "unresolved"


def _route_evidence(route):
    trace = route.get("trace_evidence")
    refs = route.get("source_refs")
    evidenced = ((isinstance(trace, list) and any(_text_evidence(item) for item in trace))
                 or _reference_evidence(route.get("source_ref"))
                 or (isinstance(refs, list) and any(_reference_evidence(ref) for ref in refs)))
    if not evidenced:
        return "unresolved"
    return {"traced": "confirmed", "inferred": "inferred",
            "membership_only": "confirmed"}.get(route.get("status"), "unresolved")


def _path_evidence(route, ordered, members, absent, isolated, confirmed_ordered, edges):
    grade = _route_evidence(route)
    if grade == "unresolved" or absent or isolated or not members:
        return {"membership": "unresolved", "order": "unresolved", "edges": "unresolved"}
    listed = route.get("member_ids")
    if listed is not None:
        membership_valid = (isinstance(listed, list) and bool(listed)
                            and len(set(listed)) == len(listed) and set(listed) == set(members))
    else:
        membership_valid = (isinstance(ordered, list) and bool(ordered)
                            and set(ordered) == set(members))
    membership = grade if membership_valid else "unresolved"
    order_grade = grade if route.get("status") in ("traced", "inferred") else "unresolved"
    order = (order_grade if confirmed_ordered is not None
             and len(set(confirmed_ordered)) == len(confirmed_ordered)
             and set(confirmed_ordered) == set(members) else "unresolved")
    expected_edges = [[a, b] for a, b in zip(confirmed_ordered or [], (confirmed_ordered or [])[1:])]
    edge = order if order != "unresolved" and edges == expected_edges else "unresolved"
    return {"membership": membership, "order": order, "edges": edge}


def _string_record(sid, label, route, ordered, members, absent, conflict_ids, edges, path_evidence,
                   *, string_uid=None):
    record = {
        "string_id": sid, "group_id": label.get("group_id"), "status": route.get("status"),
        "direction_basis": route.get("direction_basis"), "direction_evidence": route.get("direction_evidence"),
        "declared_module_count": label.get("expected_count", label.get("declared_module_count")),
        "module_count": len(members), "member_ids": members, "ordered_module_ids": ordered,
        "missing_module_ids": absent, "conflict_module_ids": conflict_ids, "edges": edges,
        "label_text": label.get("label_text"),
        "label_status": label.get("status"), "label_evidence": label.get("evidence"),
        "source_ref": label.get("source_ref") or route.get("source_ref"),
        "source_refs": _source_refs(label, route),
        "region_id": _region_id(route.get("source_ref"), label.get("source_ref")),
        "route_id": route.get("route_id", sid),
        "string_uid": string_uid,
        "evidence_status": {"label": _label_evidence(label), **path_evidence},
    }
    if label.get("original_string_id"):
        record["original_code"] = label["original_string_id"]
    if route.get("confirmed_segments"):
        record["confirmed_segments"] = route["confirmed_segments"]
    if route.get("trace_evidence") and route.get("status") != "traced":
        record["order_basis"] = "。".join(map(str, route["trace_evidence"]))
    if label.get("match_evidence"):
        record["label_match_evidence"] = label["match_evidence"]
    return record


def compile_manifest(manifest, *, cache=None):
    """Turn modules, labels and routes into ordered strings and the four-level graph."""
    inventory = manifest.get("inventory") or {}
    modules = _inventory_modules(inventory)
    for mid, module in modules.items():
        module["module_id"] = mid
        module["bbox"] = _bounds(module["polygon"])
        module["center"] = [sum(point[0] for point in module["polygon"]) / len(module["polygon"]),
                            sum(point[1] for point in module["polygon"]) / len(module["polygon"])]
        module.update(string_id=None, group_id=None, series_index=None)

    labels = {label["string_id"]: label for label in manifest.get("labels", [])}
    routes = {route["string_id"]: route for route in manifest.get("routes", []) if route.get("string_id")}
    prefix = inventory.get("id_prefix", "")
    groups = {}
    for item in (manifest.get("source") or {}).get("inverter_groups", []):
        if item.get("group_id"):
            groups.setdefault(item["group_id"], item)
    extracted, claimers = {}, defaultdict(list)
    for sid, label in labels.items():
        route = routes.get(sid, {})
        extracted[sid] = (label, route, *_string_claims(route, prefix, modules))
        ordered, members = extracted[sid][2], extracted[sid][3]
        for mid in dict.fromkeys([*members, *[mid for mid in (ordered or []) if mid in modules]]):
            claimers[mid].append(sid)
    shared = {mid for mid, ids in claimers.items() if len(set(ids)) > 1}

    series, strings, conflicts = {}, [], []
    for sid, (label, route, ordered, members, absent) in extracted.items():
        region_id = _region_id(route.get("source_ref"), label.get("source_ref")) or (
            (manifest.get("source") or {}).get("region_id", ""))
        uid = (derive_string_uid(route, region_id=region_id) if route else
               derive_string_uid(label, region_id=region_id, fallback_key=sid))
        if cache is None:
            payload = _compile_string_payload(
                sid, label, route, ordered, members, absent, shared, modules, uid,
            )
        else:
            dependencies = _string_node_dependencies(
                label, route, ordered, members, absent, shared, modules, prefix, uid,
            )
            payload = cache.compute(
                _string_node_name(uid), dependencies,
                lambda dependencies=dependencies: _build_string_node(dependencies), version=1,
            )
        payload = deepcopy(payload)
        for mid, position in payload["series"]:
            series.setdefault(mid, position)
        conflicts.extend(payload["conflicts"])
        strings.append(payload["string"])

    for mid in sorted(shared):
        conflicts.append({"type": "duplicate_module_ownership", "reason": "duplicate_module_ownership",
                          "description": f"Module {mid} is claimed by strings {sorted(set(claimers[mid]))}; "
                                         "ownership stays unresolved and the raw candidate stays in the manifest.",
                          "module_ids": [mid], "string_ids": sorted(set(claimers[mid])),
                          "source_ref": modules[mid].get("source_ref")})

    for mid, module in modules.items():
        ids = set(claimers.get(mid) or [])
        if len(ids) == 1 and mid in extracted[next(iter(ids))][3]:
            sid = next(iter(ids))
            module.update(string_id=sid, group_id=labels[sid].get("group_id"), series_index=series.get(mid))

    unified = (manifest.get("source") or {}).get("delivery_schema") == "2.0"
    inverters, mppts, connections = _connections(strings, labels, routes, groups, local_terminals=unified)
    _attach_access_sources(strings, labels, connections, manifest.get("access_rows") or [])
    connection_by_id = {connection["string_id"]: connection for connection in connections}
    for string in strings:
        connection = connection_by_id[string["string_id"]]
        for field, name in (("inverter_id", "inverter"), ("mppt", "mppt"), ("terminal", "terminal")):
            status = connection.get(f"{name}_status")
            string["evidence_status"][field] = status if status in _ELECTRICAL_STATUS else "unresolved"
    assigned = [module for module in modules.values() if module["string_id"]]
    polarity = Counter(polarity_state(string) for string in strings if not unified and string["ordered_module_ids"])
    unknown = [string for string in strings
               if not unified and string["ordered_module_ids"] and polarity_state(string) == "unknown"]
    cad = any("source_line_handle" in route for route in routes.values())
    polarity_review = {
        "missing": len(unknown),
        "scope": sorted({string["region_id"] for string in unknown if string.get("region_id")}),
        "hint": _POLARITY_HINTS["cad" if cad else "other"],
    } if unknown else None
    source = manifest.get("source") or {}
    source_out = {key: value for key, value in source.items()
                  if key not in ("sha256", "original_source", "regions")}
    regions = [locator for region in source.get("regions") or []
               if (locator := _locator(region, _SOURCE_REGION_FIELDS))]
    if regions:
        source_out["regions"] = regions
    if "mppt_inventory" in source_out:
        source_out["mppt_inventory_scope"] = "all_access_table_mppts_including_unconnected"
    topology = {
        "source": source_out,
        "summary": {"module_count": len(modules), "assigned_module_count": len(assigned),
                    "string_count": len(strings), "series_edge_count": sum(len(s["edges"]) for s in strings),
                    "strings_with_inverter": sum(1 for item in connections if item["inverter_id"]),
                    "strings_with_mppt": sum(1 for item in connections if item["mppt"]),
                    "polarity": {state: polarity.get(state, 0) for state in ("verified", "inferred", "unknown")},
                    "polarity_review": polarity_review},
        "modules": modules,
        "labels": [{"string_id": label["string_id"], "group_id": label.get("group_id"),
                    "label_text": label.get("label_text"),
                    "declared_module_count": label.get("expected_count", label.get("declared_module_count")),
                    "status": label.get("status"), "evidence": label.get("evidence"),
                    "source_ref": label.get("source_ref")} for label in labels.values()],
        "strings": strings,
        "electrical_topology": {"inverters": [{"inverter_id": item} for item in inverters],
                                "mppts": mppts,
                                "mppts_scope": "mppts_referenced_by_string_connections",
                                "string_connections": connections},
        "unresolved": [*(manifest.get("unresolved") or []), *conflicts],
    }
    if unified:
        topology["summary"].pop("polarity")
        topology["summary"].pop("polarity_review")
        for string in strings:
            string.pop("direction_basis")
            string.pop("direction_evidence")
    corrections = _access_row_corrections(manifest)
    if corrections:
        topology["access_row_corrections"] = corrections
    return topology
