"""Collect locating issues from a compiled topology and its manifest. The parent assigns issue ids and status."""

from __future__ import annotations

from typing import Any
from collections import defaultdict
from copy import deepcopy
import hashlib
from typing import TYPE_CHECKING

from pv_topology.topology.compile import _ordered_ids
from pv_topology.topology.string_identity import derive_string_uid

if TYPE_CHECKING:
    from pv_topology.workspace.artifacts import ArtifactCache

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


def _string_path_route_issues(sid, label, route):
    ref = (route or label).get("source_ref")
    base = {"string_id": sid, "route_id": (route or {}).get("route_id", sid),
            "region_id": _region(ref), "source_ref": ref}
    if route is None:
        return [{**base, "type": "missing_route",
                 "description": f"String {sid} has a label but no cable path."}]
    if not (route.get("ordered_module_ids") or route.get("member_ids") or route.get("row_runs")):
        return [{**base, "type": "missing_path",
                 "description": f"String {sid} has a route without any module members."}]
    return []


def _string_path_sequence_issues(string):
    if not string.get("member_ids") or string.get("ordered_module_ids") is not None:
        return []
    if string.get("membership_reverse_status") == "supported" and string["status"] == "membership_only":
        return []
    kind = "membership_only" if string.get("status") == "membership_only" else "missing_sequence"
    return [{"type": kind, "string_id": string["string_id"], "route_id": string.get("route_id"),
             "region_id": string.get("region_id"), "source_ref": string.get("source_ref"),
             "module_ids": string.get("member_ids"),
             "description": f"String {string['string_id']} keeps members without an ordered sequence."}]


def _path_issues(topology, manifest):
    labels = {label["string_id"]: label for label in manifest.get("labels") or [] if label.get("string_id")}
    routes = {route["string_id"]: route for route in manifest.get("routes") or [] if route.get("string_id")}
    issues = []
    for sid, label in labels.items():
        issues.extend(_string_path_route_issues(sid, label, routes.get(sid)))
    for string in topology.get("strings") or []:
        issues.extend(_string_path_sequence_issues(string))
    return issues


def _string_count_issues(string):
    declared, count = string.get("declared_module_count"), string.get("module_count")
    if declared is None or declared == count or (not count and string["status"] is None):
        return []
    return [{"type": "count_mismatch",
             "description": f"String {string['string_id']} declares {declared} modules but records {count}.",
             "string_id": string["string_id"], "route_id": string.get("route_id"),
             "region_id": string.get("region_id"), "source_ref": string.get("source_ref"),
             "module_ids": string.get("member_ids"),
             "declared_module_count": declared, "module_count": count}]


def _count_issues(topology):
    issues = []
    for string in topology.get("strings") or []:
        issues.extend(_string_count_issues(string))
    return issues


def _unassigned_issues(topology, manifest, *, claims=None):
    modules = topology.get("modules") or {}
    if claims is None:
        claims, _ = _raw_paths(manifest, set(modules))
    module_ids = [mid for mid, module in modules.items()
                  if not module.get("string_id") and not claims.get(mid)]
    if not module_ids:
        return []
    source_refs = [modules[mid].get("source_ref") for mid in module_ids if modules[mid].get("source_ref")]
    return [{"type": "module_membership_unresolved",
             "description": f"{len(module_ids)} component(s) belong to no string.",
             "module_ids": module_ids, "source_refs": source_refs}]


def _string_consistency_issues(string, ordered, members, shared, modules):
    sid = string["string_id"]
    base = {"string_id": sid, "route_id": string.get("route_id"),
            "region_id": string.get("region_id"), "source_ref": string.get("source_ref")}
    usable = lambda mid: mid in modules and mid not in shared
    expected_members = [mid for mid in members if usable(mid)]
    actual_members = string.get("member_ids") or []
    issues = []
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


def _consistency_issues(topology, manifest):
    modules = topology.get("modules") or {}
    claims, paths = _raw_paths(manifest, set(modules))
    shared = {mid for mid, ids in claims.items() if len(ids) > 1}
    issues = []
    for string in topology.get("strings") or []:
        ordered, members = paths.get(string["string_id"], (None, []))
        issues.extend(_string_consistency_issues(string, ordered, members, shared, modules))
    return issues


