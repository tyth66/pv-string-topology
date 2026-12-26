"""Deterministic automatic repair rules, quality checks and repair records."""

from __future__ import annotations

from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
from typing import Any

from pv_topology.contracts.issues import NON_DEFERRABLE_ISSUE_TYPES
from pv_topology.contracts.strings import base_string_id
from pv_topology.topology.compile import _SOURCE_LOCATOR_FIELDS, _locator
from pv_topology.workspace.io import read_json, write_json_atomic

from .membership import LOCAL_MEMBERSHIP_RULE, membership_candidates

REPAIR_SCHEMA_VERSION = 1
REPAIR_STATE_PATH = Path("repairs") / "state.json"
ROUTE_ORDER_RULE = "route_order_from_original_path"
DUPLICATE_MEMBER_RULE = "route_dedup_duplicate_member"
ROUTE_SPLICE_RULE = "route_splice_from_original_path"
MODULE_COMPENSATION_RULE = "route_compensate_missing_member"
LABEL_REMATCH_RULE = "label_route_rematch"
CAD_LABEL_RULE = "label_from_access_grid"
DUPLICATE_LABEL_RULE = "label_from_duplicate_access_row"
ACCESS_COLUMN_RULE = "access_table_column_recalibrate"
MPPT_VALUE = re.compile(r"^(?:MPPT|MPP|M)[-_]?\d+[A-Za-z]?$", re.IGNORECASE)
TERMINAL_VALUE = re.compile(r"^(?:\d+|PV[-_]?\d+|T[-_]?\d+|TERM[-_]?\d+|端子[-_]?\d+)$", re.IGNORECASE)

# Metrics where a decrease is an improvement. Equal values are required for non-metrics.
LOWER_IS_BETTER = (
    "open_issues", "unresolved_issues", "conflict", "ambiguous", "insufficient",
    "unsupported_edges", "unmatched_modules", "unexplained_access_cells",
    "access_fields_unverified", "access_conflicts", "access_column_mismatches",
    "labels_review", "labels_unverified",
)
HIGHER_IS_BETTER = (
    "supported", "membership_supported", "label_bindings_supported", "observed_modules", "labels_matched", "access_labels_matched", "access_fields_matched",
)
EQUAL_METRICS = ("module_count", "string_count", "assigned_module_count")
HARD_ISSUE_TYPES = frozenset({
    *NON_DEFERRABLE_ISSUE_TYPES, "terminal_conflict", "original_path_review",
    "original_path_ambiguous", "original_path_boundary", "unexplained_wiring", "unexplained_access",
    "original_access_conflict", "original_label_review", "cross_page_review", "duplicate_view_review",
    "duplicate_view_conflict", "unretained_duplicate", "duplicate_wiring_mismatch", "access_table_conflict",
    "access_table_count_conflict", "shared_access_row", "duplicate_label",
})


def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def artifact_digest(artifacts):
    return digest({field: artifacts.get(field) for field in ("topology", "manifest", "issues", "result")})


def repair_diff(base, candidate):
    base_strings, candidate_strings = _strings_by_uid(base), _strings_by_uid(candidate)
    changed_strings = sorted(key for key in set(base_strings) | set(candidate_strings)
                             if canonical_json(base_strings.get(key)) != canonical_json(candidate_strings.get(key)))
    base_issues = {issue.get("issue_id") for issue in (base.get("issues") or {}).get("issues") or []
                   if isinstance(issue, dict)}
    candidate_issues = {issue.get("issue_id") for issue in (candidate.get("issues") or {}).get("issues") or []
                        if isinstance(issue, dict)}
    base_devices = _device_signature(base.get("topology") or {})
    candidate_devices = _device_signature(candidate.get("topology") or {})
    changed_devices = sorted(
        uid for level in set(base_devices) | set(candidate_devices)
        for uid in set(base_devices.get(level, {})) | set(candidate_devices.get(level, {}))
        if base_devices.get(level, {}).get(uid) != candidate_devices.get(level, {}).get(uid))
    base_connections = _connection_signature(base.get("topology") or {})
    candidate_connections = _connection_signature(candidate.get("topology") or {})
    changed_connections = sorted(key for key in set(base_connections) | set(candidate_connections)
                                if base_connections.get(key) != candidate_connections.get(key))
    return {
        "changed_strings": changed_strings,
        "issues_removed": sorted(base_issues - candidate_issues),
        "issues_added": sorted(candidate_issues - base_issues),
        "changed_device_uids": changed_devices,
        "changed_connection_strings": changed_connections,
    }


def repair_quality(artifacts):
    result = artifacts.get("result") or {}
    reverse = result.get("reverse_check") or {}
    issues_doc = artifacts.get("issues") or {}
    raw_issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = raw_issues if isinstance(raw_issues, list) else []
    if not isinstance(issues, list):
        issues = []
    issue_types: Counter[str] = Counter()
    open_count = unresolved_count = 0
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        issue_types[str(issue.get("type") or "unknown")] += 1
        if issue.get("status") == "unresolved":
            unresolved_count += 1
        else:
            open_count += 1
    summary = result.get("topology_summary") or {}
    quality = {
        "open_issues": open_count,
        "unresolved_issues": unresolved_count,
        "issue_types": dict(sorted(issue_types.items())),
        "status": result.get("status"),
    }
    for name in LOWER_IS_BETTER[2:] + HIGHER_IS_BETTER:
        quality[name] = _count(reverse.get(name, 0))
    for name in EQUAL_METRICS:
        quality[name] = _count(summary.get(name, 0))
    quality["access_column_mismatches"] = _count(issue_types.get("access_column_mismatch", 0))
    return quality


def _strings_by_uid(artifacts):
    topology = artifacts.get("topology") or {}
    strings = topology.get("strings") if isinstance(topology, dict) else []
    if not isinstance(strings, list):
        return {}
    result = {}
    for string in strings:
        if isinstance(string, dict) and isinstance(string.get("string_uid"), str):
            result[string["string_uid"]] = string
    return result


def _changed_strings(base, candidate):
    left, right = _strings_by_uid(base), _strings_by_uid(candidate)
    if set(left) != set(right):
        return set(left) ^ set(right), True
    return {key for key in left if canonical_json(left[key]) != canonical_json(right[key])}, False


def _module_ownership(topology):
    modules = topology.get("modules") if isinstance(topology, dict) else None
    entries = modules.values() if isinstance(modules, dict) else modules or []
    result = {}
    for module in entries:
        if not isinstance(module, dict):
            continue
        uid = module.get("module_uid") or module.get("uid") or module.get("module_id")
        if isinstance(uid, str) and uid:
            result[uid] = module.get("string_id")
    return result


def _string_identity(topology):
    strings = topology.get("strings") if isinstance(topology, dict) else None
    result = {}
    for string in strings or []:
        if not isinstance(string, dict):
            continue
        uid = string.get("string_uid")
        if isinstance(uid, str) and uid:
            result[uid] = {
                "string_id": string.get("string_id"),
                "members": sorted(str(item) for item in (string.get("member_ids") or [])),
            }
    return result


def _device_signature(topology):
    devices = topology.get("devices") if isinstance(topology, dict) else None
    result = {}
    for level in ("inverters", "mppts", "terminals"):
        rows = devices.get(level) if isinstance(devices, dict) else None
        if rows is None and isinstance(topology, dict):
            rows = topology.get(level)
        mapped = {}
        for item in rows or []:
            if not isinstance(item, dict) or not isinstance(item.get("uid"), str):
                continue
            mapped[item["uid"]] = {field: deepcopy(item.get(field)) for field in (
                "code", "original_code", "code_source", "usage_status", "name", "model", "geometry")}
        result[level] = mapped
    return result


def _connection_signature(topology):
    relations = topology.get("relations") if isinstance(topology, dict) else None
    links = relations.get("string_connections") if isinstance(relations, dict) else None
    result = {}
    for link in links or []:
        if not isinstance(link, dict):
            continue
        key = link.get("string_uid") or link.get("uid")
        if not isinstance(key, str):
            continue
        entry = {}
        for level in ("inverter", "mppt", "terminal"):
            raw_target = link.get(level)
            target = raw_target if isinstance(raw_target, dict) else {}
            entry[level] = {
                "status": target.get("status"),
                "target_uid": target.get("target_uid"),
                "observed_code": target.get("observed_code"),
                "candidates": sorted(target.get("candidates") or []),
            }
        result[key] = entry
    return result


def _device_relation_signature(topology):
    relations = topology.get("relations") if isinstance(topology, dict) else None
    result = {}
    for name in ("terminal_mppts", "mppt_inverters"):
        rows = []
        for row in (relations.get(name) if isinstance(relations, dict) else None) or []:
            if not isinstance(row, dict):
                continue
            raw_target = row.get("target")
            target = raw_target if isinstance(raw_target, dict) else {}
            rows.append({
                "uid": row.get("uid"), "source_uid": row.get("source_uid"),
                "target": {
                    "status": target.get("status"), "target_uid": target.get("target_uid"),
                    "observed_code": target.get("observed_code"),
                    "candidates": sorted(target.get("candidates") or []),
                },
            })
        result[name] = sorted(rows, key=canonical_json)
    return result


def _series_signature(topology):
    relations = topology.get("relations") if isinstance(topology, dict) else None
    return {row.get("string_uid") or row.get("uid"): row
            for row in (relations.get("series") if isinstance(relations, dict) else None) or []
            if isinstance(row, dict)}


def _canonical_order(order):
    if not isinstance(order, list):
        return deepcopy(order)
    reversed_order = list(reversed(order))
    return deepcopy(order) if canonical_json(order) <= canonical_json(reversed_order) else reversed_order


