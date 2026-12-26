"""Shared string/manifest/topology query projections and paging projections."""

from __future__ import annotations
from typing import Any

from collections import Counter

from pv_topology.contracts.devices import LEVELS
from pv_topology.contracts.snapshot import connection_fields, series_edges
from pv_topology.contracts.strings import match_key
from pv_topology.workflow.issues import json_size


def issue_matches(issue, string_id, module_ids, route_ids):
    candidate_ids = {item.get("string_id") for item in issue.get("candidates") or []
                     if isinstance(item, dict)}
    return (issue.get("string_id") == string_id or string_id in (issue.get("string_ids") or [])
            or string_id in (issue.get("candidate_string_ids") or [])
            or string_id in candidate_ids
            or issue.get("route_id") in route_ids
            or bool(module_ids.intersection(issue.get("module_ids") or [])))


def _device_uids(targets):
    return {key for target in targets for key in [target["target_uid"], *target["candidates"]] if key}


def _selected_inverter_codes(selected, topology):
    codes: set[str] = set()
    if "relations" in topology:
        for row in selected["devices"].get("inverters", []):
            codes.update(code for code in (row.get("original_code"), row.get("code")) if code)
    for row in selected["strings"]:
        if row.get("group_id"):
            codes.add(row["group_id"])
    for row in selected["connection_observations"]:
        if row.get("inverter_id"):
            codes.add(row["inverter_id"])
    if "relations" in topology:
        for link in selected["relations"]["string_connections"]:
            code = (link.get("inverter") or {}).get("observed_code")
            if code:
                codes.add(code)
    return codes


def filter_topology(topology, string_id):
    strings = [item for item in topology["strings"] if item["string_id"] == string_id]
    if not strings:
        raise ValueError(f"Unknown string_id {string_id!r}.")
    module_ids = {mid for item in strings
                  for key in ("member_ids", "ordered_module_ids")
                  for mid in (item.get(key) or [])}
    route_ids = {item["route_id"] for item in strings if item.get("route_id")}
    modules = {mid: module for mid, module in topology["modules"].items()
               if mid in module_ids or module.get("string_id") == string_id}
    connections = [row for row in topology["connection_observations"] if row["string_id"] == string_id]
    selected = {
        **topology,
        "strings": strings,
        "modules": modules,
        "labels": [item for item in topology["labels"] if item["string_id"] == string_id],
        "connection_observations": connections,
        "selection": {"string_id": string_id, "summary_scope": "station",
                      "module_ids": sorted(module_ids), "route_ids": sorted(route_ids)},
    }
    if "original_paths" in topology:
        selected["original_paths"] = []
        for path in topology["original_paths"]:
            edges = [edge for edge in path["edges"] if module_ids.intersection(edge)]
            if edges or module_ids.intersection(path.get("member_ids", ())):
                selected["original_paths"].append({**path, "edges": edges})
    related = set()
    if "relations" in topology:
        for mid, module in modules.items():
            if module.get("source_refs") == [module.get("source_ref")]:
                modules[mid] = {k: v for k, v in module.items() if k != "source_refs"}
        relations = topology["relations"]
        keys = {row["string_uid"] for row in strings}
        subset = {name: [row for row in relations[name] if row["string_uid"] in keys]
                  for name in ("series", "string_connections")}
        targets = [link[level] for link in subset["string_connections"] for level in LEVELS]
        device_ids = _device_uids(targets)
        for name in ("terminal_mppts", "mppt_inverters"):
            subset[name] = [row for row in relations[name] if row["source_uid"] in device_ids]
            device_ids.update(_device_uids(row["target"] for row in subset[name]))
        related = keys | device_ids | {row["uid"] for rows in subset.values() for row in rows}
        related.update(mid for path in subset["series"] for mid in path["module_uids"])
        selected["relations"] = subset
        selected["devices"] = {name: [row for row in rows if row["uid"] in device_ids]
                               for name, rows in topology["devices"].items()}
    if "system_inverters" in topology:
        codes = _selected_inverter_codes(selected, topology)
        selected["system_inverters"] = [
            row for row in topology["system_inverters"] if row.get("inverter_id") in codes
        ]
    if "cad_grids" in topology:
        string_uids = {row.get("string_uid") for row in strings if row.get("string_uid")}
        group_ids = {row.get("group_id") for row in strings if row.get("group_id")}
        selected["cad_grids"] = [
            grid for grid in topology["cad_grids"]
            if string_uids.intersection(grid.get("bound_strings") or [])
            or grid.get("group") in group_ids
        ]
    selected["unresolved"] = [item for item in topology["unresolved"]
                              if item.get("target_uid") in related
                              or issue_matches(item, string_id, module_ids, route_ids)]
    if "relations" in topology and "source" in topology:
        selected["source"] = compact_string_source(selected)
        for key in ("device_inventory", "terminal_inventory", "unit_merge"):
            selected["source"].pop(key, None)
        selected["source_scope"] = "string_refs"
    return selected


