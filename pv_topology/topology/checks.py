"""Collect locating issues from a compiled topology and its manifest. The parent assigns issue ids and status."""

from collections import defaultdict

from pv_topology.topology.compile import _ordered_ids, polarity_state

_RELATION_FIELDS = (("inverter", "inverter_id"), ("mppt", "mppt"), ("terminal", "terminal"))


def _region(ref):
    return (ref or {}).get("region_id")


def _route_id(route, default=None):
    return route.get("route_id", route.get("string_id", default))


def _unresolved_issues(entries):
    issues = []
    for entry in entries or []:
        issue = dict(entry)
        issue.setdefault("type", entry.get("reason") or "unresolved")
        issue.setdefault("description", entry.get("reason") or "Unresolved relation.")
        issues.append(issue)
    return issues


def _raw_paths(manifest, present):
    prefix = (manifest.get("inventory") or {}).get("id_prefix", "")
    claims, paths = defaultdict(set), {}
    for route in manifest.get("routes") or []:
        sid = route.get("string_id")
        if sid is None:
            continue
        ordered = _ordered_ids(route, prefix)
        listed = route.get("member_ids")
        source = listed if listed is not None else (ordered or route.get("ordered_module_ids") or [])
        members = list(dict.fromkeys(mid for mid in source if mid in present))
        for mid in dict.fromkeys([*members, *[mid for mid in (ordered or []) if mid in present]]):
            claims[mid].add(sid)
        if ordered and (len(set(ordered)) != len(ordered) or set(ordered) & present != set(members)):
            ordered = None
        paths[sid] = (ordered, members)
    return claims, paths


def _missing_label_issues(topology, manifest):
    labelled = {string["string_id"] for string in topology.get("strings") or [] if string.get("label_text")}
    reported = {value for entry in topology.get("unresolved") or []
                if (entry.get("type") or entry.get("reason")) in ("missing_label", "no_labels")
                for value in (entry.get("route_id"), entry.get("string_id")) if value}
    seen, issues = set(), []
    for route in manifest.get("routes") or []:
        sid = route.get("string_id")
        route_id = _route_id(route)
        if sid in labelled or route_id in reported or sid in reported:
            continue
        if route_id is not None and route_id in seen:
            continue
        seen.add(route_id)
        issues.append({"type": "missing_label",
                       "description": f"Route {route_id or 'without route_id'} has no readable string label.",
                       "route_id": route_id, "string_id": route.get("string_id"),
                       "region_id": _region(route.get("source_ref")),
                       "source_ref": route.get("source_ref")})
    return issues


def _path_issues(topology, manifest):
    labels = {label["string_id"]: label for label in manifest.get("labels") or [] if label.get("string_id")}
    routes = {route["string_id"]: route for route in manifest.get("routes") or [] if route.get("string_id")}
    issues = []
    for sid, label in labels.items():
        route = routes.get(sid)
        ref = (route or label).get("source_ref")
        base = {"string_id": sid, "route_id": (route or {}).get("route_id", sid),
                "region_id": _region(ref), "source_ref": ref}
        if route is None:
            issues.append({**base, "type": "missing_route",
                           "description": f"String {sid} has a label but no cable path."})
        elif not (route.get("ordered_module_ids") or route.get("member_ids") or route.get("row_runs")):
            issues.append({**base, "type": "missing_path",
                           "description": f"String {sid} has a route without any module members."})
    for string in topology.get("strings") or []:
        if not string.get("member_ids") or string.get("ordered_module_ids") is not None:
            continue
        kind = "membership_only" if string.get("status") == "membership_only" else "missing_sequence"
        issues.append({"type": kind, "string_id": string["string_id"], "route_id": string.get("route_id"),
                       "region_id": string.get("region_id"), "source_ref": string.get("source_ref"),
                       "module_ids": string.get("member_ids"),
                       "description": f"String {string['string_id']} keeps members without an ordered sequence."})
    return issues


def _count_issues(topology):
    issues = []
    for string in topology.get("strings") or []:
        declared, count = string.get("declared_module_count"), string.get("module_count")
        if declared is None or declared == count or (not count and string["status"] is None):
            continue
        issues.append({"type": "count_mismatch",
                       "description": f"String {string['string_id']} declares {declared} modules but records {count}.",
                       "string_id": string["string_id"], "route_id": string.get("route_id"),
                       "region_id": string.get("region_id"), "source_ref": string.get("source_ref"),
                       "module_ids": string.get("member_ids"),
                       "declared_module_count": declared, "module_count": count})
    return issues


def _unassigned_issues(topology, manifest):
    modules = topology.get("modules") or {}
    claims, _ = _raw_paths(manifest, set(modules))
    module_ids = [mid for mid, module in modules.items()
                  if not module.get("string_id") and not claims.get(mid)]
    if not module_ids:
        return []
    source_refs = [modules[mid].get("source_ref") for mid in module_ids if modules[mid].get("source_ref")]
    return [{"type": "unassigned_module",
             "description": f"{len(module_ids)} component(s) belong to no string.",
             "module_ids": module_ids, "source_refs": source_refs}]