def _hard_issue_signatures(artifacts):
    issues_doc = artifacts.get("issues") or {}
    raw_issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = raw_issues if isinstance(raw_issues, list) else []
    result = set()
    for issue in issues or []:
        if not isinstance(issue, dict) or issue.get("type") not in HARD_ISSUE_TYPES:
            continue
        signature = {field: deepcopy(issue.get(field)) for field in (
            "type", "string_id", "string_uid", "route_id", "region_id", "row_id", "module_id", "field")
            if issue.get(field) is not None}
        modules_value: Any = issue.get("module_ids")
        if modules_value is not None:
            signature["module_ids"] = sorted(modules_value) if isinstance(modules_value, list) else deepcopy(modules_value)
        if isinstance(issue.get("source_ref"), dict):
            ref = issue["source_ref"]
            signature["source_ref"] = {field: deepcopy(ref.get(field)) for field in (
                "source_id", "unit_id", "region_id", "page", "layout", "coordinate_frame", "bbox")
                if ref.get(field) is not None}
        for field in ("unsupported_edges", "disputed_edges", "unverified_edges", "unexplained_edges",
                      "observed_order", "observed_orders", "string_ids", "candidate_string_ids",
                      "related_uids", "candidate_uids", "target_uid", "module_uids"):
            value = issue.get(field)
            if value is None:
                continue
            if field in ("unsupported_edges", "disputed_edges", "unverified_edges", "unexplained_edges") and isinstance(value, list):
                value = sorted(sorted(edge) if isinstance(edge, list) else edge for edge in value)
            elif field == "observed_order":
                value = _canonical_order(value)
            elif field == "observed_orders" and isinstance(value, list):
                value = sorted((_canonical_order(order) for order in value), key=canonical_json)
            elif field in ("string_ids", "candidate_string_ids", "related_uids", "candidate_uids", "module_uids") and isinstance(value, list):
                value = sorted(value)
            signature[field] = deepcopy(value)
        result.add(canonical_json(signature))
    return result


def _connections_preserved(before, after, compensated):
    """A completed path may unlock its own printed legend on an already linked inverter."""
    original, revised = _connection_signature(before), _connection_signature(after)
    if original == revised:
        return None
    error = "string electrical connection changed"
    if not compensated or original.keys() != revised.keys():
        return error
    old_rows = {s["string_uid"]: s for s in before["strings"]}
    new_rows = {s["string_uid"]: s for s in after["strings"]}
    old_links = {row["string_uid"]: row for row in before["connection_observations"]}
    links = {row["string_uid"]: row for row in after["connection_observations"]}
    for key, old in original.items():
        new = revised[key]
        if old == new:
            continue
        if (key not in compensated or old_links[key]["inverter_basis"] != "inverter_unresolved"
                or old["mppt"] != new["mppt"] or old["terminal"] != new["terminal"]
                or old["inverter"] != dict(status="unresolved", target_uid=None, observed_code=None, candidates=[])):
            return error
        previous, string, link = old_rows[key], new_rows[key], links[key]
        parent = new["inverter"]
        code = parent["observed_code"]
        proof = link.get("inverter_source_ref")
        if (parent["status"] != "confirmed" or not parent["target_uid"] or parent["candidates"]
                or link["inverter_basis"] != "wiring_label_legend" or not code or code != link["inverter_id"]
                or not proof or not proof.get("seqnos") or proof["unit_id"] != string["source_ref"]["unit_id"]
                or code != string["group_id"] or code != previous["group_id"]
                or string["label_text"] != previous["label_text"] or string["source_ref"] != previous["source_ref"]
                or string["membership_reverse_status"] != "supported" or string["label_binding_status"] != "supported"):
            return error
        paths = [item["observed_order"] for item in before["unresolved"]
                 if item["type"] == "original_path_membership" and item["string_id"] == string["string_id"]]
        if len(paths) != 1 or not set(previous["member_ids"]) < set(paths[0]) == set(string["member_ids"]):
            return error
        if not any(peer["inverter_basis"] == "wiring_label_legend" and peer["inverter_id"] == code
                   and peer.get("inverter_source_ref") == proof and original[peer["string_uid"]]["inverter"] == parent
                   for peer in before["connection_observations"]):
            return error
    return None


def _label_connection_problem(before, after, allowed):
    original, revised = _connection_signature(before), _connection_signature(after)
    if set(original) != set(revised):
        return "connection set changed"
    for key, old in original.items():
        new = revised[key]
        if old == new:
            continue
        if key not in allowed:
            return "string electrical connection changed"
        for level in ("inverter", "mppt", "terminal"):
            old_field, new_field = old[level], new[level]
            if _status_rank(new_field.get("status")) < _status_rank(old_field.get("status")):
                return f"connection status regressed for {key}"
            if (old_field.get("status") == "confirmed"
                    and new_field.get("target_uid") != old_field.get("target_uid")):
                return f"confirmed connection changed for {key}"
    return _connection_order_problem(before, after, allowed)


def _connection_orders(topology):
    relations = topology.get("relations") if isinstance(topology, dict) else None
    links = relations.get("string_connections") if isinstance(relations, dict) else None
    result = {}
    for link in links or []:
        if isinstance(link, dict) and isinstance(link.get("string_uid"), str):
            result[link["string_uid"]] = deepcopy(link.get("connection_order"))
    return result


def _order_state(order):
    if not isinstance(order, dict):
        return None, None
    return order.get("status"), order.get("value")


def _connection_order_problem(before, after, allowed):
    original, revised = _connection_orders(before), _connection_orders(after)
    if set(original) != set(revised):
        return "connection order inventory changed"
    for key, old in original.items():
        new = revised[key]
        old_status, old_value = _order_state(old)
        new_status, new_value = _order_state(new)
        if (old_status, old_value) == (new_status, new_value):
            continue
        if _status_rank(new_status) < _status_rank(old_status):
            return f"connection order regressed for {key}"
        if old_status == "confirmed":
            return f"confirmed connection order changed for {key}"
        if key in allowed:
            continue
        if old_status in (None, "unresolved") and old_value is None and new_status == "confirmed":
            continue
        return "connection order changed"
    return None


def _grid_connection_problem(base, candidate, before, after, allowed):
    proof = base["result"]["reverse_check"].get("cad_label_candidate")
    if (not proof or proof != candidate["result"]["reverse_check"].get("cad_inferred_binding")
            or allowed != {proof["string_uid"]}):
        return "missing original CAD binding proof"
    key = proof["string_uid"]
    original, revised = _connection_signature(before), _connection_signature(after)
    old, new = original.pop(key), revised.pop(key)
    if original != revised or old["terminal"] != new["terminal"]:
        return "unrelated connection changed"
    anchors = {s["string_uid"] for s in before["strings"] if s["string_id"] in proof["evidence"]["anchor_codes"]}
    for level in ("inverter", "mppt"):
        if (old[level]["target_uid"] or old[level]["candidates"] or old[level]["status"] != "unresolved"
                or new[level]["status"] != "confirmed" or not new[level]["target_uid"]
                or not anchors or any(original[a][level] != new[level] for a in anchors)):
            return "connection is not the verified common input"


def _series_edges(row):
    edges, duplicates = {}, set()
    for entry in row.get("edge_observations") or []:
        if not isinstance(entry, dict):
            continue
        modules = entry.get("module_uids")
        if not isinstance(modules, list):
            modules = []
        key = tuple(sorted(str(module) for module in modules))
        if key in edges:
            duplicates.add(key)
        edges[key] = set(entry.get("evidence_uids") or [])
    return edges, duplicates


def _unresolved_edge_pairs(row):
    pairs = set()
    for entry in (row or {}).get("unresolved_edges") or []:
        if not isinstance(entry, dict):
            continue
        modules = entry.get("module_uids")
        if isinstance(modules, list) and len(modules) == 2:
            pairs.add(tuple(sorted(modules)))
    return pairs


def _series_preserved(before, after, allowed, *, allow_membership=False, membership_allowed=None,
                      reassigned=None):
    if membership_allowed is None:
        membership_allowed = set(allowed) if allow_membership else set()
    for uid, row in before.items():
        if uid not in after:
            return "series identity removed"
        if uid not in allowed:
            if canonical_json(row) != canonical_json(after[uid]):
                return "unrelated series changed"
            continue
        current = after[uid]
        old_members = sorted(row.get("module_uids") or [])
        new_members = sorted(current.get("module_uids") or [])
        if reassigned and uid in reassigned:
            if (new_members != sorted(reassigned[uid]) or current["membership"]["status"] != "confirmed"
                    or current["membership_reverse_status"] != "supported" or current["reverse_status"] != "supported"):
                return "series differs from original path membership"
        elif uid in membership_allowed:
            if not set(old_members) <= set(new_members):
                return "series membership changed"
        else:
            if old_members != new_members:
                return "series membership changed"
            old_membership = row.get("membership") if isinstance(row.get("membership"), dict) else {}
            new_membership = current.get("membership") if isinstance(current.get("membership"), dict) else {}
            if {key: old_membership.get(key) for key in ("status", "method", "basis")} != {
                    key: new_membership.get(key) for key in ("status", "method", "basis")}:
                return "series membership assessment changed"
        old_edges, _old_duplicates = _series_edges(row)
        new_edges, new_duplicates = _series_edges(current)
        if new_duplicates:
            return "series has duplicate edge observations"
        old_unresolved = _unresolved_edge_pairs(row)
        new_unresolved = _unresolved_edge_pairs(current)
        if old_unresolved & set(new_edges):
            return "unresolved series edge promoted to confirmed"
        if old_unresolved != new_unresolved:
            return "series unresolved edges changed"
        for edge, old_evidence in old_edges.items():
            if edge in new_edges:
                if not old_evidence <= new_edges[edge]:
                    return "retained series edge evidence regressed"
            elif old_evidence:
                return "supported series edge removed"
        for edge, new_evidence in new_edges.items():
            if edge not in old_edges and not new_evidence:
                return "new series edge lacks original support"
    if set(after) - set(before) - set(allowed):
        return "unrelated series added"
    return None


