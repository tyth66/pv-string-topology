"""Build a station entity registry from localized booklet snapshots."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Mapping
from copy import deepcopy
from itertools import combinations

from .drawing import uid
from .entity_candidates import (
    build_match_decision,
    candidate_uid,
    validate_entity_candidate_graph,
    validate_match_decision,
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


def _source_units(snapshot, evidence_uids):
    evidence_by_uid = {row["uid"]: row for row in snapshot.evidence.get("evidence", [])}
    return sorted({evidence_by_uid[item]["unit_uid"] for item in evidence_uids if item in evidence_by_uid})


def collect_entity_nodes(localized_booklets):
    nodes = []
    for booklet_id, snapshot in localized_booklets:
        for entity_kind, collection in ENTITY_COLLECTIONS:
            for row in snapshot.topology.get(collection, []):
                evidence_uids = sorted(set(row.get("evidence_uids") or []))
                object_uid = row["uid"]
                nodes.append({
                    "uid": uid("entity-node", booklet_id, entity_kind, object_uid),
                    "booklet_id": booklet_id,
                    "object_uid": object_uid,
                    "entity_kind": entity_kind,
                    "code": row.get("code") or row.get("original_code"),
                    "unit_uids": _source_units(snapshot, evidence_uids),
                    "evidence_uids": evidence_uids,
                })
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
    if _normalized_code(left) and _normalized_code(left) == _normalized_code(right):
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


def _module_hierarchy_keys(localized_booklets):
    keys = defaultdict(set)
    for _booklet_id, snapshot in localized_booklets:
        strings = {row["uid"]: row for row in snapshot.topology.get("strings", [])}
        for series in snapshot.topology.get("relations", {}).get("series", []):
            string = strings.get(series.get("string_uid"))
            string_code = _normalized_code(string) if string is not None else None
            if not string_code:
                continue
            module_uids = series.get("ordered_module_uids") or series.get("module_uids") or []
            for index, module_uid in enumerate(module_uids):
                keys[module_uid].add(("module", "hierarchy", string_code, index))
    return keys


def build_entity_candidate_graph(station_id, localized_booklets):
    nodes = collect_entity_nodes(localized_booklets)
    hierarchy_keys = _module_hierarchy_keys(localized_booklets)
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

    candidates = []
    candidate_by_uid = {}
    covered = set()
    for group_key, group in grouped.items():
        if group_key[0] == "unidentified":
            booklet_counts = defaultdict(int)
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

    booklet_ids = [booklet_id for booklet_id, _ in localized_booklets]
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
            decisions.append(build_match_decision(
                candidate,
                judgment="uncertain",
                status="unresolved",
                basis=["kind"],
                evidence_uids=candidate["evidence_uids"],
                reason="候选实体尚未完成站级原图确认。",
            ))
            continue
        if registration["left"].get("object_uid") != candidate["left"]["object_uid"] \
                or registration["right"].get("object_uid") != candidate["right"]["object_uid"]:
            raise ValueError(f"Registration {candidate['uid']} endpoints do not match the entity candidate")
        decision = {
            "candidate_id": candidate["uid"],
            "judgment": registration["judgment"],
            "status": registration["status"],
            "evidence_class": registration["evidence_class"],
            "basis": [field for field, refs in registration["basis"].items() if refs] or ["kind"],
            "evidence_uids": registration["evidence_uids"] or candidate["evidence_uids"],
            "reason": registration["reason"],
        }
        decisions.append(validate_match_decision(decision, candidate_ids={candidate["uid"]}, evidence_ids=evidence_ids))
    return decisions


def build_station_entity_registry(
    station_id,
    localized_booklets,
    registrations=(),
    *,
    additional_evidence_ids=(),
):
    graph = build_entity_candidate_graph(station_id, localized_booklets)
    decisions = _decision_map(graph, registrations, additional_evidence_ids)
    nodes = {row["uid"]: row for row in graph["nodes"]}
    parent, find, union = _union_find(nodes)
    candidates = {row["uid"]: row for row in graph["candidates"]}
    for decision in decisions:
        if decision["judgment"] != "matched" or decision["status"] not in {"confirmed", "inferred"}:
            continue
        candidate = candidates[decision["candidate_id"]]
        union(candidate["left"]["node_uid"], candidate["right"]["node_uid"])

    components = defaultdict(list)
    for node in nodes.values():
        components[find(node["uid"])].append(node)
    source_to_station_uid = {}
    entities = []
    for component in components.values():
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
            "evidence_class": "direct" if len(component) == 1 else next(
                decision["evidence_class"] for decision in decisions
                if decision["judgment"] == "matched"
                and {candidates[decision["candidate_id"]]["left"]["node_uid"],
                    candidates[decision["candidate_id"]]["right"]["node_uid"]} <= {node["uid"] for node in component}
            ),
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


def validate_station_entity_registry(document, *, evidence_ids=None):
    required = {"schema_version", "entities", "source_to_station_uid", "candidate_graph", "decisions", "unresolved_decisions"}
    if not isinstance(document, Mapping) or set(document) != required:
        raise ValueError("station entity registry has an invalid shape")
    if document["schema_version"] != 1:
        raise ValueError("unsupported station entity registry schema")
    graph = validate_entity_candidate_graph(document["candidate_graph"], evidence_ids=evidence_ids)
    candidate_ids = {row["uid"] for row in graph["candidates"]}
    decisions = [validate_match_decision(
        row,
        candidate_ids=candidate_ids,
        evidence_ids=evidence_ids,
    ) for row in document["decisions"]]
    if len({row["candidate_id"] for row in decisions}) != len(decisions):
        raise ValueError("station entity registry has repeated decisions")
    mappings = document["source_to_station_uid"]
    if not isinstance(mappings, Mapping) or any(not isinstance(k, str) or not isinstance(v, str) for k, v in mappings.items()):
        raise ValueError("station entity registry has invalid source mappings")
    unresolved = [validate_match_decision(
        row,
        candidate_ids=candidate_ids,
        evidence_ids=evidence_ids,
    ) for row in document["unresolved_decisions"]]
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


def _merge_unique(values):
    result = []
    seen = set()
    for value in values:
        if isinstance(value, list):
            for item in value:
                marker = repr(item)
                if marker not in seen:
                    seen.add(marker)
                    result.append(deepcopy(item))
    return result


def _merge_assessment(rows):
    assessments = [row for row in rows if isinstance(row, Mapping)]
    if not assessments:
        return None
    evidence_uids = sorted({item for row in assessments for item in row.get("evidence_uids", [])})
    confirmed = [row for row in assessments if row.get("status") == "confirmed"]
    selected = deepcopy(confirmed[0] if confirmed else assessments[0])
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
    return result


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
        candidates = sorted({item for target in targets for item in target.get("candidates", [])})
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
    for key in ("target_uid", "observed_code", "candidates"):
        if key in selected:
            result[key] = deepcopy(selected[key])
    result.setdefault("candidates", [])
    return result


def _merge_series(rows, relation_uid):
    result = deepcopy(rows[0])
    result["uid"] = relation_uid
    result["module_uids"] = sorted({item for row in rows for item in row.get("module_uids", [])})
    orders = [tuple(row["ordered_module_uids"]) for row in rows if row.get("ordered_module_uids")]
    if orders and len(set(orders)) == 1:
        result["ordered_module_uids"] = list(orders[0])
    else:
        result["ordered_module_uids"] = None
    result["confirmed_segments"] = _merge_unique([row.get("confirmed_segments", []) for row in rows])
    for field in ("membership", "order"):
        assessment = _merge_assessment([row.get(field) for row in rows])
        if assessment is not None:
            result[field] = assessment
    if len(set(orders)) > 1:
        evidence_uids = sorted({item for row in rows for item in row.get("order", {}).get("evidence_uids", [])})
        result["order"] = {
            "status": "unresolved",
            "method": "reasoned",
            "basis": "跨册来源对同一组串的串联顺序存在冲突",
            "evidence_uids": evidence_uids,
        }
        result["confirmed_segments"] = []
    unresolved_edges = _merge_unique([row.get("unresolved_edges", []) for row in rows])
    if unresolved_edges:
        result["unresolved_edges"] = unresolved_edges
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
            result.append(_merge_series(group, relation_uid))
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

    conflicts = []
    relation_mapping = {}
    relations = {}
    for name, rows in result.get("relations", {}).items():
        relations[name] = _merge_relation_rows(
            name, [_rewrite(row, mapping) for row in rows], conflicts, relation_mapping,
        )
    result["relations"] = relations
    return result, mapping, conflicts, relation_mapping