def _terminal_issues(topology):
    uses = defaultdict(list)
    for row in topology["connection_observations"]:
        terminal = row.get("terminal_candidate", row.get("terminal"))
        if terminal is not None and row.get("inverter_status") == "confirmed":
            parent = row.get("mppt") if row.get("mppt_status") == "confirmed" else None
            uses[(row.get("inverter_id"), parent, terminal)].append(row)
    issues = []
    for (inverter, _, terminal), rows in uses.items():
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


def _connection_electrical_issues(row):
    issues = []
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
            issue = {**base, "type": f"missing_{field}",
                     "description": f"String {row['string_id']} has no confirmed {field}."}
            if field != "terminal" and "partition" in row:
                zone = row["partition"]
                candidates = row.get("system_candidates")
                conflict = bool(zone.get("conflicting_codes") and zone.get("conflict_mppts"))
                if conflict:
                    candidates = [[inv, mppt] for inv in zone["inverters"] for mppt in zone["conflict_mppts"]]
                if candidates:
                    pairs = "、".join(f"{inv}/{mppt}" for inv, mppt in candidates)
                    if "inverter_choices" in zone:
                        issue["inverter_choices"] = zone["inverter_choices"]
                    if field == "inverter":
                        issue["candidate_inverter_ids"] = sorted({inv for inv, _ in candidates})
                    else:
                        issue["candidate_mppts"] = list(dict.fromkeys(mppt for _, mppt in candidates))
                    issue.update(source_refs=zone.get("review_refs", [zone["source_ref"]]),
                                 description=(
                                     f"{zone['inverters'][0]} 分区存在重号或缺号，候选为 {pairs}。" if conflict else
                                     f"分区内 {zone['string_count']} 串共 {zone['module_count']} 块，"
                                     f"多台逆变器串号和组件总数相同，本串候选为 {pairs}。"),)
                    if not conflict:
                        issue["reason"] = "interchangeable_inverters"
            issues.append(issue)
    return issues


def _electrical_issues(topology):
    issues = []
    for row in topology["connection_observations"]:
        issues.extend(_connection_electrical_issues(row))
    return issues


def _collect_issues_uncached(topology, manifest):
    issues = _unresolved_issues(topology.get("unresolved"))
    issues.extend(_missing_label_issues(topology, manifest))
    issues.extend(_path_issues(topology, manifest))
    issues.extend(_count_issues(topology))
    issues.extend(_unassigned_issues(topology, manifest))
    issues.extend(_consistency_issues(topology, manifest))
    issues.extend(_terminal_issues(topology))
    issues.extend(_electrical_issues(topology))
    return issues


def _check_node_name(identity):
    digest = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
    return f"validation.string.{digest}"


def _record_identity(string, route, label, manifest):
    uid = (string or {}).get("string_uid") or (route or {}).get("string_uid")
    if isinstance(uid, str) and uid:
        return uid
    source = route if route is not None else (string or {})
    region_id = (_region((route or {}).get("source_ref"))
                 or _region((string or {}).get("source_ref"))
                 or _region((label or {}).get("source_ref"))
                 or (manifest.get("source") or {}).get("region_id", ""))
    fallback = None
    if route is None:
        fallback = (label or {}).get("string_id") or (string or {}).get("string_id")
    return derive_string_uid(source, region_id=region_id, fallback_key=fallback)


def _string_check_dependencies(label, route, string, raw_path, modules, shared, connection, identity):
    relevant = set(raw_path["ordered"] or []) | set(raw_path["members"] or [])
    for record in (route, string):
        if record is None:
            continue
        relevant.update(record.get("member_ids") or [])
        relevant.update(record.get("ordered_module_ids") or [])
    return {
        "identity": identity,
        "label": deepcopy(label),
        "route": deepcopy(route),
        "string": deepcopy(string),
        "raw_path": {"ordered": deepcopy(raw_path["ordered"]),
                     "members": deepcopy(raw_path["members"])},
        "modules": {mid: deepcopy(module) for mid, module in modules.items() if mid in relevant},
        "shared": [mid for mid in sorted(shared) if mid in relevant],
        "connection": deepcopy(connection),
    }