def _candidate_relations_complete(topology, *, base_series=None, allowed=None):
    from collections import Counter

    base_series = base_series or {}
    allowed = allowed or set()
    relations = topology.get("relations") if isinstance(topology, dict) else None
    relations = relations if isinstance(relations, dict) else {}
    strings = _strings_by_uid({"topology": topology})
    series_rows = [row for row in relations.get("series") or [] if isinstance(row, dict)]
    series_uids = [row.get("string_uid") or row.get("uid") for row in series_rows]
    string_uids = list(strings.keys())
    if Counter(series_uids) != Counter(string_uids):
        return "series coverage does not match strings"
    connections = [row for row in relations.get("string_connections") or [] if isinstance(row, dict)]
    connection_uids = [row.get("string_uid") or row.get("uid") for row in connections]
    if Counter(connection_uids) != Counter(string_uids):
        return "connection coverage does not match strings"
    devices = topology.get("devices") if isinstance(topology, dict) else None
    devices = devices if isinstance(devices, dict) else {}
    for name, level in (("terminal_mppts", "terminals"), ("mppt_inverters", "mppts")):
        rows = [row for row in relations.get(name) or [] if isinstance(row, dict)]
        device_ids = [row.get("uid") for row in devices.get(level) or [] if isinstance(row, dict)]
        if Counter(row.get("source_uid") for row in rows) != Counter(device_ids):
            return f"device parent coverage does not match {level}"
    for row in series_rows:
        uid = row.get("string_uid") or row.get("uid")
        modules = row.get("module_uids") or []
        if not modules:
            continue
        ordered = row.get("ordered_module_uids")
        segments = row.get("confirmed_segments") or []
        raw_order = row.get("order")
        order_assessment = raw_order if isinstance(raw_order, dict) else {}
        expected = set()
        if isinstance(ordered, list) and len(ordered) >= 2:
            expected = {tuple(sorted((left, right))) for left, right in zip(ordered, ordered[1:])}
        else:
            for segment in segments if isinstance(segments, list) else []:
                if isinstance(segment, list) and len(segment) >= 2:
                    expected |= {tuple(sorted((left, right))) for left, right in zip(segment, segment[1:])}
        if order_assessment.get("status") == "confirmed":
            if (not isinstance(ordered, list) or len(ordered) < 2 or sorted(ordered) != sorted(modules)
                    or segments):
                return "confirmed series order missing or inconsistent"
        elif order_assessment.get("status") == "unresolved" and ordered is not None:
            return "unresolved series order is present"
        edges, duplicates = _series_edges(row)
        if duplicates:
            return "series has duplicate edges"
        if set(edges) != expected:
            return "series edges do not match ordered members"
        withheld = row.get("unresolved_edges") or []
        unresolved_pairs = set()
        for entry in withheld if isinstance(withheld, list) else []:
            if not isinstance(entry, dict) or not isinstance(entry.get("module_uids"), list):
                return "invalid unresolved edge"
            modules_pair = entry["module_uids"]
            if len(modules_pair) != 2:
                return "invalid unresolved edge"
            if modules_pair[0] == modules_pair[1]:
                return "unresolved edge must reference two distinct modules"
            if not set(modules_pair) <= set(modules):
                return "unresolved edge references modules outside string"
            pair = tuple(sorted(modules_pair))
            if pair in unresolved_pairs or pair in edges:
                return "series edge marked both confirmed and unresolved"
            unresolved_pairs.add(pair)
        if order_assessment.get("status") == "confirmed" and withheld:
            return "confirmed series order cannot include unresolved edges"
        base_row = base_series.get(uid)
        base_edges, _ = _series_edges(base_row) if base_row is not None else ({}, set())
        for edge, evidence in edges.items():
            if evidence:
                continue
            if uid not in allowed and base_row is not None:
                continue
            if base_row is not None and edge in base_edges:
                continue
            return "series edge lacks original support"
    return None


def station_topology_complete(topology):
    if not isinstance(topology, dict):
        return False
    relations, devices = topology.get("relations"), topology.get("devices")
    return isinstance(relations, dict) and isinstance(devices, dict) and "series" in relations


def can_preview_membership(base, candidate, spec):
    """Only unchanged calibration gaps on other sheets can defer station publication."""
    components = spec.get("components") or [spec]
    if any(c["rule"] != LOCAL_MEMBERSHIP_RULE for c in components):
        return False
    if station_topology_complete(base["topology"]):
        return False
    before, after = base["result"], candidate["result"]
    if before["status"] != "needs_correction" or after["status"] != "needs_correction":
        return False
    regions = before["region_results"]
    if regions != after["region_results"]:
        return False
    targets = {target["region_id"] for target in spec["targets"]}
    if not targets or not targets <= regions.keys():
        return False
    target_units = {regions[rid]["unit_id"] for rid in targets}
    gaps = {rid for rid, row in regions.items() if row["status"] != "done"}
    if not gaps or any(regions[rid]["unit_id"] in target_units for rid in gaps):
        return False
    blockers = {"duplicate_module_ownership", "path_gap", "duplicate_member_in_route",
                "stale_correction", "invalid_continuation"}
    if any(i["type"] in blockers for a in (base, candidate) for i in a["issues"]["issues"]):
        return False
    previous = [i for i in base["issues"]["issues"] if i["type"] == "no_calibration"]
    current = [i for i in candidate["issues"]["issues"] if i["type"] == "no_calibration"]
    return previous == current and {i["region_id"] for i in current} == gaps


def _allowed_strings(base, candidate_spec):
    strings = _strings_by_uid(base)
    wanted = {target.get("string_uid") or target.get("string_id")
              for target in candidate_spec.get("targets", []) if isinstance(target, dict)}
    wanted.discard(None)
    return {uid for uid, string in strings.items()
            if uid in wanted or string.get("string_id") in wanted}


def _status_rank(value):
    return {"confirmed": 2, "inferred": 1, "unresolved": 0}.get(value, 0)


def _splice_ownership_problem(baseline, candidate, allowed, base):
    base_own, candidate_own = _module_ownership(baseline), _module_ownership(candidate)
    if set(base_own) != set(candidate_own):
        return "module set changed"
    base_strings = _strings_by_uid(base)
    allowed_ids = {(base_strings.get(uid) or {}).get("string_id")
                   for uid in allowed}
    allowed_ids.discard(None)
    for uid, base_sid in base_own.items():
        candidate_sid = candidate_own.get(uid)
        if base_sid != candidate_sid and not (base_sid is None and candidate_sid in allowed_ids):
            return "module ownership changed"
    return None


def _splice_string_problem(baseline, candidate, allowed):
    base_identity, candidate_identity = _string_identity(baseline), _string_identity(candidate)
    if set(base_identity) != set(candidate_identity):
        return "string identity changed"
    for uid, base_info in base_identity.items():
        candidate_info = candidate_identity[uid]
        if uid not in allowed:
            if base_info != candidate_info:
                return "unrelated strings changed"
            continue
        if base_info["string_id"] != candidate_info["string_id"]:
            return "string identity changed"
        if not set(base_info["members"]) <= set(candidate_info["members"]):
            return "target string members lost"
    return None


def _access_repair_problem(base, candidate, baseline, candidate_topology, allowed, candidate_spec):
    base_connections, candidate_connections = _connection_signature(baseline), _connection_signature(candidate_topology)
    if set(base_connections) != set(candidate_connections):
        return "string connection identity changed"
    target_keys = {(target.get("region_id"), target.get("row_id"))
                   for target in candidate_spec.get("targets") or []
                   if isinstance(target, dict) and target.get("kind") == "access_row"}
    allowed_codes = set()
    allowed_by_string: dict[Any, dict[str, set[str]]] = {}
    base_strings = _strings_by_uid({"topology": baseline})
    string_by_id = {info.get("string_id"): uid for uid, info in base_strings.items()
                    if isinstance(info, dict) and info.get("string_id")}
    base_manifest = base.get("manifest") or {}
    target_rows = []
    for row in base_manifest.get("access_rows") or []:
        if (row.get("region_id"), row.get("row_id")) not in target_keys:
            continue
        target_rows.append(row)
        for field in ("inverter_id", "mppt", "terminal"):
            value = row.get(field)
            if value is not None:
                allowed_codes.add(str(value))
        string_uid = string_by_id.get(row.get("string_id"))
        if string_uid:
            entry = allowed_by_string.setdefault(string_uid, {"mppt": set(), "terminal": set()})
            if row.get("terminal") is not None:
                entry["mppt"].add(str(row["terminal"]))
            if row.get("mppt") is not None:
                entry["terminal"].add(str(row["mppt"]))
    allowed_mppt_codes = set().union(*(entry["mppt"] for entry in allowed_by_string.values())) \
        if allowed_by_string else set()
    allowed_terminal_codes = set().union(*(entry["terminal"] for entry in allowed_by_string.values())) \
        if allowed_by_string else set()

    def device_code(entry):
        if not isinstance(entry, dict):
            return None
        value = entry.get("original_code")
        return value if value is not None else entry.get("code")

    def code_map(devices):
        result = {}
        for level in ("inverters", "mppts", "terminals"):
            for uid, entry in devices[level].items():
                value = device_code(entry)
                if value is not None:
                    result[uid] = str(value)
        return result

    def level_map(devices):
        result = {}
        for level in ("inverters", "mppts", "terminals"):
            for uid in devices[level]:
                result[uid] = level
        return result

    def parent_map(topology):
        raw_relations = topology.get("relations")
        relations = raw_relations if isinstance(raw_relations, dict) else {}
        result: dict[str, dict[Any, Any]] = {"mppt": {}, "terminal": {}}
        for row in relations.get("mppt_inverters") or []:
            if isinstance(row, dict) and row.get("source_uid"):
                raw_target = row.get("target")
                target = raw_target if isinstance(raw_target, dict) else {}
                result["mppt"][row["source_uid"]] = target.get("target_uid")
        for row in relations.get("terminal_mppts") or []:
            if isinstance(row, dict) and row.get("source_uid"):
                raw_target = row.get("target")
                target = raw_target if isinstance(raw_target, dict) else {}
                result["terminal"][row["source_uid"]] = target.get("target_uid")
        return result

    base_devices, candidate_devices = _device_signature(baseline), _device_signature(candidate_topology)
    if base_devices["inverters"] != candidate_devices["inverters"]:
        return "inverter inventory or usage changed"
    candidate_codes = code_map(candidate_devices)
    candidate_levels = level_map(candidate_devices)
    candidate_parents = parent_map(candidate_topology)
    for uid, row in base_connections.items():
        candidate_row = candidate_connections[uid]
        if uid not in allowed:
            if row != candidate_row:
                return "unrelated string electrical connection changed"
            continue
        if row.get("inverter") != candidate_row.get("inverter"):
            return "string inverter connection changed"
        per_string = allowed_by_string.get(uid, {"mppt": set(), "terminal": set()})
        for level in ("mppt", "terminal"):
            old = row.get(level) if isinstance(row.get(level), dict) else {}
            new = candidate_row.get(level) if isinstance(candidate_row.get(level), dict) else {}
            field_allowed = per_string.get(level, set())
            target_uid = new.get("target_uid")
            if old != new:
                observed = new.get("observed_code")
                if observed is not None and str(observed) not in field_allowed:
                    return "target connection value not supported by base access row"
                if target_uid is not None:
                    expected_level = "mppts" if level == "mppt" else "terminals"
                    if candidate_levels.get(target_uid) != expected_level:
                        return "target connection target level changed"
                    code = candidate_codes.get(target_uid)
                    if code is None or code not in field_allowed:
                        return "target connection target not supported by base access row"
                    if observed is not None and str(observed) != code:
                        return "target connection code does not match device"
                for code in new.get("candidates") or []:
                    if code is not None and str(code) not in field_allowed:
                        return "target connection candidate not supported by base access row"
            if target_uid is not None:
                expected_level = "mppts" if level == "mppt" else "terminals"
                if candidate_levels.get(target_uid) != expected_level:
                    return "target connection target level changed"
                if level == "mppt":
                    expected_parent = (candidate_row.get("inverter") or {}).get("target_uid")
                    if candidate_parents["mppt"].get(target_uid) != expected_parent:
                        return "mppt parent does not match target inverter"
                else:
                    expected_parent = (candidate_row.get("mppt") or {}).get("target_uid")
                    if candidate_parents["terminal"].get(target_uid) != expected_parent:
                        return "terminal parent does not match target mppt"
    expected_refs: dict[Any, dict[str, list[Any]]] = {}
    for row in target_rows:
        string_uid = string_by_id.get(row.get("string_id"))
        if not string_uid:
            continue
        expected_entry = expected_refs.setdefault(string_uid, {})
        for field, opposite in (("mppt", "terminal"), ("terminal", "mppt")):
            reference = row.get(f"{opposite}_source_ref")
            locator = _locator(reference, _SOURCE_LOCATOR_FIELDS)
            if locator and locator not in expected_entry.setdefault(field, []):
                expected_entry[field].append(locator)
    expected_refs = {uid: entry for uid, entry in expected_refs.items() if any(entry.values())}
    candidate_observations = {row.get("string_uid") or row.get("uid"): row
                              for row in candidate_topology.get("connection_observations") or []
                              if isinstance(row, dict)}
    for uid, expected in expected_refs.items():
        observation = candidate_observations.get(uid)
        if not isinstance(observation, dict):
            return "target connection cell evidence missing"
        for field in ("mppt", "terminal"):
            expected_locators = expected.get(field) or []
            if not expected_locators:
                continue
            actual_locator = _locator(observation.get(f"{field}_source_ref"), _SOURCE_LOCATOR_FIELDS)
            if not actual_locator:
                return "target connection cell evidence missing"
            if actual_locator not in expected_locators:
                return "target connection cell evidence changed"
    for level, allowed_level in (("mppts", allowed_mppt_codes), ("terminals", allowed_terminal_codes)):
        for uid in set(base_devices[level]) | set(candidate_devices[level]):
            old = base_devices[level].get(uid)
            new = candidate_devices[level].get(uid)
            if old == new:
                continue
            old_code, new_code = device_code(old), device_code(new)
            if old_code is not None and str(old_code) not in allowed_level:
                return "unrelated device changed"
            if new_code is not None and str(new_code) not in allowed_level:
                return "device change not supported by base access row"

    def relation_rows(topology):
        relations = topology.get("relations") or {}
        rows: Counter[Any] = Counter()
        for name in ("terminal_mppts", "mppt_inverters"):
            for row in relations.get(name) or []:
                if isinstance(row, dict):
                    rows[(name, canonical_json(row))] += 1
        return rows

    base_rows, candidate_rows = relation_rows(baseline), relation_rows(candidate_topology)
    if base_rows != candidate_rows:
        base_codes = code_map(base_devices)
        changed = list((base_rows - candidate_rows).elements()) + list((candidate_rows - base_rows).elements())
        for name, payload in changed:
            row = json.loads(payload)
            raw_target = row.get("target")
            target = raw_target if isinstance(raw_target, dict) else {}
            source_uid, target_uid = row.get("source_uid"), target.get("target_uid")
            source_code = candidate_codes.get(source_uid) or base_codes.get(source_uid)
            target_code = (candidate_codes.get(target_uid) or base_codes.get(target_uid)
                           or target.get("observed_code"))
            if name == "terminal_mppts":
                if (source_code not in allowed_terminal_codes
                        or target_code not in allowed_mppt_codes):
                    return "device parent relation changed"
            elif (source_code not in allowed_mppt_codes
                  or target_uid not in base_devices["inverters"]):
                return "device parent relation changed"
    return None

