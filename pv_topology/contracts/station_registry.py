"""Build a station entity registry from localized booklet snapshots."""
from __future__ import annotations

from typing import Any

from collections import defaultdict
from collections.abc import Mapping
from copy import deepcopy
from itertools import combinations

from .drawing import uid
from .entity_candidates import (
    candidate_uid,
    validate_entity_candidate_graph,
    validate_match_decisions,
)


ENTITY_COLLECTIONS = (
    ("module", "modules"),
    ("string", "strings"),
    ("inverter", "inverters"),
    ("mppt", "mppts"),
    ("terminal", "terminals"),
)

RELATION_KEYS = {
    "series": "string_uid",
    "string_connections": "string_uid",
    "terminal_mppts": "source_uid",
    "mppt_inverters": "source_uid",
}


def _normalized_code(row):
    value = row.get("code") or row.get("original_code")
    return value.strip().casefold() if isinstance(value, str) and value.strip() else None


def _booklet_entity_index(booklet_id, snapshot):
    evidence_units = {
        row["uid"]: row["unit_uid"]
        for row in snapshot.evidence.get("evidence", [])
    }
    unit_owners = {row["uid"]: row.get("booklet_id", booklet_id) for row in snapshot.evidence["units"]}
    nodes = []
    for entity_kind, collection in ENTITY_COLLECTIONS:
        for row in snapshot.topology.get(collection, []):
            evidence_uids = sorted(set(row.get("evidence_uids") or []))
            object_uid = row["uid"]
            units = sorted({evidence_units[item] for item in evidence_uids if item in evidence_units})
            owners = {unit_owners[unit] for unit in units}
            owner = next(iter(owners)) if len(owners) == 1 else booklet_id
            nodes.append({
                "uid": uid("entity-node", owner, entity_kind, object_uid),
                "booklet_id": owner,
                "object_uid": object_uid,
                "entity_kind": entity_kind,
                "code": row.get("code") or row.get("original_code"),
                "unit_uids": units,
                "evidence_uids": evidence_uids,
            })

    strings = {row["uid"]: row for row in snapshot.topology.get("strings", [])}
    hierarchy = defaultdict(set)
    for series in snapshot.topology.get("relations", {}).get("series", []):
        string = strings.get(series.get("string_uid"))
        string_code = _normalized_code(string) if string is not None else None
        if not string_code:
            continue
        module_uids = series.get("ordered_module_uids") or series.get("module_uids") or []
        for index, module_uid in enumerate(module_uids):
            hierarchy[module_uid].add(("module", "hierarchy", string_code, index))
    return nodes, hierarchy


def collect_entity_nodes(localized_booklets):
    nodes = []
    for booklet_id, snapshot in localized_booklets:
        booklet_nodes, _hierarchy = _booklet_entity_index(booklet_id, snapshot)
        nodes.extend(booklet_nodes)
    return nodes


def _candidate(left, right, station_id, *, hierarchy=False):
    left_endpoint = {
        "node_uid": left["uid"],
        "booklet_id": left["booklet_id"],
        "object_uid": left["object_uid"],
        "unit_uid": left["unit_uids"][0] if left["unit_uids"] else left["uid"],
    }
    right_endpoint = {
        "node_uid": right["uid"],
        "booklet_id": right["booklet_id"],
        "object_uid": right["object_uid"],
        "unit_uid": right["unit_uids"][0] if right["unit_uids"] else right["uid"],
    }
    left_registration_endpoint = {
        "booklet_id": left["booklet_id"],
        "unit_uid": left["unit_uids"][0] if left["unit_uids"] else None,
        "region_id": None,
        "object_uid": left["object_uid"],
    }
    right_registration_endpoint = {
        "booklet_id": right["booklet_id"],
        "unit_uid": right["unit_uids"][0] if right["unit_uids"] else None,
        "region_id": None,
        "object_uid": right["object_uid"],
    }
    evidence_uids = sorted(set(left["evidence_uids"]) | set(right["evidence_uids"]))
    basis = ["kind"]
    left_code = _normalized_code(left)
    if left_code and left_code == _normalized_code(right):
        basis.append("number")
    if hierarchy:
        basis.append("hierarchy")
    return {
        "uid": candidate_uid(station_id, left_registration_endpoint, right_registration_endpoint),
        "left": left_endpoint,
        "right": right_endpoint,
        "blocking_basis": basis,
        "evidence_uids": evidence_uids,
        "status": "pending",
    }