def _build_string_checks(dependencies):
    label = dependencies["label"]
    route = dependencies["route"]
    string = dependencies["string"]
    connection = dependencies["connection"]
    result: dict[str, list[Any]] = {"path_route": [], "path_string": [], "count": [], "consistency": [],
              "electrical": []}
    if label is not None:
        result["path_route"] = _string_path_route_issues(label["string_id"], label, route)
    if string is not None:
        result["path_string"] = _string_path_sequence_issues(string)
        result["count"] = _string_count_issues(string)
        result["consistency"] = _string_consistency_issues(
            string, dependencies["raw_path"]["ordered"], dependencies["raw_path"]["members"],
            set(dependencies["shared"]), dependencies["modules"],
        )
    if connection is not None:
        result["electrical"] = _connection_electrical_issues(connection)
    return result


def _collect_issues_cached(topology, manifest, cache):
    strings = topology.get("strings") or []
    connections = topology["connection_observations"]
    modules = topology.get("modules") or {}
    labels = {label["string_id"]: label for label in manifest.get("labels") or [] if label.get("string_id")}
    routes = {route["string_id"]: route for route in manifest.get("routes") or [] if route.get("string_id")}
    claims, paths = _raw_paths(manifest, set(modules))
    shared = {mid for mid, ids in claims.items() if len(ids) > 1}
    string_sids = [string.get("string_id") for string in strings]
    if len(set(string_sids)) != len(string_sids):
        return _collect_issues_uncached(topology, manifest)
    aligned = (len(connections) == len(strings)
               and all(string.get("string_id") == connection.get("string_id")
                       for string, connection in zip(strings, connections)))
    string_results = []
    string_results_by_sid = {}
    for index, string in enumerate(strings):
        sid = string.get("string_id")
        label, route = labels.get(sid), routes.get(sid)
        ordered, members = paths.get(sid, (None, []))
        raw_path = {"ordered": ordered, "members": members}
        connection = connections[index] if aligned else None
        identity = _record_identity(string, route, label, manifest)
        dependencies = _string_check_dependencies(
            label, route, string, raw_path, modules, shared, connection, identity,
        )
        result = cache.compute(
            _check_node_name(identity), dependencies,
            lambda dependencies=dependencies: _build_string_checks(dependencies), version=3,
        )
        string_results.append(result)
        if sid is not None:
            string_results_by_sid[sid] = result
    label_results = {}
    for sid, label in labels.items():
        if sid in string_results_by_sid:
            continue
        route = routes.get(sid)
        ordered, members = paths.get(sid, (None, []))
        raw_path = {"ordered": ordered, "members": members}
        identity = _record_identity(None, route, label, manifest)
        dependencies = _string_check_dependencies(
            label, route, None, raw_path, modules, shared, None, identity,
        )
        label_results[sid] = cache.compute(
            _check_node_name(identity), dependencies,
            lambda dependencies=dependencies: _build_string_checks(dependencies), version=3,
        )
    issues = _unresolved_issues(topology.get("unresolved"))
    issues.extend(_missing_label_issues(topology, manifest))
    for sid in labels:
        result = string_results_by_sid[sid] if sid in string_results_by_sid else label_results[sid]
        issues.extend(result["path_route"])
    for result in string_results:
        issues.extend(result["path_string"])
    for result in string_results:
        issues.extend(result["count"])
    issues.extend(_unassigned_issues(topology, manifest, claims=claims))
    for result in string_results:
        issues.extend(result["consistency"])
    issues.extend(_terminal_issues(topology))
    if aligned:
        for result in string_results:
            issues.extend(result["electrical"])
    else:
        issues.extend(_electrical_issues(topology))
    return issues


def collect_issues(topology, manifest, *, cache: ArtifactCache | None = None):
    """Return original unresolved relations plus locating checks over the compiled topology."""
    manifest = manifest or {}
    if cache is None:
        return _collect_issues_uncached(topology, manifest)
    return _collect_issues_cached(topology, manifest, cache)