def _domain_change_problem(baseline, candidate, splice_allowed, label_allowed, reassigned):
    expected_owners = {}
    base_identity, candidate_identity = _string_identity(baseline), _string_identity(candidate)
    if set(base_identity) != set(candidate_identity):
        return "string identity changed"
    for uid, old in base_identity.items():
        new = candidate_identity[uid]
        if uid in reassigned:
            if old["string_id"] != new["string_id"] or new["members"] != sorted(reassigned[uid]):
                return "local membership differs from original paths"
            for mid in reassigned[uid]:
                key = baseline["modules"][mid]["module_uid"]
                expected_owners[key] = old["string_id"]
        elif uid in splice_allowed:
            if old["string_id"] != new["string_id"]:
                return "string identity changed"
            if not set(old["members"]) <= set(new["members"]):
                return "target string members lost"
        elif uid in label_allowed:
            if old["members"] != new["members"]:
                return "label rematch changed string membership"
        elif old != new:
            return "unrelated strings changed"
    base_owners, candidate_owners = _module_ownership(baseline), _module_ownership(candidate)
    if set(base_owners) != set(candidate_owners):
        return "module set changed"
    base_ids = {uid: info["string_id"] for uid, info in base_identity.items()}
    candidate_ids = {uid: info["string_id"] for uid, info in candidate_identity.items()}
    splice_new = {candidate_ids[uid] for uid in splice_allowed if uid in candidate_ids}
    label_old = {base_ids[uid] for uid in label_allowed if uid in base_ids}
    label_new = {candidate_ids[uid] for uid in label_allowed if uid in candidate_ids}
    for module_id, old_owner in base_owners.items():
        new_owner = candidate_owners.get(module_id)
        if module_id in expected_owners:
            if new_owner != expected_owners[module_id]:
                return "local module owner differs from original paths"
            continue
        if old_owner == new_owner:
            continue
        if old_owner is None and new_owner in splice_new:
            continue
        if old_owner in label_old and new_owner in label_new:
            continue
        return "module ownership changed"
    return None


def admissible(base, candidate, candidate_spec, *, base_topology=None):
    """Compare a repaired candidate with an independently compiled comparison baseline."""
    if (candidate.get("result") or {}).get("status") == "failed":
        return False, "candidate extraction failed", repair_quality(base), repair_quality(candidate)
    rule = candidate_spec.get("rule")
    components = candidate_spec.get("components") or [
        {"rule": rule, "targets": candidate_spec.get("targets") or []}]
    component_rules = {component.get("rule") for component in components if isinstance(component, dict)}
    has_splice = bool(component_rules & {ROUTE_SPLICE_RULE, MODULE_COMPENSATION_RULE})
    label_rules = {LABEL_REMATCH_RULE, CAD_LABEL_RULE, DUPLICATE_LABEL_RULE}
    has_label = bool(component_rules & label_rules)
    has_duplicate_label = DUPLICATE_LABEL_RULE in component_rules
    has_access = ACCESS_COLUMN_RULE in component_rules
    before, after = repair_quality(base), repair_quality(candidate)
    for metric in EQUAL_METRICS:
        if before[metric] != after[metric]:
            if (has_splice and metric == "assigned_module_count"
                    and after[metric] > before[metric]):
                continue
            return False, f"scope metric {metric} changed", before, after
    before_types, after_types = before["issue_types"], after["issue_types"]
    for kind in sorted(HARD_ISSUE_TYPES):
        if after_types.get(kind, 0) > before_types.get(kind, 0):
            return False, f"hard issue type {kind} increased", before, after
    if after["open_issues"] > before["open_issues"]:
        return False, "open issue count regressed", before, after
    for metric in LOWER_IS_BETTER:
        if after[metric] > before[metric]:
            return False, f"metric {metric} regressed", before, after
    for metric in HIGHER_IS_BETTER:
        if after[metric] < before[metric]:
            return False, f"metric {metric} regressed", before, after
    improved = any(after[metric] < before[metric] for metric in LOWER_IS_BETTER)
    improved = improved or any(after[metric] > before[metric] for metric in HIGHER_IS_BETTER)
    if not improved:
        return False, "no measurable evidence improvement", before, after
    candidate_topology = candidate.get("topology") or {}
    baseline_topology = base_topology if isinstance(base_topology, dict) else (base.get("topology") or {})
    if not station_topology_complete(baseline_topology):
        return False, "comparison baseline unavailable", before, after
    if not station_topology_complete(candidate_topology):
        return False, "candidate station relations incomplete", before, after
    allowed = _allowed_strings(base, candidate_spec)
    splice_allowed, label_allowed, access_allowed, compensated = set(), set(), set(), set()
    for component in components:
        if not isinstance(component, dict):
            continue
        component_allowed = _allowed_strings(base, {"targets": component.get("targets") or []})
        if component.get("rule") in (ROUTE_SPLICE_RULE, MODULE_COMPENSATION_RULE):
            splice_allowed |= component_allowed
            if component.get("rule") == MODULE_COMPENSATION_RULE:
                compensated |= component_allowed
        elif component.get("rule") in label_rules:
            label_allowed |= component_allowed
        elif component.get("rule") == ACCESS_COLUMN_RULE:
            access_allowed |= component_allowed
    reassigned = {}
    if LOCAL_MEMBERSHIP_RULE in component_rules:
        # Derive the authorized transfers from the original observations, never from candidate claims.
        proposals = {canonical_json(spec["targets"]): spec for spec in membership_candidates(base, set())}
        for component in components:
            if component["rule"] != LOCAL_MEMBERSHIP_RULE:
                continue
            proposal = proposals.get(canonical_json(component["targets"]))
            if not proposal:
                return False, "local membership lacks unique original evidence", before, after
            for target, change in zip(proposal["targets"], proposal["corrections"]):
                if change not in candidate_spec["corrections"]:
                    return False, "incomplete local membership correction", before, after
                reassigned[target["string_uid"]] = change["ordered_module_ids"]
    if has_splice or has_label or reassigned:
        domain_problem = _domain_change_problem(
            baseline_topology, candidate_topology, splice_allowed, label_allowed, reassigned)
        if domain_problem:
            return False, domain_problem, before, after
    else:
        if _module_ownership(baseline_topology) != _module_ownership(candidate_topology):
            return False, "module ownership changed", before, after
        if _string_identity(baseline_topology) != _string_identity(candidate_topology):
            return False, "string identity or membership changed", before, after
    relation_problem = _candidate_relations_complete(
        candidate_topology, base_series=_series_signature(baseline_topology), allowed=allowed)
    if relation_problem:
        return False, relation_problem, before, after
    if has_access:
        access_problem = _access_repair_problem(
            base, candidate, baseline_topology, candidate_topology, access_allowed, candidate_spec)
        if access_problem:
            return False, access_problem, before, after
    else:
        if _device_signature(baseline_topology) != _device_signature(candidate_topology):
            return False, "device inventory or usage changed", before, after
        if _device_relation_signature(baseline_topology) != _device_relation_signature(candidate_topology):
            return False, "device parent relation changed", before, after
        if rule == CAD_LABEL_RULE:
            connection_problem = _grid_connection_problem(base, candidate, baseline_topology, candidate_topology, allowed)
        elif has_duplicate_label:
            connection_problem = _label_connection_problem(baseline_topology, candidate_topology, allowed)
        else:
            connection_problem = _connections_preserved(baseline_topology, candidate_topology, compensated)
        if connection_problem:
            return False, connection_problem, before, after
    order_problem = _connection_order_problem(baseline_topology, candidate_topology, allowed)
    if order_problem:
        return False, order_problem, before, after
    series_allowed = set(allowed) - access_allowed if has_access else set(allowed)
    membership_allowed = splice_allowed & series_allowed
    series_problem = _series_preserved(
        _series_signature(baseline_topology), _series_signature(candidate_topology),
        series_allowed, membership_allowed=membership_allowed,
        reassigned={uid: [baseline_topology["modules"][mid]["module_uid"] for mid in members]
                    for uid, members in reassigned.items()})
    if series_problem:
        return False, series_problem, before, after
    changed, identity_changed = _changed_strings(base, candidate)
    if identity_changed:
        return False, "string identity changed", before, after
    if changed - allowed:
        return False, "unrelated strings changed", before, after
    base_strings, candidate_strings = _strings_by_uid(base), _strings_by_uid(candidate)
    for uid in allowed & changed:
        base_status = base_strings[uid].get("evidence_status") or {}
        candidate_status = candidate_strings[uid].get("evidence_status") or {}
        for field in set(base_status) | set(candidate_status):
            if _status_rank(candidate_status.get(field)) < _status_rank(base_status.get(field)):
                if (has_duplicate_label and field == "label"
                        and base_status.get(field) == "confirmed"
                        and candidate_status.get(field) == "inferred"):
                    continue
                return False, f"evidence status {field} regressed for {uid}", before, after
    if _hard_issue_signatures(candidate) - _hard_issue_signatures(base):
        return False, "hard issue moved or introduced", before, after
    return True, "evidence improved without regression", before, after