def filter_manifest(manifest, string_id):
    routes = [item for item in manifest["routes"] if item["string_id"] == string_id]
    labels = [item for item in manifest["labels"] if item["string_id"] == string_id]
    if not routes and not labels:
        raise ValueError(f"Unknown string_id {string_id!r}.")
    records = [*labels, *routes]
    regions = {item["source_ref"].get("region_id") for item in records
               if isinstance(item.get("source_ref"), dict) and item["source_ref"].get("region_id")}
    regions.update(reference.get("region_id") for route in routes
                   for reference in [route.get("source_ref"), *(route.get("source_refs") or [])]
                   if isinstance(reference, dict) and reference.get("region_id"))
    module_ids = {mid for route in routes
                  for key in ("ordered_module_ids", "member_ids")
                  for mid in (route.get(key) or [])}
    route_ids = {route["route_id"] for route in routes if route.get("route_id")}
    inventory = manifest["inventory"]
    if inventory.get("type") == "explicit":
        inventory = {**inventory,
                     "modules": [item for item in inventory["modules"] if item["module_id"] in module_ids]}
    selected = {
        **manifest,
        "inventory": inventory,
        "labels": labels,
        "routes": routes,
        "unresolved": [item for item in manifest["unresolved"]
                       if issue_matches(item, string_id, module_ids, route_ids)],
        "selection": {"string_id": string_id, "module_ids": sorted(module_ids), "route_ids": sorted(route_ids)},
    }
    if "access_rows" in manifest:
        keys = {match_key(item.get("original_string_id") or item["string_id"]) for item in records}
        renamed = any(item.get("original_string_id") for item in records)
        selected["access_rows"] = [
            item for item in manifest["access_rows"]
            if item["string_id"] == string_id
            or (match_key(item["string_id"]) in keys
                and (not renamed or item.get("region_id") in regions))
        ]
    return selected


MANIFEST_DIRECT_BUDGET = 16_000
MANIFEST_REGION_LIMIT = 8
MANIFEST_STRING_EXAMPLE_LIMIT = 2


def manifest_region(region):
    """Keep only the locator fields needed to choose a region view."""
    source_ref = region.get("source_ref") if isinstance(region.get("source_ref"), dict) else {}
    bounds = region.get("bounds") or region.get("bbox") or source_ref.get("bounds") or source_ref.get("bbox")
    record = {"region_id": region.get("region_id"), "role": region.get("role")}
    if bounds is not None:
        record["bounds"] = bounds
    for field in ("source_id", "unit_id", "page", "layout"):
        value = region.get(field, source_ref.get(field))
        if value is not None:
            record[field] = value
    return record


def manifest_summary(manifest):
    """Bounded manifest overview with working selectors, never a duplicated string index."""
    source = manifest.get("source") or {}
    inventory = manifest.get("inventory") or {}
    regions = source.get("regions") or []
    routes = manifest.get("routes") or []
    labels = manifest.get("labels") or []
    access_rows = manifest.get("access_rows") or []
    modules = inventory.get("modules") if isinstance(inventory.get("modules"), list) else []
    examples = []
    for items in (routes, labels):
        for item in items:
            string_id = item.get("string_id")
            if string_id is not None and string_id not in examples:
                examples.append(string_id)
            if len(examples) == MANIFEST_STRING_EXAMPLE_LIMIT:
                break
        if len(examples) == MANIFEST_STRING_EXAMPLE_LIMIT:
            break
    selectors: dict[str, Any] = {"topology_strings": "read_artifact(task_id, role='topology', page=1)"}
    if examples:
        selectors["manifest_string"] = {
            "role": "manifest",
            "string_id": examples[0],
        }
    shown_regions = [manifest_region(region) for region in regions[:MANIFEST_REGION_LIMIT]]
    return {
        "role": "manifest",
        "projection": "summary",
        "artifact_bytes": json_size(manifest),
        "counts": {
            "regions": len(regions),
            "routes": len(routes),
            "labels": len(labels),
            "access_rows": len(access_rows),
            "modules": len(modules or []),
            "unresolved": len(manifest.get("unresolved") or []),
        },
        "regions": {
            "total": len(regions),
            "returned": len(shown_regions),
            "omitted": len(regions) - len(shown_regions),
            "records": shown_regions,
        },
        "string_id_examples": examples,
        "selectors": selectors,
    }

