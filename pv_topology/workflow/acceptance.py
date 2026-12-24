"""Acceptance coverage and original-drawing relation batches shared by agent and service."""

from __future__ import annotations

from collections import Counter, defaultdict
from typing import Any, Mapping

from pv_topology.contracts.confirmations import (
    CONNECTION_ORDER_FIELD,
    RELATION_FIELDS,
    prune_stale_relation_decisions,
    required_relation_decisions,
    series_path_proof,
    unique_decisions,
)

MAX_MISSING_GROUPS = 50


def display_label(string: Mapping[str, Any]) -> str | None:
    """Show the printed label to image reviewers while retaining the corrected identifier."""
    string_id = string.get("string_id")
    if not isinstance(string_id, str):
        return string_id
    printed = string.get("original_code")
    if (string.get("label_status") != "inferred" or not isinstance(printed, str)
            or not printed.strip()):
        return string_id
    if "".join(printed.split()) == "".join(string_id.split("@", 1)[0].split()):
        return string_id
    path = string.get("route_id") or string.get("string_uid") or string_id
    return f"{printed}@{path}"


def relation_pages(topology: Mapping[str, Any]) -> dict[Any, list[tuple[list[Any], list[tuple[dict[str, Any], str]]]]]:
    """Keep model-visible coordinates in the same display frame as the original PDF."""
    pages = defaultdict(list)
    devices = {item["uid"]: item["original_code"] for group in topology["devices"].values() for item in group}
    sheets = {d["inverter_id"]: d["source_refs"][0]["unit_id"] for d in topology.get("system_inverters", [])}
    links = {r["string_uid"]: r for r in topology["relations"]["string_connections"]}
    series = {r["string_uid"]: r for r in topology["relations"]["series"]}
    parents = {r["source_uid"]: devices.get(r["target"]["target_uid"])
               for r in topology["relations"]["mppt_inverters"]}
    for string in topology["strings"]:
        sid = string["string_uid"]
        link = links[sid]
        ref = string["source_ref"]
        points = []
        proof = series_path_proof(series[sid])
        for mid in (() if proof else string["ordered_module_ids"] or string.get("member_ids") or []):
            x, y, r, b = topology["modules"][mid]["source_ref"]["bbox"]
            points.append([round((x+r)/2), round((y+b)/2)])
        fields = [(series[sid], key) for key in RELATION_FIELDS["series"]]
        connections = RELATION_FIELDS["string_connections"]
        fields.extend((link, k) for k in connections)
        if link.get(CONNECTION_ORDER_FIELD) is not None:
            fields.append((link, CONNECTION_ORDER_FIELD))
        values = [devices.get(link[k]["target_uid"]) for k in connections]
        facts = [display_label(string), [round(v) for v in ref["bbox"]], *values,
                 (link.get(CONNECTION_ORDER_FIELD) or {}).get("value"), len(series[sid]["module_uids"]) if proof else points]
        if not values[1] and link["mppt"].get("candidates"):
            facts.append(sorted([[parents.get(k), devices[k]] for k in link["mppt"]["candidates"]],
                                key=lambda pair: (pair[0] or "", pair[1])))
        pages[ref["unit_id"]].append((facts, fields))
    source = topology.get("source") or {}
    region_units = {r["region_id"]: r["unit_id"] for r in source.get("regions", [])}
    tracks = {}
    for item in source.get("mppt_inventory", []):
        ref = item["source_ref"]
        tracks[item["inverter_id"], item["mppt"]] = ref.get("unit_id") or region_units[ref["region_id"]]
    for row in topology["relations"]["mppt_inverters"]:
        parent = parents[row["source_uid"]]
        code = devices[row["source_uid"]]
        pages[tracks.get((parent, code), sheets.get(parent))].append(([code, parent], [(row, "target")]))
    for row in topology["relations"].get("terminal_mppts", []):
        target = row["target"]["target_uid"]
        inverter, mppt = parents.get(target), devices.get(target)
        page = tracks.get((inverter, mppt), sheets.get(inverter))
        pages[page].append(([devices[row["source_uid"]], mppt, inverter], [(row, "target")]))
    return pages


def parent_for(entry: tuple[list[Any], list[tuple[dict[str, Any], str]]]) -> Any:
    facts, fields = entry
    if fields[0][1] == "target":
        return facts[-1]
    return facts[2] if len(facts) > 2 else None


def relation_batches(pages, done=(), *, by_inverter=False):
    """Yield review batches, dropping fields that already have matching decisions."""
    for uid, records in pages.items():
        if done:
            records = [(facts, [(row, field) for row, field in fields if (row["uid"], field) not in done])
                       for facts, fields in records]
            records = [entry for entry in records if entry[1]]
        groups = defaultdict(list)
        for entry in records:
            facts, fields = entry
            inventory = fields[0][1] == "target"
            parent = parent_for(entry) if by_inverter else None
            groups[inventory, len(facts), parent].append(entry)
        for (inventory, _, _), group in sorted(groups.items(), key=lambda item: not item[0][0]):
            limit = 16 if inventory else 8
            for start in range(0, len(group), limit):
                yield uid, group[start:start+limit]


def acceptance_report(
    topology: Mapping[str, Any],
    ledger: Mapping[str, Any] | None,
    document: Mapping[str, Any],
    result: Mapping[str, Any],
    *,
    max_groups: int = MAX_MISSING_GROUPS,
) -> dict[str, Any]:
    """Summarize review completeness and relation certainty without conflating them."""
    pruned = prune_stale_relation_decisions(dict(document), dict(topology), ledger=ledger)
    decisions = unique_decisions(pruned)
    required = set(required_relation_decisions(topology))
    reviewed = {key: decisions[key] for key in required if key in decisions}
    statuses = Counter(item.get("status") for item in reviewed.values())
    missing = required - set(decisions)
    details: list[dict[str, Any]] = []
    affected: set[str] = set()
    seen: set[tuple[Any, str]] = set()
    strings = {
        row["string_uid"]: row.get("string_id")
        for row in topology.get("strings") or []
        if isinstance(row, Mapping) and isinstance(row.get("string_uid"), str)
    }
    if missing:
        for unit_id, records in relation_batches(relation_pages(topology), set(decisions), by_inverter=True):
            for facts, fields in records:
                group_fields: list[str] = []
                group_targets: list[str] = []
                for row, field in fields:
                    key = (row.get("uid"), field)
                    if key not in missing or key in seen:
                        continue
                    seen.add(key)
                    group_fields.append(field)
                    target = row.get("uid")
                    if isinstance(target, str) and target not in group_targets:
                        group_targets.append(target)
                    string_id = strings.get(row.get("string_uid"))
                    if string_id:
                        affected.add(string_id)
                if group_fields:
                    details.append({
                        "unit_id": unit_id,
                        "label": facts[0] if facts else None,
                        "bbox": list(facts[1]) if len(facts) > 1 and isinstance(facts[1], (list, tuple)) else None,
                        "fields": group_fields,
                        "targets": group_targets,
                    })
    details.sort(key=lambda item: (str(item["unit_id"]), str(item["label"]), str(item["targets"])))
    return {
        "required_fields": len(required),
        "reviewed_fields": len(reviewed),
        "confirmed_fields": statuses["confirmed"],
        "inferred_fields": statuses["inferred"],
        "unresolved_fields": statuses["unresolved"],
        "missing_fields": len(missing),
        "review_complete": not missing,
        "affected_strings": len(affected),
        "open_issues": int(result.get("open_issues") or 0),
        "missing": details[:max_groups],
        "missing_group_count": len(details),
        **({"missing_truncated": True} if len(details) > max_groups else {}),
    }