def _correction_target_key(change):
    if not isinstance(change, dict):
        return None
    kind = change.get("type")
    region = change.get("region_id")
    route = change.get("route_id")
    if kind in ("route", "label") and route is not None:
        return ("route", region, route)
    if kind == "electrical" and route is not None:
        return ("electrical", region, route)
    if kind == "access_row":
        return ("row", region, change.get("row_id"))
    if kind == "continuation":
        return ("continuation", region, change.get("from_route_id"), change.get("to_route_id"))
    if kind == "unresolved":
        return ("issue", change.get("issue_id"))
    return (kind, region, route or change.get("issue_id"))


def protected_targets(changes):
    return {key for change in (changes or []) if (key := _correction_target_key(change)) is not None}


def _valid_order(order):
    return (isinstance(order, list) and len(order) >= 2 and all(isinstance(item, str) and item for item in order)
            and len(set(order)) == len(order))


def _route_candidates(plan, artifacts):
    protected = protected_targets(plan.changes)
    topology = artifacts.get("topology") or {}
    manifest = artifacts.get("manifest") or {}
    strings = topology.get("strings") if isinstance(topology, dict) else []
    strings = [item for item in strings or [] if isinstance(item, dict)]
    routes = [item for item in (manifest.get("routes") if isinstance(manifest, dict) else []) or []
              if isinstance(item, dict)]
    issues_doc = artifacts.get("issues") or {}
    raw_issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = raw_issues if isinstance(raw_issues, list) else []
    candidates, seen = [], set()
    for issue in sorted((item for item in issues or [] if isinstance(item, dict)), key=lambda item: str(item.get("issue_id"))):
        if issue.get("type") != "original_order_conflict" or issue.get("status") == "unresolved":
            continue
        observed = issue.get("observed_order")
        if not isinstance(observed, list) or not _valid_order(observed):
            continue
        string_id = issue.get("string_id")
        matches = [item for item in strings if item.get("string_id") == string_id] if string_id else []
        if len(matches) != 1:
            continue
        string = matches[0]
        members = string.get("member_ids") or string.get("ordered_module_ids")
        if not isinstance(members, list) or set(members) != set(observed):
            continue
        region_id = string.get("region_id") or issue.get("region_id")
        route_id = string.get("route_id") or issue.get("route_id")
        if not region_id or not route_id:
            continue
        target = ("route", region_id, route_id)
        if target in protected:
            continue
        route = next((item for item in routes if item.get("route_id") == route_id
                      and item.get("source_ref", {}).get("region_id") == region_id), None)
        if route is not None:
            if route.get("status") not in (None, "traced"):
                continue
            if route.get("direction_basis") not in (None, "canonical"):
                continue
            existing_order = route.get("ordered_module_ids")
            if existing_order == observed:
                continue
            if existing_order is not None and (not isinstance(existing_order, list) or set(existing_order) != set(observed)):
                continue
        correction = {
            "type": "route", "region_id": region_id, "route_id": route_id,
            "ordered_module_ids": list(observed),
            "basis": "自动修复：独立反向核验在原始线路中得到唯一组件顺序。",
        }
        spec = {
            "rule": ROUTE_ORDER_RULE, "rule_version": 1,
            "targets": [{"kind": "route", "region_id": region_id, "route_id": route_id,
                         "string_id": string_id, "string_uid": string.get("string_uid")}],
            "issue_ids": [issue.get("issue_id")],
            "corrections": [correction],
            "basis": correction["basis"],
            "evidence_refs": [ref for ref in (issue.get("source_ref"),) if isinstance(ref, dict)],
        }
        identity = canonical_json({"rule": spec["rule"], "targets": spec["targets"],
                                   "corrections": spec["corrections"]})
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append(spec)
    return candidates


def _duplicate_member_candidates(plan, artifacts):
    protected = protected_targets(plan.changes)
    topology = artifacts.get("topology") or {}
    manifest = artifacts.get("manifest") or {}
    strings = topology.get("strings") if isinstance(topology, dict) else []
    strings = [item for item in strings or [] if isinstance(item, dict)]
    routes = [item for item in (manifest.get("routes") if isinstance(manifest, dict) else []) or []
              if isinstance(item, dict)]
    issues_doc = artifacts.get("issues") or {}
    raw_issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = raw_issues if isinstance(raw_issues, list) else []
    candidates = []
    for issue in sorted((item for item in issues or [] if isinstance(item, dict)), key=lambda item: str(item.get("issue_id"))):
        if issue.get("type") != "duplicate_member_in_route" or issue.get("status") == "unresolved":
            continue
        string_id = issue.get("string_id")
        matches = [item for item in strings if item.get("string_id") == string_id] if string_id else []
        if len(matches) != 1:
            continue
        string = matches[0]
        region_id = issue.get("region_id") or string.get("region_id")
        route_id = issue.get("route_id") or string.get("route_id")
        if not region_id or not route_id or ("route", region_id, route_id) in protected:
            continue
        route = next((item for item in routes if item.get("route_id") == route_id
                      and item.get("source_ref", {}).get("region_id") == region_id), None)
        if route is None or route.get("status") not in (None, "traced"):
            continue
        if route.get("direction_basis") not in (None, "canonical"):
            continue
        ordered = route.get("ordered_module_ids")
        if not isinstance(ordered, list) or len(ordered) == len(set(ordered)):
            continue
        deduped = list(dict.fromkeys(ordered))
        if len(deduped) < 2:
            continue
        correction = {
            "type": "route", "region_id": region_id, "route_id": route_id,
            "ordered_module_ids": deduped,
            "basis": "自动修复：删除线路修正中重复列出的组件，保留原顺序。",
        }
        candidates.append({
            "rule": DUPLICATE_MEMBER_RULE, "rule_version": 1,
            "targets": [{"kind": "route", "region_id": region_id, "route_id": route_id,
                         "string_id": string_id, "string_uid": string.get("string_uid")}],
            "issue_ids": [issue.get("issue_id")], "corrections": [correction],
            "basis": correction["basis"],
            "evidence_refs": [ref for ref in (issue.get("source_ref"),) if isinstance(ref, dict)],
        })
    return candidates


def _route_splice_candidates(plan, artifacts):
    protected = protected_targets(plan.changes)
    topology = artifacts.get("topology") or {}
    manifest = artifacts.get("manifest") or {}
    raw_modules = topology.get("modules")
    modules = raw_modules if isinstance(raw_modules, dict) else {}
    strings = [item for item in (topology.get("strings") if isinstance(topology, dict) else []) or []
               if isinstance(item, dict)]
    routes = [item for item in (manifest.get("routes") if isinstance(manifest, dict) else []) or []
              if isinstance(item, dict)]
    issues_doc = artifacts.get("issues") or {}
    raw_issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = raw_issues if isinstance(raw_issues, list) else []
    owners = {}
    for string in strings:
        sid = string.get("string_id")
        for mid in [*(string.get("member_ids") or []), *(string.get("ordered_module_ids") or [])]:
            if sid and mid:
                owners[mid] = sid
    for module_id, module in modules.items():
        if isinstance(module, dict) and module.get("string_id") and module_id not in owners:
            owners[module_id] = module["string_id"]
    candidates, seen = [], set()
    for issue in sorted((item for item in issues or [] if isinstance(item, dict)), key=lambda item: str(item.get("issue_id"))):
        if issue.get("type") not in ("original_order_conflict", "original_path_membership") \
                or issue.get("status") == "unresolved":
            continue
        rule_name = (MODULE_COMPENSATION_RULE if issue.get("type") == "original_path_membership"
                     else ROUTE_SPLICE_RULE)
        observed = issue.get("observed_order")
        if not isinstance(observed, list) or not _valid_order(observed):
            continue
        string_id = issue.get("string_id")
        matches = [item for item in strings if item.get("string_id") == string_id] if string_id else []
        if len(matches) != 1:
            continue
        string = matches[0]
        members = string.get("member_ids") or string.get("ordered_module_ids")
        if not isinstance(members, list) or not set(members) < set(observed):
            continue
        if not set(observed) <= set(modules):
            continue
        extra = set(observed) - set(members)
        if any(owners.get(mid) not in (None, string_id) for mid in extra):
            continue
        region_id = issue.get("region_id") or string.get("region_id")
        route_id = issue.get("route_id") or string.get("route_id")
        if not region_id or not route_id or ("route", region_id, route_id) in protected:
            continue
        route = next((item for item in routes if item.get("route_id") == route_id
                      and item.get("source_ref", {}).get("region_id") == region_id), None)
        if route is None or route.get("status") not in (None, "traced"):
            continue
        if route.get("direction_basis") not in (None, "canonical"):
            continue
        existing = route.get("ordered_module_ids")
        if existing is not None and set(existing) != set(members):
            continue
        if existing == observed:
            continue
        correction = {
            "type": "route", "region_id": region_id, "route_id": route_id,
            "ordered_module_ids": list(observed),
            "basis": "自动修复：原图连续线路唯一经过路径补齐短断点缺少的组件。",
        }
        spec = {
            "rule": rule_name, "rule_version": 1,
            "targets": [{"kind": "route", "region_id": region_id, "route_id": route_id,
                         "string_id": string_id, "string_uid": string.get("string_uid")}],
            "issue_ids": [issue.get("issue_id")], "corrections": [correction],
            "basis": correction["basis"],
            "evidence_refs": [ref for ref in (issue.get("source_ref"),) if isinstance(ref, dict)],
        }
        identity = canonical_json({"rule": spec["rule"], "targets": spec["targets"],
                                   "corrections": spec["corrections"]})
        if identity in seen:
            continue
        seen.add(identity)
        candidates.append(spec)
    return candidates