STRINGS_PAGE_BUDGET = 16_000


def _target_uids(value):
    if not isinstance(value, dict):
        return set()
    return {uid for uid in [value.get("target_uid"), *(value.get("candidates") or [])] if uid}


def _parent_relation_uids(link, relations):
    terminal_relations = [
        row for row in relations.get("terminal_mppts", [])
        if row.get("source_uid") in _target_uids(link.get("terminal"))
    ]
    mppt_uids = _target_uids(link.get("mppt"))
    for row in terminal_relations:
        mppt_uids.update(_target_uids(row.get("target")))
    mppt_relations = [
        row for row in relations.get("mppt_inverters", [])
        if row.get("source_uid") in mppt_uids
    ]
    return (
        sorted({row["uid"] for row in terminal_relations if row.get("uid")}),
        sorted({row["uid"] for row in mppt_relations if row.get("uid")}),
    )


def _connection_order_fields(link):
    order = link.get("connection_order")
    if isinstance(order, dict):
        fields = {}
        if order.get("value") is not None:
            fields["connection_order"] = order["value"]
        if order.get("status"):
            fields["connection_order_status"] = order["status"]
        return fields
    return {"connection_order": order} if order is not None else {}


def string_records(topology):
    """One compact row per string: identity, span, wiring head, polarity and member edge count."""
    series = {}
    links = {}
    if "relations" in topology:
        series = {r["string_uid"]: r for r in topology["relations"]["series"]}
        connections = connection_fields(topology["relations"], topology["devices"])
        links = {row["string_uid"]: row for row in topology["relations"].get("string_connections", [])}
    else:
        connections = {}
        for connection in topology["connection_observations"]:
            connections.setdefault(connection.get("string_id"), connection)
    open_issues = Counter(issue.get("string_id") for issue in topology["unresolved"]
                          if issue.get("status") != "unresolved")
    records = []
    for string in topology["strings"]:
        uid = string.get("string_uid")
        path = series.get(uid)
        connection = connections.get(uid if path else string["string_id"], {})
        link = links.get(uid) if path else None
        evidence = dict(string.get("evidence_status", {}))
        if path:
            if path.get("unresolved_edges"):
                evidence.update(order="unresolved", edges="unresolved")
            for level in ("inverter", "mppt", "terminal"):
                evidence["inverter_id" if level == "inverter" else level] = connection[level + "_status"]
        confirmation = {}
        if path and path.get("uid"):
            confirmation["series_uid"] = path["uid"]
        if link:
            if link.get("uid"):
                confirmation["connection_uid"] = link["uid"]
            terminal_uids, mppt_uids = _parent_relation_uids(link, topology["relations"])
            if len(terminal_uids) == 1:
                confirmation["terminal_mppt_uid"] = terminal_uids[0]
            elif terminal_uids:
                confirmation["terminal_mppt_uids"] = terminal_uids
            if len(mppt_uids) == 1:
                confirmation["mppt_inverter_uid"] = mppt_uids[0]
            elif mppt_uids:
                confirmation["mppt_inverter_uids"] = mppt_uids
            confirmation.update(_connection_order_fields(link))
        records.append({
            "string_id": string["string_id"],
            "region_id": string.get("region_id"),
            "route_id": string.get("route_id"),
            "label_text": string.get("label_text"),
            **({"string_uid": uid} if uid else {}),
            **({"evidence_status": evidence} if evidence else {}),
            "module_count": len(path["module_uids"]) if path else string.get("module_count"),
            "declared_module_count": string.get("declared_module_count"),
            **({"reverse_status": path["reverse_status"]} if path and "reverse_status" in path else {}),
            **({"membership_reverse_status": path["membership_reverse_status"]}
               if path and "membership_reverse_status" in path else {}),
            **({"label_binding_status": path["label_binding_status"]}
               if path and "label_binding_status" in path else {}),
            "edge_count": sum(1 for _ in series_edges(path)) if path else len(string.get("edges") or []),
            "direction_basis": string.get("direction_basis"),
            "status": string.get("status"),
            "inverter_id": connection.get("inverter_id"),
            "mppt": connection.get("mppt"),
            "terminal": connection.get("terminal"),
            "inverter_status": connection.get("inverter_status"),
            "mppt_status": connection.get("mppt_status"),
            "terminal_status": connection.get("terminal_status"),
            "open_issues": open_issues.get(string["string_id"], 0),
            **confirmation,
        })
    return records