def build_entity_candidate_graph(station_id, localized_booklets):
    nodes = []
    hierarchy_keys = defaultdict(set)
    for booklet_id, snapshot in localized_booklets:
        booklet_nodes, hierarchy = _booklet_entity_index(booklet_id, snapshot)
        nodes.extend(booklet_nodes)
        for module_uid, keys in hierarchy.items():
            hierarchy_keys[module_uid].update(keys)
    grouped = defaultdict(list)
    for node in nodes:
        code = _normalized_code(node)
        if code:
            grouped["code", node["entity_kind"], code].append(node)
            continue
        keys = hierarchy_keys.get(node["object_uid"], ()) if node["entity_kind"] == "module" else ()
        if keys:
            for key in keys:
                grouped[key].append(node)
        else:
            grouped["unidentified", node["entity_kind"], None].append(node)

    candidates: list[dict[str, Any]] = []
    candidate_by_uid: dict[str, dict[str, Any]] = {}
    covered: set[Any] = set()
    for group_key, group in grouped.items():
        if group_key[0] == "unidentified":
            booklet_counts: defaultdict[Any, int] = defaultdict(int)
            for node in group:
                booklet_counts[node["booklet_id"]] += 1
            groups = [node for node in group if booklet_counts[node["booklet_id"]] == 1]
            pairs = combinations(groups, 2)
        else:
            pairs = combinations(group, 2)
        hierarchy = group_key[1] == "hierarchy"
        for left, right in pairs:
            if left["booklet_id"] == right["booklet_id"]:
                continue
            if left["booklet_id"] > right["booklet_id"]:
                left, right = right, left
            candidate = _candidate(left, right, station_id, hierarchy=hierarchy)
            candidate_by_uid[candidate["uid"]] = candidate
            covered.update((left["uid"], right["uid"]))
    candidates.extend(candidate_by_uid.values())

    booklet_ids = {booklet_id for booklet_id, _ in localized_booklets}
    booklet_ids.update(node["booklet_id"] for node in nodes)
    graph = {
        "schema_version": 1,
        "nodes": nodes,
        "candidates": sorted(candidates, key=lambda row: row["uid"]),
        "uncovered_nodes": sorted(node["uid"] for node in nodes if node["uid"] not in covered),
    }
    return validate_entity_candidate_graph(graph, booklet_ids=booklet_ids)


def _union_find(values):
    parent = {value: value for value in values}

    def find(value):
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    def union(left, right):
        left_root, right_root = find(left), find(right)
        if left_root != right_root:
            parent[right_root] = left_root

    return parent, find, union


def _decision_map(graph, registrations, additional_evidence_ids=()):
    by_id = {row["uid"]: row for row in registrations}
    evidence_ids = {
        evidence
        for candidate in graph["candidates"]
        for evidence in candidate["evidence_uids"]
    } | set(additional_evidence_ids)
    decisions = []
    for candidate in graph["candidates"]:
        registration = by_id.get(candidate["uid"])
        if registration is None:
            decisions.append({
                "candidate_id": candidate["uid"],
                "judgment": "uncertain",
                "status": "unresolved",
                "evidence_class": "unresolved",
                "basis": ["kind"],
                "evidence_uids": candidate["evidence_uids"],
                "reason": "候选实体尚未完成站级原图确认。",
            })
            continue
        if registration["left"].get("object_uid") != candidate["left"]["object_uid"] \
                or registration["right"].get("object_uid") != candidate["right"]["object_uid"]:
            raise ValueError(f"Registration {candidate['uid']} endpoints do not match the entity candidate")
        decisions.append({
            "candidate_id": candidate["uid"],
            "judgment": registration["judgment"],
            "status": registration["status"],
            "evidence_class": registration["evidence_class"],
            "basis": [field for field, refs in registration["basis"].items() if refs] or ["kind"],
            "evidence_uids": registration["evidence_uids"] or candidate["evidence_uids"],
            "reason": registration["reason"],
        })
    return validate_match_decisions(
        decisions,
        candidate_ids={candidate["uid"] for candidate in graph["candidates"]},
        evidence_ids=evidence_ids,
    )