def _route_member_count(route):
    return len(route.get("ordered_module_ids") or route.get("member_ids") or [])


def _route_path_matches(route, candidate):
    reference = route.get("source_ref") or {}
    matched = 0
    for key in ("page", "region_id", "seqnos", "path_items", "coordinate_frame"):
        if candidate.get(key) is not None:
            if reference.get(key) != candidate[key]:
                return False
            matched += 1
    return matched > 0 and any(candidate.get(key) is not None for key in ("seqnos", "path_items"))


def _label_rematch_candidates(plan, artifacts):
    protected = protected_targets(plan.changes)
    manifest = artifacts.get("manifest") or {}
    topology = artifacts.get("topology") or {}
    issues_doc = artifacts.get("issues") or {}
    raw_issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = raw_issues if isinstance(raw_issues, list) else []
    routes = [item for item in (manifest.get("routes") if isinstance(manifest, dict) else []) or []
              if isinstance(item, dict)]
    labels = [item for item in (manifest.get("labels") if isinstance(manifest, dict) else []) or []
              if isinstance(item, dict)]
    strings = [item for item in (topology.get("strings") if isinstance(topology, dict) else []) or []
               if isinstance(item, dict)]
    relations = []
    for issue in sorted((item for item in issues or [] if isinstance(item, dict)),
                        key=lambda item: str(item.get("issue_id"))):
        kind = issue.get("type") or issue.get("reason")
        if kind not in ("pdf_label_route_match", "missing_label") or issue.get("status") == "unresolved":
            continue
        token = issue.get("label_text")
        label_ref = issue.get("source_ref") if isinstance(issue.get("source_ref"), dict) else None
        label_id = issue.get("candidate_string_id") or issue.get("string_id")
        declared = issue.get("declared_count")
        route_candidates = []
        if kind == "pdf_label_route_match":
            paths = [item for item in issue.get("candidate_paths") or [] if isinstance(item, dict)]
        else:
            route_id = issue.get("route_id")
            matches = [item for item in routes if item.get("route_id") == route_id] if route_id else []
            if len(matches) != 1:
                continue
            route_candidates = [matches[0]]
            options = [item for item in issue.get("candidate_labels") or [] if isinstance(item, dict)]
            if len(options) != 1:
                continue
            option = options[0]
            token = option.get("label_text") or token
            label_ref = option.get("source_ref") if isinstance(option.get("source_ref"), dict) else label_ref
            label_id = option.get("string_id") or option.get("parsed_id") or label_id
            declared = option.get("plan_count", declared)
        token_text = str(token).strip() if token is not None else ""
        if not token_text or "?" in token_text:
            continue
        if not label_id or declared is None:
            match = re.match(r"^(.*?)(?:\((\d+)\))?$", token_text)
            if match:
                if not label_id:
                    label_id = match.group(1).strip()
                if declared is None and match.group(2):
                    declared = int(match.group(2))
        if not label_id:
            continue
        if kind == "pdf_label_route_match":
            if declared is not None:
                paths = [item for item in paths if item.get("member_count") == declared]
            matched_routes = []
            for path in paths:
                for route in routes:
                    if not _route_path_matches(route, path):
                        continue
                    member_count = path.get("member_count")
                    if member_count is not None and _route_member_count(route) != member_count:
                        continue
                    matched_routes.append(route)
            unique = {}
            for route in matched_routes:
                route_key = (route.get("source_ref", {}).get("region_id"),
                             route.get("route_id") or route.get("string_id"))
                unique[route_key] = route
            route_candidates = list(unique.values())
        if label_ref is None:
            continue
        bbox = label_ref.get("bbox")
        if not (isinstance(bbox, (list, tuple)) and len(bbox) == 4):
            continue
        entries = []
        for route in route_candidates:
            if declared is not None and _route_member_count(route) != declared:
                continue
            raw_route_ref = route.get("source_ref")
            route_ref = raw_route_ref if isinstance(raw_route_ref, dict) else {}
            region_id = route_ref.get("region_id") or issue.get("region_id") or label_ref.get("region_id")
            route_id = route.get("route_id") or route.get("string_id")
            if not region_id or not route_id or ("route", region_id, route_id) in protected:
                continue
            existing_labels = [label for label in labels if label.get("route_id") == route_id]
            if any(label.get("label_text") for label in existing_labels):
                continue
            string = next((item for item in strings if item.get("route_id") == route_id), None)
            if string is None:
                continue
            entries.append({
                "route_key": (region_id, route_id), "route": route, "string": string,
                "route_ref": route_ref,
            })
        if not entries:
            continue
        relations.append({
            "issue": issue, "kind": kind, "label_ref": label_ref, "label_id": label_id,
            "token": token_text, "bbox": list(bbox), "declared": declared,
            "label_key": (label_id, token_text, tuple(bbox)), "entries": entries,
        })
    by_route: dict[Any, list[Any]] = {}
    for relation in relations:
        for entry in relation["entries"]:
            by_route.setdefault(entry["route_key"], []).append(relation)
    candidates = []
    for relation in relations:
        if len(relation["entries"]) != 1:
            continue
        entry = relation["entries"][0]
        route_relations = by_route.get(entry["route_key"], [])
        if len(route_relations) != 1:
            continue
        if len({item["label_key"] for item in route_relations}) != 1:
            continue
        issue = relation["issue"]
        region_id, route_id = entry["route_key"]
        correction = {
            "type": "label", "region_id": region_id, "route_id": route_id,
            "string_id": relation["label_id"], "bbox": relation["bbox"],
            "label_text": relation["token"], "status": "inferred",
            "basis": "自动修复：原图未匹配标签与唯一候选线路的组件数量一致。",
        }
        if relation["declared"] is not None:
            correction["count"] = relation["declared"]
        targets = [{"kind": "label", "region_id": region_id, "route_id": route_id,
                    "string_id": relation["label_id"],
                    "original_string_id": entry["string"].get("string_id"),
                    "string_uid": entry["string"].get("string_uid")}]
        candidates.append({
            "rule": LABEL_REMATCH_RULE, "rule_version": 1, "targets": targets,
            "issue_ids": [issue.get("issue_id")], "corrections": [correction],
            "basis": correction["basis"],
            "evidence_refs": [ref for ref in (relation["label_ref"], entry["route_ref"])
                              if isinstance(ref, dict)],
        })
    return candidates







NEIGHBOR_LABEL_MAX_GAP = 80.0


def _normalized_label_code(value):
    if not isinstance(value, str):
        return ""
    base, _count_value = base_string_id(value)
    return "".join(base.split())


def _label_box_gap(left, right):
    try:
        lx1, ly1, lx2, ly2 = (float(item) for item in left)
        rx1, ry1, rx2, ry2 = (float(item) for item in right)
    except (TypeError, ValueError):
        return None
    dx = max(0.0, rx1 - lx2, lx1 - rx2)
    dy = max(0.0, ry1 - ly2, ly1 - ry2)
    return (dx * dx + dy * dy) ** 0.5


def _has_source_evidence(reference):
    return (
        isinstance(reference, dict)
        and isinstance(reference.get("bbox"), (list, tuple))
        and len(reference["bbox"]) == 4
        and any(reference.get(key) is not None for key in ("page", "layout", "unit_id", "region_id"))
    )


def _same_label_surface(left, right):
    if not isinstance(left, dict) or not isinstance(right, dict):
        return False
    return all(left.get(key) == right.get(key) for key in (
        "source_id", "unit_id", "page", "layout", "coordinate_frame",
    ))


def _nearest_label_group(labels, source_reference, bbox, excluded):
    if not _has_source_evidence(source_reference) or not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        return None
    candidates = []
    for label in labels:
        if not isinstance(label, dict):
            continue
        string_id = label.get("string_id")
        if not isinstance(string_id, str) or string_id in excluded:
            continue
        reference = label.get("source_ref")
        if not isinstance(reference, dict) or not _same_label_surface(source_reference, reference):
            continue
        group = label.get("group_id")
        if not isinstance(group, str) or not group:
            continue
        gap = _label_box_gap(bbox, reference.get("bbox"))
        if gap is None or gap > NEIGHBOR_LABEL_MAX_GAP:
            continue
        candidates.append((gap, string_id, group, label))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (item[0], item[1]))
    nearest_gap = candidates[0][0]
    groups = {item[2] for item in candidates if item[0] <= nearest_gap + 1.0}
    if len(groups) != 1:
        return None
    group = next(iter(groups))
    label = next(item[3] for item in candidates if item[2] == group)
    return {"group": group, "label": label, "gap": nearest_gap}


def _duplicate_candidate(chosen, other, code, target_code, target_group, target_count, basis, issue_ids, evidence_refs):
    raw_text = chosen["label"].get("label_text") or chosen["raw_code"] or code
    correction = {
        "type": "label", "region_id": chosen["region_id"],
        "route_id": chosen["route"]["route_id"], "string_id": target_code,
        "label_text": raw_text, "bbox": list(chosen["bbox"]), "status": "inferred",
        "basis": basis, "count": target_count, "group_id": target_group,
        "printed_string_id": chosen["label"].get("original_string_id") or code,
        "resolves_duplicate": True,
    }
    target = {
        "kind": "label", "region_id": chosen["region_id"],
        "route_id": chosen["route"]["route_id"], "string_id": target_code,
        "original_string_id": chosen["string_id"], "string_uid": chosen["string"]["string_uid"],
    }
    related_target = {
        "kind": "label", "region_id": other["region_id"],
        "route_id": other["route"]["route_id"], "string_id": other["string_id"],
        "original_string_id": other["string_id"], "string_uid": other["string"]["string_uid"],
    }
    return {
        "rule": DUPLICATE_LABEL_RULE, "rule_version": 1,
        "targets": [target, related_target], "issue_ids": issue_ids,
        "corrections": [correction], "basis": basis, "evidence_refs": evidence_refs,
    }