def strings_reply(topology, records, page, pages):
    return {"role": "topology", "projection": "strings", "page": page, "pages": pages,
            "string_total": len(topology["strings"]), "records": records}


def strings_pages(topology, budget):
    """Pack the compact string rows, in topology order, into pages under the JSON budget."""
    records = string_records(topology)
    pages = []
    start = 0
    while start < len(records):
        low, high = start + 1, len(records)
        while low < high:
            middle = (low + high + 1) // 2
            if json_size(strings_reply(topology, records[start:middle], 9999, 9999)) <= budget:
                low = middle
            else:
                high = middle - 1
        pages.append(records[start:low])
        start = low
    return pages


def paged_strings(topology, page):
    pages = strings_pages(topology, STRINGS_PAGE_BUDGET)
    if not pages:
        raise ValueError("The topology has no strings to list.")
    if isinstance(page, bool) or not isinstance(page, int) or not 1 <= page <= len(pages):
        raise ValueError(f"Use page in 1..{len(pages)} for the string listing.")
    return strings_reply(topology, pages[page - 1], page, len(pages))


STRING_DETAIL_BUDGET = 40_000


def walk_dicts(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk_dicts(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk_dicts(child)


def source_record_regions(record):
    regions: set[Any] = set()
    if not isinstance(record, dict):
        return regions
    if isinstance(record.get("region_id"), str):
        regions.add(record["region_id"])
    source_ref = record.get("source_ref")
    if isinstance(source_ref, dict) and isinstance(source_ref.get("region_id"), str):
        regions.add(source_ref["region_id"])
    return regions


def compact_string_source(detail):
    """Keep source identity and only station lists referenced by this string."""
    source = detail.get("source")
    if not isinstance(source, dict):
        return source
    region_ids = set()
    inverter_ids = set()
    group_ids = set()
    for record in walk_dicts({key: value for key, value in detail.items() if key != "source"}):
        if isinstance(record.get("region_id"), str):
            region_ids.add(record["region_id"])
        if isinstance(record.get("inverter_id"), str):
            inverter_ids.add(record["inverter_id"])
        if isinstance(record.get("group_id"), str):
            group_ids.add(record["group_id"])

    def relevant_device(item):
        # A single table region can cover many inverters. Prefer the device identity when known.
        if inverter_ids and item.get("inverter_id"):
            return item["inverter_id"] in inverter_ids
        return bool(source_record_regions(item) & region_ids)

    compact = dict(source)
    if isinstance(source.get("regions"), list):
        compact["regions"] = [
            item for item in source["regions"]
            if source_record_regions(item) & region_ids
        ]
    if isinstance(source.get("inverter_groups"), list):
        compact["inverter_groups"] = [
            item for item in source["inverter_groups"]
            if item.get("group_id") in group_ids or relevant_device(item)
        ]
    if isinstance(source.get("mppt_inventory"), list):
        compact["mppt_inventory"] = [
            item for item in source["mppt_inventory"]
            if relevant_device(item)
        ]
    if isinstance(source.get("access_tables"), list):
        compact["access_tables"] = [
            item for item in source["access_tables"]
            if source_record_regions(item) & region_ids
        ]
    return compact


def detail_modules(detail, role):
    if role == "topology":
        modules = detail.get("modules")
        return list(modules.items()) if isinstance(modules, dict) else []
    inventory = detail.get("inventory")
    if not isinstance(inventory, dict) or inventory.get("type") != "explicit":
        return []
    return [(item.get("module_id"), item) for item in inventory.get("modules") or []]


def detail_page(detail, role, string_id, modules, page, pages, module_total, source_scope):
    result = {
        **detail,
        "projection": "string_modules",
        "string_id": string_id,
        "page": page,
        "pages": pages,
        "module_total": module_total,
        "next_page": page + 1 if page < pages else None,
    }
    if source_scope:
        result["source_scope"] = "string_refs"
    if role == "topology":
        result["modules"] = dict(modules)
    else:
        inventory = dict(detail["inventory"])
        inventory["modules"] = [module for _, module in modules]
        result["inventory"] = inventory
    return result


def paged_string_detail(detail, role, string_id, page, source_scope):
    modules = detail_modules(detail, role)

    def page_reply(items, number, count):
        return detail_page(
            detail, role, string_id, items, number, count, len(modules), source_scope)

    if json_size(page_reply([], 9999, 9999)) > STRING_DETAIL_BUDGET:
        raise ValueError(
            f"The {role} string {string_id!r} detail outside paged modules exceeds the "
            f"{STRING_DETAIL_BUDGET}-byte page budget and cannot be delivered without loss.")
    for module_id, module in modules:
        if json_size(page_reply([(module_id, module)], 9999, 9999)) > STRING_DETAIL_BUDGET:
            raise ValueError(
                f"Module {module_id!r} in {role} string {string_id!r} exceeds the "
                f"{STRING_DETAIL_BUDGET}-byte page budget and cannot be delivered without loss.")
    pages = []
    start = 0
    while start < len(modules):
        low, high = start + 1, len(modules)
        while low < high:
            middle = (low + high + 1) // 2
            if json_size(page_reply(modules[start:middle], 9999, 9999)) <= STRING_DETAIL_BUDGET:
                low = middle
            else:
                high = middle - 1
        pages.append(modules[start:low])
        start = low
    if not pages:
        pages = [[]]
    selected_page = 1 if page is None else page
    if isinstance(selected_page, bool) or not isinstance(selected_page, int) or not 1 <= selected_page <= len(pages):
        raise ValueError(f"Use page in 1..{len(pages)} for {role} string {string_id!r} modules.")
    return page_reply(pages[selected_page - 1], selected_page, len(pages))


def _module_page_fits(detail, role, string_id, source_scope):
    modules = detail_modules(detail, role)
    largest = max(modules, key=json_size, default=None)
    probe = detail_page(
        detail, role, string_id, [largest] if largest else [], 9999, 9999, len(modules), source_scope)
    return json_size(probe) <= STRING_DETAIL_BUDGET


def _compact_evidence_refs(record):
    if isinstance(record, dict):
        return {key: _compact_evidence_refs(value) for key, value in record.items()
                if key != "evidence_uids"}
    if isinstance(record, list):
        return [_compact_evidence_refs(value) for value in record]
    return record


def string_detail(artifact, role, string_id, page):
    selected = filter_topology(artifact, string_id) if role == "topology" \
        else filter_manifest(artifact, string_id)
    if json_size(selected) <= STRING_DETAIL_BUDGET:
        if page is None:
            return selected
        return paged_string_detail(selected, role, string_id, page, source_scope=False)
    source_scope = selected.get("source_scope") == "string_refs"
    if "source" in selected and selected.get("source_scope") != "string_refs":
        selected = {**selected, "source": compact_string_source(selected), "source_scope": "string_refs"}
        source_scope = True
    if page is None and json_size(selected) <= STRING_DETAIL_BUDGET:
        return selected
    if _module_page_fits(selected, role, string_id, source_scope):
        return paged_string_detail(selected, role, string_id, page, source_scope=source_scope)
    if role == "topology" and "relations" in selected and json_size(selected) > STRING_DETAIL_BUDGET:
        selected["unresolved"] = [
            {key: item[key] for key in ("issue_id", "type", "status", "reason", "source_ref") if key in item}
            if item.get("issue_id") else item for item in selected["unresolved"]
        ]
        selected["unresolved_scope"] = "issue_refs"
        if not _module_page_fits(selected, role, string_id, source_scope):
            # The station UID resolves the full evidence behind this relation projection.
            selected["detail_scope"] = "station_relations"
            for key in ("labels", "original_paths", "connection_observations"):
                selected.pop(key, None)
            if isinstance(selected.get("source"), dict):
                selected["source"].pop("mppt_inventory", None)
            selected["devices"] = {name: [_compact_evidence_refs(row) for row in rows]
                                   for name, rows in selected["devices"].items()}
            for name in ("terminal_mppts", "mppt_inverters"):
                selected["relations"][name] = [{**row, "target": _compact_evidence_refs(row["target"])}
                                               for row in selected["relations"][name]]
            source_scope = True
    return paged_string_detail(selected, role, string_id, page, source_scope=source_scope)