def _consistency_issues(topology, manifest):
    modules = topology.get("modules") or {}
    claims, paths = _raw_paths(manifest, set(modules))
    shared = {mid for mid, ids in claims.items() if len(ids) > 1}
    issues = []
    for string in topology.get("strings") or []:
        sid = string["string_id"]
        ordered, members = paths.get(sid, (None, []))
        base = {"string_id": sid, "route_id": string.get("route_id"),
                "region_id": string.get("region_id"), "source_ref": string.get("source_ref")}
        usable = lambda mid: mid in modules and mid not in shared
        expected_members = [mid for mid in members if usable(mid)]
        actual_members = string.get("member_ids") or []
        if expected_members != actual_members:
            issues.append({**base, "type": "membership_inconsistency",
                           "description": f"String {sid} confirmed members differ from its route candidates.",
                           "module_ids": sorted(set(expected_members) ^ set(actual_members))})
        expected_ordered = [mid for mid in (ordered or []) if usable(mid)] if ordered else None
        if not expected_ordered:
            expected_ordered = None
        if expected_ordered != (string.get("ordered_module_ids") or None):
            issues.append({**base, "type": "order_inconsistency",
                           "description": f"String {sid} confirmed order differs from its route candidates.",
                           "module_ids": sorted(set(expected_ordered or []) ^ set(actual_members))})
        expected_edges = {(a, b) for a, b in zip(ordered or [], (ordered or [])[1:])
                          if usable(a) and usable(b) and a != b}
        actual_edges = {tuple(edge) for edge in string.get("edges") or []}
        if expected_edges != actual_edges:
            issues.append({**base, "type": "edge_inconsistency",
                           "description": f"String {sid} series edges differ from its ordered path.",
                           "module_ids": sorted({mid for edge in expected_edges ^ actual_edges for mid in edge})})
        for index, mid in enumerate(expected_ordered or [], 1):
            if modules[mid].get("string_id") != sid:
                issues.append({**base, "type": "module_string_mismatch", "module_ids": [mid],
                               "description": f"Module {mid} is a member of {sid} but records owner "
                                              f"{modules[mid].get('string_id')}."})
            elif modules[mid].get("series_index") != index:
                issues.append({**base, "type": "series_index_mismatch", "module_ids": [mid],
                               "description": f"Module {mid} sits at series {index} but records "
                                              f"{modules[mid].get('series_index')}.",
                               "expected_series_index": index})
        if expected_ordered is None:
            for mid in expected_members:
                if modules[mid].get("series_index") is not None:
                    issues.append({**base, "type": "series_index_mismatch", "module_ids": [mid],
                                   "description": f"String {sid} keeps membership only but module {mid} records a series index.",
                                   "expected_series_index": None})
    return issues


def _terminal_issues(topology):
    uses = defaultdict(list)
    for row in (topology.get("electrical_topology") or {}).get("string_connections") or []:
        terminal = row.get("terminal_candidate", row.get("terminal"))
        if terminal is not None and row.get("inverter_status") == "confirmed":
            uses[(row.get("inverter_id"), terminal)].append(row)
    issues = []
    for (inverter, terminal), rows in uses.items():
        if len(rows) < 2:
            continue
        issues.append({"type": "terminal_conflict",
                       "description": f"Physical terminal {terminal} on {inverter} is claimed by {len(rows)} strings.",
                       "inverter_id": inverter, "terminal": terminal,
                       "string_ids": [row["string_id"] for row in rows],
                       "source_refs": [ref for row in rows for ref in row.get("source_refs", [])],
                       "region_id": _region(rows[0].get("source_ref")),
                       "source_ref": rows[0].get("source_ref")})
    return issues


def _electrical_issues(topology):
    issues = []
    for row in (topology.get("electrical_topology") or {}).get("string_connections") or []:
        base = {"string_id": row["string_id"], "route_id": row.get("route_id"),
                "region_id": row.get("region_id"), "source_ref": row.get("source_ref"),
                "inverter_id": row.get("inverter_id")}
        for field, value_key in _RELATION_FIELDS:
            status, value = row.get(f"{field}_status"), row.get(value_key)
            if status == "inferred":
                issues.append({**base, "type": f"inferred_{field}",
                               "description": f"String {row['string_id']} {field} {value} rests on "
                                              f"{row.get(f'{field}_basis')} and needs direct evidence.",
                               "basis": row.get(f"{field}_basis")})
            elif status == "unresolved" and row.get(f"{field}_basis") != "terminal_conflict":
                issues.append({**base, "type": f"missing_{field}",
                               "description": f"String {row['string_id']} has no confirmed {field}."})
    return issues


def _polarity_issues(topology):
    """Report inferred string-end DC polarity that still needs the source pair confirmed.

    An unmarked drawing stays a reasonable unknown: it is counted in the topology summary, not
    raised per string, so it neither blocks completion nor adds exemptions for every string.
    """
    issues = []
    for string in topology.get("strings") or []:
        if not string.get("ordered_module_ids") or polarity_state(string) != "inferred":
            continue
        issues.append({"type": "inferred_polarity", "string_id": string["string_id"],
                       "route_id": string.get("route_id"), "region_id": string.get("region_id"),
                       "source_ref": string.get("source_ref"), "direction_basis": string.get("direction_basis"),
                       "description": f"String {string['string_id']} polarity rests on an inferred "
                                      "positive/negative pair and needs the source pair confirmed."})
    return issues


def collect_issues(topology, manifest):
    """Return original unresolved relations plus locating checks over the compiled topology."""
    issues = _unresolved_issues(topology.get("unresolved"))
    issues.extend(_missing_label_issues(topology, manifest or {}))
    issues.extend(_path_issues(topology, manifest or {}))
    issues.extend(_count_issues(topology))
    issues.extend(_unassigned_issues(topology, manifest or {}))
    issues.extend(_consistency_issues(topology, manifest or {}))
    issues.extend(_terminal_issues(topology))
    issues.extend(_electrical_issues(topology))
    issues.extend(_polarity_issues(topology))
    return issues