def _complete_sequences(pairs, labels, existing_codes, issues):
    """Without an access table, require two complete groups and an internal numbering gap."""
    pending: dict[tuple, list] = {}
    for code, records in pairs:
        assigned = [r for r in records if r["label"].get("group_id")]
        if len(assigned) != 1:
            continue
        original, = assigned
        extra = next(r for r in records if r is not original)
        source, _, suffix = code.rpartition("-")
        if (not suffix.isdecimal() or source != original["label"]["group_id"]
                or source != original["string"].get("group_id") or original["groups"] != {source}
                or extra["string"].get("group_id") or len(extra["groups"]) != 1
                or original["region_id"] != extra["region_id"]
                or not _same_label_surface(original["label"]["source_ref"], extra["label"]["source_ref"])
                or any(r["route"].get("status") != "traced" or not _has_source_evidence(r["label"]["source_ref"])
                       or any(_normalized_label_code(v) != code for v in (
                           r["string_id"], r["label"].get("label_text"), r["string"].get("original_code")
                       )) for r in records)):
            continue
        group, = extra["groups"]
        if group == source or f"{group}-{suffix}" in existing_codes:
            continue
        pending.setdefault((extra["region_id"], source, group), []).append((suffix, extra, original))
    candidates = []
    for (region, source, group), duplicates in pending.items():
        reference = duplicates[0][1]["label"]["source_ref"]
        numbers: dict[str, dict[int, dict]] = {source: {}, group: {}}
        for label in labels:
            prefix = label.get("group_id")
            if prefix not in numbers:
                continue
            ref = label.get("source_ref")
            name, _, digits = _normalized_label_code(label.get("string_id")).rpartition("-")
            if (name != prefix or not digits.isdecimal() or int(digits) in numbers[prefix]
                    or not _has_source_evidence(ref) or not _same_label_surface(reference, ref)
                    or ref.get("region_id") != region):
                break
            numbers[prefix][int(digits)] = ref
        else:
            current = numbers[group]
            missing = {int(n) for n, _, _ in duplicates}
            complete = current.keys() | missing
            if (not current or len(missing) != len(duplicates) or missing.intersection(current)
                    or min(missing) <= min(current) or max(missing) >= max(current)
                    or sorted(complete) != list(range(1, len(complete) + 1))
                    or not missing <= numbers[source].keys()
                    or sorted(numbers[source]) != list(range(1, len(numbers[source]) + 1))):
                continue
            for suffix, chosen, other in duplicates:
                code, target = chosen["code"], f"{group}-{suffix}"
                issue_ids = sorted({issue["issue_id"] for issue in issues if issue.get("issue_id") and (
                    issue.get("string_id") == chosen["string_id"]
                    and issue.get("type") in {"duplicate_label", "missing_inverter", "missing_mppt"}
                    or issue.get("string_id") == other["string_id"] and issue.get("type") == "duplicate_label"
                )})
                refs = [r[key]["source_ref"] for r in (chosen, other) for key in ("label", "route")]
                refs.extend((current[max(i for i in current if i < int(suffix))],
                             current[min(i for i in current if i > int(suffix))]))
                basis = (f"同一区域两处印刷 {code}，一处已定位到 {source}，另一处仅有 {group} 候选。"
                         f"{source} 编号完整，{group} 补齐缺号后连续 1–{len(complete)}，该处推断为 {target}。")
                candidates.append(_duplicate_candidate(
                    chosen, other, code, target, group, chosen["count"], basis, issue_ids, refs,
                ))
    return candidates


def _diagnose_duplicate_labels(plan, artifacts):
    """Resolve an obvious printed duplicate when access counts and neighbors identify one path."""
    manifest = artifacts.get("manifest") or {}
    topology = artifacts.get("topology") or {}
    issues_doc = artifacts.get("issues") or {}
    issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = [item for item in (issues if isinstance(issues, list) else []) if isinstance(item, dict)]
    labels = [item for item in (manifest.get("labels") if isinstance(manifest, dict) else []) or []
              if isinstance(item, dict)]
    routes = [item for item in (manifest.get("routes") if isinstance(manifest, dict) else []) or []
              if isinstance(item, dict)]
    rows = [item for item in (manifest.get("access_rows") if isinstance(manifest, dict) else []) or []
            if isinstance(item, dict)]
    strings = topology.get("strings") if isinstance(topology, dict) else []
    strings = [item for item in (strings or []) if isinstance(item, dict)]
    unresolved_duplicates = {
        item.get("string_id"): item
        for item in (manifest.get("unresolved") if isinstance(manifest, dict) else []) or []
        if isinstance(item, dict) and (item.get("reason") or item.get("type")) == "duplicate_label"
    }
    duplicate_entries = []
    seen: set[str] = set()
    for issue in issues:
        kind = issue.get("type") or issue.get("reason")
        if kind != "duplicate_label":
            continue
        string_id = issue.get("string_id")
        if not isinstance(string_id, str) or not string_id or string_id in seen:
            continue
        seen.add(string_id)
        fallback = unresolved_duplicates.get(string_id, {})
        raw_code = issue.get("original_string_id") or fallback.get("original_string_id")
        code = _normalized_label_code(raw_code or string_id)
        groups = issue.get("candidate_group_ids") or fallback.get("candidate_group_ids") or []
        duplicate_entries.append({
            "string_id": string_id, "code": code, "raw_code": raw_code,
            "issue_id": issue.get("issue_id"), "groups": {item for item in groups if isinstance(item, str)},
        })
    for string_id, item in unresolved_duplicates.items():
        if not isinstance(string_id, str) or string_id in seen:
            continue
        seen.add(string_id)
        raw_code = item.get("original_string_id")
        duplicate_entries.append({
            "string_id": string_id, "code": _normalized_label_code(raw_code or string_id),
            "raw_code": raw_code, "issue_id": None,
            "groups": {value for value in item.get("candidate_group_ids") or [] if isinstance(value, str)},
        })
    by_code: dict[str, list[dict[str, Any]]] = {}
    for entry in duplicate_entries:
        if entry["code"]:
            by_code.setdefault(entry["code"], []).append(entry)
    labels_by_id = {item.get("string_id"): item for item in labels if isinstance(item.get("string_id"), str)}
    routes_by_id = {item.get("route_id"): item for item in routes if isinstance(item.get("route_id"), str)}
    strings_by_id = {item.get("string_id"): item for item in strings if isinstance(item.get("string_id"), str)}
    protected = protected_targets(plan.changes)
    unmatched = []
    for issue in issues:
        kind = issue.get("type") or issue.get("reason")
        if kind != "access_row_unmatched":
            continue
        code = _normalized_label_code(issue.get("string_id"))
        matches = [row for row in rows if _normalized_label_code(row.get("string_id")) == code]
        if code and len(matches) == 1:
            unmatched.append((issue, matches[0], code))
    existing_codes = {_normalized_label_code(item.get("string_id")) for item in labels}
    existing_codes.update(_normalized_label_code(item.get("original_string_id")) for item in labels)
    existing_codes.discard("")
    candidates = []
    used_targets: set[tuple[str, str]] = set()
    sequence_pairs = []
    for code, entries in sorted(by_code.items()):
        if len(entries) != 2:
            continue
        records = []
        usable = True
        for entry in entries:
            label = labels_by_id.get(entry["string_id"])
            if label is None:
                usable = False
                break
            route_id = label.get("route_id")
            route = routes_by_id.get(route_id) if isinstance(route_id, str) else None
            reference = label.get("source_ref")
            if route is None or not isinstance(reference, dict):
                usable = False
                break
            region_id = reference.get("region_id") or route.get("source_ref", {}).get("region_id")
            page = reference.get("page")
            bbox = reference.get("bbox")
            count = _route_member_count(route)
            string = strings_by_id.get(entry["string_id"])
            if (not isinstance(region_id, str) or not isinstance(page, int) or count <= 0
                    or ("route", region_id, route_id) in protected or string is None
                    or not isinstance(string.get("string_uid"), str)):
                usable = False
                break
            if entry.get("issue_id") and ("issue", entry["issue_id"]) in protected:
                usable = False
                break
            records.append({**entry, "label": label, "route": route, "region_id": region_id,
                            "page": page, "bbox": bbox, "count": count, "string": string})
        if not usable or len(records) != 2:
            continue
        if not rows:
            sequence_pairs.append((code, records))
            continue
        original_rows = [row for row in rows if _normalized_label_code(row.get("string_id")) == code]
        if len(original_rows) != 1:
            continue
        original_row = original_rows[0]
        original_count = original_row.get("count")
        original_group = original_row.get("group_id")
        if isinstance(original_count, bool) or not isinstance(original_count, int):
            continue
        if not isinstance(original_group, str) or not original_group:
            continue
        if not _has_source_evidence(original_row.get("source_ref")):
            continue
        exclude = {item["string_id"] for item in records}
        for record in records:
            record["nearest"] = _nearest_label_group(
                labels, record["label"].get("source_ref"), record["bbox"], exclude,
            )
        for issue, row, target_code in unmatched:
            if target_code == code or target_code in existing_codes:
                continue
            if not _has_source_evidence(row.get("source_ref")):
                continue
            target_count = row.get("count")
            target_group = row.get("group_id")
            if isinstance(target_count, bool) or not isinstance(target_count, int):
                continue
            if not isinstance(target_group, str) or not target_group or target_group == original_group:
                continue
            assignments = []
            for index, chosen in enumerate(records):
                other = records[1 - index]
                if chosen["count"] != target_count or other["count"] != original_count:
                    continue
                near = chosen.get("nearest")
                other_near = other.get("nearest")
                if not near or not other_near:
                    continue
                if near["group"] != target_group or other_near["group"] != original_group:
                    continue
                assignments.append((chosen, other, near, other_near))
            if len(assignments) != 1:
                continue
            chosen, other, near, other_near = assignments[0]
            if target_group not in chosen["groups"] or original_group not in other["groups"]:
                continue
            if (chosen["route"]["route_id"], target_code) in used_targets:
                continue
            used_targets.add((chosen["route"]["route_id"], target_code))
            raw_text = chosen["label"].get("label_text") or chosen["raw_code"] or code
            issue_ids = sorted({
                item["issue_id"] for item in records if isinstance(item.get("issue_id"), str)
            } | ({issue["issue_id"]} if isinstance(issue.get("issue_id"), str) else set()))
            for shared in issues:
                if (shared.get("type") or shared.get("reason")) == "shared_access_row":
                    candidates_ids = shared.get("candidate_string_ids") or []
                    if (any(item in exclude for item in candidates_ids)
                            and _normalized_label_code(shared.get("string_id")) == code
                            and isinstance(shared.get("issue_id"), str)):
                        issue_ids.append(shared["issue_id"])
            issue_ids = sorted(set(issue_ids))
            evidence_refs = []
            seen_refs = set()
            for reference in (chosen["label"].get("source_ref"), other["label"].get("source_ref"),
                              original_row.get("source_ref"), row.get("source_ref"),
                              near["label"].get("source_ref"), other_near["label"].get("source_ref")):
                if isinstance(reference, dict):
                    key = canonical_json(reference)
                    if key not in seen_refs:
                        seen_refs.add(key)
                        evidence_refs.append(deepcopy(reference))
            chosen_neighbor = near["label"].get("string_id")
            other_neighbor = other_near["label"].get("string_id")
            basis = (
                f"自动修复：图面标注 {raw_text}（{code}）在图纸重复出现；接入表原标注计数 {original_count}、"
                f"未匹配行 {target_code} 计数 {target_count}。两条线路成员数分别为 "
                f"{chosen['count']} 与 {other['count']}；{chosen['string_id']} 与 {target_code} 数量一致，且最近相邻标注为 "
                f"{chosen_neighbor}（{near['group']} 组），另一条最近相邻标注为 {other_neighbor}（{other_near['group']} 组）。"
                f"据此推断该处应为 {target_code}，并保留原图标注 {raw_text}。"
            )
            candidates.append(_duplicate_candidate(
                chosen, other, code, target_code, target_group, target_count, basis, issue_ids, evidence_refs,
            ))
    if sequence_pairs:
        candidates.extend(_complete_sequences(sequence_pairs, labels, existing_codes, issues))
    return candidates