def build_station_entity_registry(
    station_id,
    localized_booklets,
    registrations=(),
    *,
    additional_evidence_ids=(),
    candidate_graph=None,
):
    graph = candidate_graph if candidate_graph is not None else build_entity_candidate_graph(
        station_id, localized_booklets,
    )
    decisions = _decision_map(graph, registrations, additional_evidence_ids)
    nodes = {row["uid"]: row for row in graph["nodes"]}
    _, find, union = _union_find(nodes)
    endpoints = {
        row["uid"]: (row["left"]["node_uid"], row["right"]["node_uid"])
        for row in graph["candidates"]
    }
    for decision in decisions:
        if decision["judgment"] == "matched":
            union(*endpoints[decision["candidate_id"]])

    # Reject the entire contradictory component so traversal order cannot choose a winner.
    conflicts = {}
    for decision in decisions:
        if decision["judgment"] == "not_matched":
            left, right = endpoints[decision["candidate_id"]]
            if find(left) == find(right):
                conflicts[find(left)] = "跨册匹配链包含明确不匹配的对象，请复核实体身份。"

    node_ids = {row["object_uid"]: row["uid"] for row in nodes.values()}
    owners = defaultdict(set)
    for _, snapshot in localized_booklets:
        for series in snapshot.topology["relations"]["series"]:
            string_node = node_ids[series["string_uid"]]
            owner = find(string_node)
            if owner in conflicts:
                owner = string_node
            for module_uid in series["module_uids"]:
                owners[find(node_ids[module_uid])].add(owner)
        for connection in snapshot.topology["relations"]["string_connections"]:
            terminal = connection["terminal"]["target_uid"]
            if terminal:
                string_node = node_ids[connection["string_uid"]]
                owner = find(string_node)
                owners[find(node_ids[terminal])].add(string_node if owner in conflicts else owner)
    for root, strings in owners.items():
        if len(strings) > 1:
            kind = "组件" if nodes[root]["entity_kind"] == "module" else "端子"
            conflicts.setdefault(root, f"合并{kind}会导致多条组串共用同一{kind}，请复核对象身份。")

    evidence_classes = {}
    for decision in decisions:
        if decision["judgment"] != "matched":
            continue
        left, _ = endpoints[decision["candidate_id"]]
        root = find(left)
        if root in conflicts:
            decision.update(judgment="uncertain", status="unresolved", evidence_class="unresolved",
                            reason=conflicts[root] + decision["reason"])
        elif root not in evidence_classes or decision["evidence_class"] == "inferred":
            evidence_classes[root] = decision["evidence_class"]

    components = defaultdict(list)
    for node in nodes.values():
        root = find(node["uid"])
        components[node["uid"] if root in conflicts else root].append(node)
    source_to_station_uid = {}
    entities = []
    for root, component in components.items():
        source_uids = sorted(node["object_uid"] for node in component)
        entity_uid = uid("station-entity", station_id, source_uids)
        evidence_uids = sorted({evidence for node in component for evidence in node["evidence_uids"]})
        records = [{
            "booklet_id": node["booklet_id"],
            "object_uid": node["object_uid"],
            "node_uid": node["uid"],
            "evidence_uids": list(node["evidence_uids"]),
        } for node in sorted(component, key=lambda row: row["uid"])]
        entity_kind = component[0]["entity_kind"]
        for source_uid in source_uids:
            source_to_station_uid[source_uid] = entity_uid
        entities.append({
            "uid": entity_uid,
            "entity_kind": entity_kind,
            "code": next((node["code"] for node in component if node["code"]), None),
            "sources": records,
            "evidence_uids": evidence_uids,
            "identity_status": "merged" if len(component) > 1 else "booklet_local",
            "evidence_class": evidence_classes.get(root, "direct"),
        })

    unresolved = [decision for decision in decisions if decision["status"] == "unresolved"]
    return {
        "schema_version": 1,
        "entities": sorted(entities, key=lambda row: row["uid"]),
        "source_to_station_uid": dict(sorted(source_to_station_uid.items())),
        "candidate_graph": graph,
        "decisions": decisions,
        "unresolved_decisions": unresolved,
    }