def _looks_mppt(value):
    return isinstance(value, str) and bool(MPPT_VALUE.fullmatch(value.strip()))


def _looks_terminal(value):
    return isinstance(value, str) and bool(TERMINAL_VALUE.fullmatch(value.strip()))


def _access_column_candidates(plan, artifacts):
    protected = protected_targets(plan.changes)
    manifest = artifacts.get("manifest") or {}
    rows = [row for row in (manifest.get("access_rows") if isinstance(manifest, dict) else []) or []
            if isinstance(row, dict)]
    issues_doc = artifacts.get("issues") or {}
    raw_issues = issues_doc.get("issues") if isinstance(issues_doc, dict) else []
    issues = raw_issues if isinstance(raw_issues, list) else []
    groups: dict[Any, list[Any]] = {}
    for row in rows:
        if row.get("blank") or row.get("reserved"):
            continue
        region_id = row.get("region_id")
        if region_id and row.get("row_id") and row.get("string_id"):
            groups.setdefault(region_id, []).append(row)
    candidates = []
    for region_id, items in sorted(groups.items()):
        if any(("row", region_id, item.get("row_id")) in protected for item in items):
            continue
        if len(items) < 2:
            continue
        if not all(_looks_terminal(item.get("mppt")) and _looks_mppt(item.get("terminal"))
                   for item in items):
            continue
        corrections, targets, refs = [], [], []
        for row in sorted(items, key=lambda item: str(item.get("row_id"))):
            correction = {
                "type": "access_row", "region_id": region_id, "row_id": row["row_id"],
                "mppt": row["terminal"], "terminal": row["mppt"],
                "basis": "自动修复：接入表 MPPT 与端子列内容互换，按列内容重新对应表头。",
                "status": "confirmed",
            }
            if isinstance(row.get("terminal_source_ref"), dict):
                correction["mppt_source_ref"] = deepcopy(row["terminal_source_ref"])
            if isinstance(row.get("mppt_source_ref"), dict):
                correction["terminal_source_ref"] = deepcopy(row["mppt_source_ref"])
            corrections.append(correction)
            targets.append({"kind": "access_row", "region_id": region_id, "row_id": row["row_id"],
                            "string_id": row.get("string_id")})
            for ref in (row.get("mppt_source_ref"), row.get("terminal_source_ref"), row.get("source_ref")):
                if isinstance(ref, dict) and ref not in refs:
                    refs.append(ref)
        issue_ids = sorted(str(issue.get("issue_id")) for issue in issues
                           if isinstance(issue, dict) and issue.get("region_id") == region_id
                           and issue.get("type") in {"access_table_conflict", "access_table_count_conflict",
                                                    "access_row_unmatched", "access_row_missing",
                                                    "shared_access_row", "access_column_mismatch"})
        candidates.append({
            "rule": ACCESS_COLUMN_RULE, "rule_version": 1, "targets": targets,
            "issue_ids": issue_ids, "corrections": corrections,
            "basis": "自动修复：接入表 MPPT/端子两列连续错列，按列内容和表头重新校准。",
            "evidence_refs": refs,
        })
    return candidates


def _grid_label_candidates(plan, artifacts):
    proof = (artifacts.get("result", {}).get("reverse_check") or {}).get("cad_label_candidate")
    if not proof:
        return []
    string = _strings_by_uid(artifacts)[proof["string_uid"]]
    region, route = string["region_id"], string["route_id"]
    if ("route", region, route) in protected_targets(plan.changes):
        return []
    issues = [i["issue_id"] for i in artifacts["issues"]["issues"]
              if i["type"] == "missing_label" and i.get("route_id") == route and i["status"] == "open"]
    if len(issues) != 1:
        return []
    target = dict(kind="label", region_id=region, route_id=route, string_id=proof["string_id"],
                  original_string_id=string["string_id"], string_uid=proof["string_uid"])
    change = dict(type="label", region_id=region, route_id=route, string_id=proof["string_id"],
                  label_text=proof["string_id"], status="inferred", basis=proof["basis"],
                  bbox=proof["label_ref"]["bbox"], cad_access=dict(evidence=proof["evidence"], label_ref=proof["label_ref"]))
    return [dict(rule=CAD_LABEL_RULE, rule_version=1, targets=[target], issue_ids=issues,
                 corrections=[change], basis=proof["basis"],
                 evidence_refs=[string["source_ref"], proof["label_ref"], proof["mppt_ref"], *proof["anchor_refs"]])]


def repair_candidates(plan, artifacts):
    """Generate deterministic repair candidates from the current issues and original evidence."""
    if plan.revisions:
        return []
    return (_route_candidates(plan, artifacts) + _duplicate_member_candidates(plan, artifacts)
            + _route_splice_candidates(plan, artifacts) + _access_column_candidates(plan, artifacts)
            + _label_rematch_candidates(plan, artifacts) + _diagnose_duplicate_labels(plan, artifacts)
            + _grid_label_candidates(plan, artifacts)
            + list(membership_candidates(artifacts, protected_targets(plan.changes))))


def repair_id(candidate):
    identity = {"rule": candidate.get("rule"), "rule_version": candidate.get("rule_version"),
                "components": candidate.get("components"),
                "targets": candidate.get("targets"), "corrections": candidate.get("corrections")}
    return "rp_" + digest(identity)[:16]


def attempt_key(plan, candidate):
    sources = {name: [item.get("sha256"), item.get("drawing_sha256")]
               for name, item in sorted((plan.task.get("sources") or {}).items())}
    payload = {
        "task_id": plan.task_id,
        "sources": sources,
        "expected": plan.inputs.get("expected"),
        "config": plan.config,
        "decisions": plan.ledger.get("decisions") or {},
        "changes": plan.changes,
        "rule": candidate.get("rule"),
        "rule_version": candidate.get("rule_version"),
        "components": candidate.get("components"),
        "targets": candidate.get("targets"),
        "corrections": candidate.get("corrections"),
    }
    # Retry old policy failures without changing repair IDs or overriding explicit rejections.
    rules = {c["rule"] for c in candidate.get("components") or [candidate]}
    if LOCAL_MEMBERSHIP_RULE in rules:
        payload["membership_acceptance"] = 2
    if MODULE_COMPENSATION_RULE in rules:
        payload["compensation_acceptance"] = 2
    return "at_" + digest(payload)[:24]


def load_repair_state(directory, task_id):
    path = Path(directory) / REPAIR_STATE_PATH
    if path.is_file():
        try:
            state = read_json(path)
        except (OSError, ValueError):
            state = None
        if (isinstance(state, dict) and state.get("schema_version") == REPAIR_SCHEMA_VERSION
                and state.get("task_id") == task_id):
            state.setdefault("attempts", {})
            state.setdefault("repairs", {})
            return state
    return {"schema_version": REPAIR_SCHEMA_VERSION, "task_id": task_id, "attempts": {},
            "repairs": {}}


def save_repair_state(directory, state):
    path = Path(directory) / REPAIR_STATE_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, state)
    return state


def rejected_repair_ids(state):
    return {key for key, record in (state.get("repairs") or {}).items()
            if isinstance(record, dict) and record.get("status") == "rejected"}


def add_auto_metadata(corrections, candidate):
    repair_id_value = repair_id(candidate)
    metadata = {"repair_id": repair_id_value, "rule": candidate.get("rule"),
                "rule_version": candidate.get("rule_version"),
                "issue_ids": deepcopy(candidate.get("issue_ids") or []),
                "evidence_refs": deepcopy(candidate.get("evidence_refs") or [])}
    return [{**deepcopy(correction), "auto_repair": deepcopy(metadata)} for correction in corrections]


__all__ = [
    "REPAIR_SCHEMA_VERSION", "REPAIR_STATE_PATH", "ROUTE_ORDER_RULE", "DUPLICATE_MEMBER_RULE",
    "ROUTE_SPLICE_RULE", "MODULE_COMPENSATION_RULE", "LABEL_REMATCH_RULE", "ACCESS_COLUMN_RULE",
    "DUPLICATE_LABEL_RULE",
    "LOCAL_MEMBERSHIP_RULE",
    "LOWER_IS_BETTER", "HARD_ISSUE_TYPES",
    "HIGHER_IS_BETTER", "EQUAL_METRICS", "canonical_json", "digest", "artifact_digest", "repair_diff",
    "repair_quality", "admissible", "station_topology_complete", "protected_targets", "repair_candidates",
    "repair_id", "attempt_key", "load_repair_state", "save_repair_state", "rejected_repair_ids",
    "add_auto_metadata",
]