def validate_station_entity_registry(document, *, booklet_ids=None, evidence_ids=None):
    required = {"schema_version", "entities", "source_to_station_uid", "candidate_graph", "decisions", "unresolved_decisions"}
    if not isinstance(document, Mapping) or set(document) != required:
        raise ValueError("station entity registry has an invalid shape")
    if document["schema_version"] != 1:
        raise ValueError("unsupported station entity registry schema")
    prepared_booklets = None if booklet_ids is None else frozenset(booklet_ids)
    prepared_evidence = None if evidence_ids is None else frozenset(evidence_ids)
    graph = validate_entity_candidate_graph(
        document["candidate_graph"],
        booklet_ids=prepared_booklets,
        evidence_ids=prepared_evidence,
    )
    candidate_ids = {row["uid"] for row in graph["candidates"]}
    decisions = validate_match_decisions(
        document["decisions"],
        candidate_ids=candidate_ids,
        evidence_ids=prepared_evidence,
    )
    if len({row["candidate_id"] for row in decisions}) != len(decisions):
        raise ValueError("station entity registry has repeated decisions")
    mappings = document["source_to_station_uid"]
    if not isinstance(mappings, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in mappings.items()):
        raise ValueError("station entity registry has invalid source mappings")
    by_id = {row["uid"]: row for row in graph["candidates"]}
    for decision in decisions:
        candidate = by_id[decision["candidate_id"]]
        left = mappings.get(candidate["left"]["object_uid"])
        right = mappings.get(candidate["right"]["object_uid"])
        if left is None or right is None:
            raise ValueError("Missing station identity mapping")
        if decision["status"] != "unresolved" and (left == right) != (decision["judgment"] == "matched"):
            raise ValueError("Station identity contradicts a match decision")
    unresolved = validate_match_decisions(
        document["unresolved_decisions"],
        candidate_ids=candidate_ids,
        evidence_ids=prepared_evidence,
    )
    if unresolved != [row for row in decisions if row["status"] == "unresolved"]:
        raise ValueError("station entity registry unresolved decisions are inconsistent")
    return {
        "schema_version": 1,
        "entities": deepcopy(document["entities"]),
        "source_to_station_uid": dict(mappings),
        "candidate_graph": graph,
        "decisions": decisions,
        "unresolved_decisions": unresolved,
    }


def _rewrite(value, mapping):
    if isinstance(value, dict):
        return {key: _rewrite(item, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_rewrite(item, mapping) for item in value]
    return mapping.get(value, value) if isinstance(value, str) else value


def _merge_assessment(rows):
    assessments = [row for row in rows if isinstance(row, Mapping)]
    if not assessments:
        return None
    evidence_uids = sorted({item for row in assessments for item in row.get("evidence_uids", [])})
    confirmed = [row for row in assessments if row.get("status") == "confirmed"]
    selected: dict[str, Any] = deepcopy(dict(confirmed[0] if confirmed else assessments[0]))
    selected["evidence_uids"] = evidence_uids
    bases = []
    for row in assessments:
        basis = row.get("basis")
        if isinstance(basis, str) and basis.strip() and basis not in bases:
            bases.append(basis)
    if bases:
        selected["basis"] = "。".join(bases)
    return selected


def _merge_entity_rows(rows):
    result = deepcopy(rows[0])
    for row in rows[1:]:
        for key, value in row.items():
            if key == "uid":
                continue
            if key == "evidence_uids":
                result[key] = sorted(set(result.get(key, [])) | set(value or []))
            elif result.get(key) is None and value is not None:
                result[key] = deepcopy(value)
    diagrams = [row["access_diagram"] for row in rows if isinstance(row.get("access_diagram"), Mapping)]
    if diagrams:
        bases = []
        for diagram in diagrams:
            basis = diagram.get("basis")
            if isinstance(basis, str) and basis and basis not in bases:
                bases.append(basis)
        result["access_diagram"] = {
            "status": "present" if any(item.get("status") == "present" for item in diagrams)
            else diagrams[0].get("status"),
            "basis": "；".join(bases),
            "evidence_uids": sorted({evidence for item in diagrams for evidence in item.get("evidence_uids", [])}),
        }
    return result


def _merge_connection_order(rows, relation_uid, conflicts):
    observations = [row["connection_order"] for row in rows if isinstance(row.get("connection_order"), Mapping)]
    if not observations:
        return None
    if len(observations) == 1:
        return deepcopy(observations[0])
    evidence_uids = sorted({
        evidence for observation in observations for evidence in observation.get("evidence_uids", [])
    })
    confirmed = [
        observation for observation in observations
        if observation.get("status") == "confirmed"
        and type(observation.get("value")) is int
        and observation["value"] >= 1
    ]
    values = {observation["value"] for observation in confirmed}
    if len(confirmed) == len(observations) and len(values) == 1:
        bases = []
        for observation in confirmed:
            basis = observation.get("basis")
            if isinstance(basis, str) and basis and basis not in bases:
                bases.append(basis)
        return {
            "status": "confirmed",
            "value": next(iter(values)),
            "basis": "；".join(bases),
            "evidence_uids": evidence_uids,
        }
    reason = "跨册来源对同一组串的接入顺序存在冲突。"
    if (confirmed and len(confirmed) != len(observations)) or len(values) > 1:
        conflicts.append({
            "relation_uid": relation_uid,
            "field": "connection_order",
            "evidence_uids": evidence_uids,
            "candidate_uids": [],
            "reason": reason,
        })
    return {"status": "unresolved", "basis": reason, "evidence_uids": evidence_uids}


def _make_codes_unique(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row.get("code")].append(row)
    for code, group in grouped.items():
        if not code or len(group) < 2:
            continue
        for index, row in enumerate(sorted(group, key=lambda item: item["uid"]), 1):
            row.setdefault("original_code", code)
            row["code"] = f"{code}~{index:02}"


def _merge_target(rows, field, conflicts):
    targets = [row[field] for row in rows if isinstance(row.get(field), Mapping)]
    if not targets:
        return None
    target_uids = {target.get("target_uid") for target in targets if target.get("target_uid")}
    if len(target_uids) > 1:
        evidence_uids = sorted({item for target in targets for item in target.get("evidence_uids", [])})
        candidates = sorted(target_uids | {item for target in targets for item in target.get("candidates", [])})
        result = deepcopy(targets[0])
        result.update(
            status="unresolved",
            target_uid=None,
            candidates=candidates,
            basis="跨册来源对同一关系给出了不同目标",
            method="reasoned",
            evidence_uids=evidence_uids,
        )
        conflicts.append({"field": field, "evidence_uids": evidence_uids, "candidate_uids": candidates})
        return result
    result = _merge_assessment(targets)
    if result is None:
        return None
    selected = next((target for target in targets if target.get("status") == "confirmed"), targets[0])
    for key in ("target_uid", "observed_code"):
        if key in selected:
            result[key] = deepcopy(selected[key])
    if result.get("status") == "confirmed":
        result["candidates"] = []
    else:
        result["candidates"] = sorted({
            item for target in targets for item in target.get("candidates", [])
        })
    return result


REVERSE_STATUS_PRECEDENCE = ("conflict", "ambiguous", "insufficient", "supported")
MEMBERSHIP_REVERSE_PRECEDENCE = ("ambiguous", "insufficient", "supported")
LABEL_BINDING_PRECEDENCE = ("conflict", "insufficient", "supported")


def _aggregate_status(rows, field, precedence):
    if not any(field in row for row in rows):
        return None
    values = [row.get(field, "insufficient") for row in rows]
    for status in precedence:
        if status in values:
            return status
    return values[0]


def _adjacent_edges(module_uids):
    return {frozenset(pair) for pair in zip(module_uids, module_uids[1:])}


def _segment_signature(segments):
    return tuple(sorted(
        min(segment, segment[::-1])
        for segment in (tuple(row) for row in segments)
        if segment
    ))


def _edge_entries(rows):
    entries: dict[Any, dict[str, Any]] = {}
    for row in rows:
        for edge in (*row.get("edge_observations", []), *row.get("unresolved_edges", [])):
            key = frozenset(edge["module_uids"])
            entry = entries.setdefault(key, {
                "module_uids": list(edge["module_uids"]),
                "evidence_uids": set(),
                "extra": {},
            })
            entry["evidence_uids"].update(edge.get("evidence_uids") or [])
            for name, value in edge.items():
                if name not in ("module_uids", "evidence_uids") and name not in entry["extra"]:
                    entry["extra"][name] = deepcopy(value)
    return entries


def _edge_row(entry, module_uids=None):
    return {
        **deepcopy(entry["extra"]),
        "module_uids": list(module_uids or entry["module_uids"]),
        "evidence_uids": sorted(entry["evidence_uids"]),
    }


def _merge_series(rows, relation_uid, conflicts):
    if len(rows) == 1:
        result = deepcopy(rows[0])
        result["uid"] = relation_uid
        result["module_uids"] = sorted(set(result.get("module_uids", [])))
        return result
    result = deepcopy(rows[0])
    result["uid"] = relation_uid
    result["module_uids"] = sorted({item for row in rows for item in row.get("module_uids", [])})
    membership = _merge_assessment([row.get("membership") for row in rows])
    membership_reverse = _aggregate_status(
        rows, "membership_reverse_status", MEMBERSHIP_REVERSE_PRECEDENCE,
    )
    if membership_reverse is not None:
        result["membership_reverse_status"] = membership_reverse
    membership_unconfirmed = any(
        isinstance(row.get("membership"), Mapping)
        and row["membership"].get("status") != "confirmed"
        for row in rows
    ) or membership_reverse not in (None, "supported")
    if membership is not None:
        if membership_unconfirmed:
            membership = {**membership, "status": "unresolved"}
        result["membership"] = membership

    complete_orders = [
        tuple(row["ordered_module_uids"])
        for row in rows if row.get("ordered_module_uids")
    ]
    order_signatures = {min(order, order[::-1]) for order in complete_orders}
    segment_groups = [
        row.get("confirmed_segments") or []
        for row in rows if row.get("confirmed_segments")
    ]
    segment_signatures = {_segment_signature(segments) for segments in segment_groups}
    order_conflict = len(order_signatures) > 1 or len(segment_signatures) > 1
    chosen_order = list(complete_orders[0]) if len(order_signatures) == 1 else None
    chosen_segments = (
        deepcopy(segment_groups[0])
        if chosen_order is None and len(segment_signatures) == 1
        else []
    )
    if chosen_order is not None:
        if set(chosen_order) != set(result["module_uids"]):
            order_conflict = True
        allowed_edges = _adjacent_edges(chosen_order)
        for segments in segment_groups:
            segment_edges = {
                edge for segment in segments for edge in _adjacent_edges(segment)
            }
            if not allowed_edges.issuperset(segment_edges):
                order_conflict = True
                break
    if membership_unconfirmed and chosen_order is not None:
        order_conflict = True
    order_statuses = [
        row["order"].get("status") for row in rows
        if isinstance(row.get("order"), Mapping)
    ]
    mixed_order_status = (
        "confirmed" in order_statuses
        and any(status != "confirmed" for status in order_statuses)
    )
    if mixed_order_status and (chosen_order is not None or chosen_segments):
        order_conflict = True
    if order_conflict:
        chosen_order = None
        chosen_segments = []

    order_assessment = _merge_assessment([row.get("order") for row in rows])
    if order_assessment is not None:
        result["order"] = order_assessment
    edge_entries = _edge_entries(rows)
    if order_conflict:
        order_refs = sorted({
            evidence
            for row in rows
            for evidence in (row.get("order") or {}).get("evidence_uids", [])
        })
        if not order_refs:
            order_refs = sorted({
                evidence
                for entry in edge_entries.values()
                for evidence in entry["evidence_uids"]
            })
        reason = (
            "跨册合并后的成员归属未确认，串联顺序不能确认。"
            if membership_unconfirmed
            else "跨册来源对同一组串的串联顺序存在冲突。"
        )
        result["order"] = {
            "status": "unresolved",
            "method": "reasoned",
            "basis": reason,
            "evidence_uids": order_refs,
        }
        conflicts.append({
            "relation_uid": relation_uid,
            "field": "order",
            "evidence_uids": order_refs,
            "candidate_uids": [],
            "reason": reason,
        })

    if order_conflict:
        result["ordered_module_uids"] = None
        result["confirmed_segments"] = []
        confirmed_pairs = []
    elif chosen_order is not None:
        result["ordered_module_uids"] = chosen_order
        result["confirmed_segments"] = []
        confirmed_pairs = list(zip(chosen_order, chosen_order[1:]))
    else:
        result["ordered_module_uids"] = None
        result["confirmed_segments"] = deepcopy(chosen_segments)
        confirmed_pairs = [
            pair for segment in chosen_segments for pair in zip(segment, segment[1:])
        ]

    confirmed_keys = {frozenset(pair) for pair in confirmed_pairs}
    has_observations = any("edge_observations" in row for row in rows)
    if has_observations:
        observations = []
        for pair in confirmed_pairs:
            entry = edge_entries.get(frozenset(pair))
            observations.append(
                _edge_row(entry, pair) if entry is not None
                else {"module_uids": list(pair), "evidence_uids": []}
            )
        result["edge_observations"] = observations
    else:
        result.pop("edge_observations", None)
    remaining = [
        _edge_row(entry)
        for key, entry in edge_entries.items()
        if key not in confirmed_keys
    ]
    if remaining:
        result["unresolved_edges"] = remaining
    else:
        result.pop("unresolved_edges", None)

    reverse_status = _aggregate_status(rows, "reverse_status", REVERSE_STATUS_PRECEDENCE)
    if reverse_status is not None:
        if order_conflict and reverse_status in {"supported", "insufficient"}:
            reverse_status = "ambiguous"
        result["reverse_status"] = reverse_status
    label_binding = _aggregate_status(rows, "label_binding_status", LABEL_BINDING_PRECEDENCE)
    if label_binding is not None:
        result["label_binding_status"] = label_binding
    return result


def _merge_relation_rows(name, rows, conflicts, relation_mapping):
    key_field = RELATION_KEYS.get(name)
    grouped = defaultdict(list)
    for row in rows:
        key = row.get(key_field) if key_field else row.get("uid")
        grouped[key].append(row)
    result = []
    for key, group in grouped.items():
        original_uids = [row["uid"] for row in group]
        relation_uid = original_uids[0] if len(group) == 1 else uid(name[:-1] if name.endswith("s") else name, key)
        for original_uid in original_uids:
            relation_mapping[original_uid] = relation_uid
        if name == "series":
            result.append(_merge_series(group, relation_uid, conflicts))
            continue
        merged = deepcopy(group[0])
        merged["uid"] = relation_uid
        evidence_uids = sorted({item for row in group for item in row.get("evidence_uids", [])})
        if evidence_uids:
            merged["evidence_uids"] = evidence_uids
        else:
            merged.pop("evidence_uids", None)
        if name == "string_connections":
            for field in ("inverter", "mppt", "terminal"):
                before = len(conflicts)
                merged[field] = _merge_target(group, field, conflicts)
                for conflict in conflicts[before:]:
                    conflict["relation_uid"] = merged["uid"]
            connection_order = _merge_connection_order(group, merged["uid"], conflicts)
            if connection_order is None:
                merged.pop("connection_order", None)
            else:
                merged["connection_order"] = connection_order
        elif name in {"terminal_mppts", "mppt_inverters"}:
            before = len(conflicts)
            merged["target"] = _merge_target(group, "target", conflicts)
            for conflict in conflicts[before:]:
                conflict["relation_uid"] = merged["uid"]
        result.append(merged)
    return result


def apply_station_entity_registry(topology, registry):
    """Rewrite localized topology objects to station entity UIDs.

    The returned conflicts are intentionally separate from the rewritten topology so
    the caller can persist them as unresolved delivery issues with drawing evidence.
    """
    mapping = registry["source_to_station_uid"]
    result = deepcopy(topology)
    for _entity_kind, collection in ENTITY_COLLECTIONS:
        rows = [_rewrite(row, mapping) for row in result.get(collection, [])]
        grouped = defaultdict(list)
        for row in rows:
            grouped[row["uid"]].append(row)
        result[collection] = [_merge_entity_rows(group) for group in grouped.values()]
        _make_codes_unique(result[collection])

    conflicts: list[Any] = []
    relation_mapping: dict[Any, Any] = {}
    relations = {}
    for name, rows in result.get("relations", {}).items():
        relations[name] = _merge_relation_rows(
            name, [_rewrite(row, mapping) for row in rows], conflicts, relation_mapping,
        )
    result["relations"] = relations
    return result, mapping, conflicts, relation_mapping
