"""Contracts for cross-booklet entity candidates and model decisions."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from copy import deepcopy

from .drawing import uid


ENTITY_KINDS = frozenset({"module", "string", "inverter", "mppt", "terminal"})
MATCH_STATUSES = frozenset({"pending", "confirmed", "inferred", "unresolved"})
MATCH_JUDGMENTS = frozenset({"matched", "not_matched", "uncertain"})
EVIDENCE_CLASSES = frozenset({"direct", "inferred", "unresolved"})
DECISION_BASIS = frozenset({"title", "number", "geometry", "kind", "hierarchy"})

NODE_FIELDS = frozenset({
    "uid", "booklet_id", "object_uid", "entity_kind", "code", "unit_uids", "evidence_uids",
})
CANDIDATE_FIELDS = frozenset({
    "uid", "left", "right", "blocking_basis", "evidence_uids", "status",
})
DECISION_FIELDS = frozenset({
    "candidate_id", "judgment", "status", "evidence_class", "basis", "evidence_uids", "reason",
})
GRAPH_FIELDS = frozenset({"schema_version", "nodes", "candidates", "uncovered_nodes"})


def _text(value, label):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be non-empty text")
    return value.strip()


def _uids(value, label, *, required=False):
    if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
        raise ValueError(f"{label} must be a list of non-empty UIDs")
    result = sorted(set(value))
    if required and not result:
        raise ValueError(f"{label} must not be empty")
    return result


def _id_set(values):
    if values is None or isinstance(values, frozenset):
        return values
    return frozenset(values)


def _normalize_endpoint(value, label):
    if not isinstance(value, Mapping) or set(value) != {"node_uid", "booklet_id", "object_uid", "unit_uid"}:
        raise ValueError(f"{label} has an invalid shape")
    return {
        "node_uid": _text(value["node_uid"], f"{label}.node_uid"),
        "booklet_id": _text(value["booklet_id"], f"{label}.booklet_id"),
        "object_uid": _text(value["object_uid"], f"{label}.object_uid"),
        "unit_uid": _text(value["unit_uid"], f"{label}.unit_uid"),
    }


def _validate_entity_node(document, *, booklet_ids, evidence_ids):
    if not isinstance(document, Mapping) or set(document) != NODE_FIELDS:
        raise ValueError("entity candidate node has an invalid shape")
    result = {
        "uid": _text(document["uid"], "entity node uid"),
        "booklet_id": _text(document["booklet_id"], "entity node booklet_id"),
        "object_uid": _text(document["object_uid"], "entity node object_uid"),
        "entity_kind": _text(document["entity_kind"], "entity node entity_kind"),
        "code": document["code"],
        "unit_uids": _uids(document["unit_uids"], "entity node unit_uids"),
        "evidence_uids": _uids(document["evidence_uids"], "entity node evidence_uids", required=True),
    }
    if result["entity_kind"] not in ENTITY_KINDS:
        raise ValueError("entity node has an invalid entity_kind")
    if result["code"] is not None:
        result["code"] = _text(result["code"], "entity node code")
    if booklet_ids is not None and result["booklet_id"] not in booklet_ids:
        raise ValueError("entity node refers to an unknown booklet")
    if evidence_ids is not None and not evidence_ids.issuperset(result["evidence_uids"]):
        raise ValueError("entity node refers to unknown drawing evidence")
    return result


def validate_entity_node(document, *, booklet_ids=None, evidence_ids=None):
    return _validate_entity_node(
        document,
        booklet_ids=_id_set(booklet_ids),
        evidence_ids=_id_set(evidence_ids),
    )


def _validate_entity_candidate(document, *, node_ids, booklet_ids, evidence_ids):
    if not isinstance(document, Mapping) or set(document) != CANDIDATE_FIELDS:
        raise ValueError("entity candidate has an invalid shape")
    left = _normalize_endpoint(document["left"], "entity candidate left")
    right = _normalize_endpoint(document["right"], "entity candidate right")
    if left["booklet_id"] == right["booklet_id"]:
        raise ValueError("entity candidate must connect different booklets")
    if left["object_uid"] == right["object_uid"]:
        raise ValueError("entity candidate endpoints must be different source objects")
    status = _text(document["status"], "entity candidate status")
    if status not in MATCH_STATUSES:
        raise ValueError("entity candidate has an invalid status")
    if booklet_ids is not None and (
        left["booklet_id"] not in booklet_ids or right["booklet_id"] not in booklet_ids
    ):
        raise ValueError("entity candidate refers to an unknown booklet")
    if node_ids is not None and (
        left["node_uid"] not in node_ids or right["node_uid"] not in node_ids
    ):
        raise ValueError("entity candidate refers to an unknown node")
    evidence_uids = _uids(document["evidence_uids"], "entity candidate evidence_uids", required=True)
    if evidence_ids is not None and not evidence_ids.issuperset(evidence_uids):
        raise ValueError("entity candidate refers to unknown drawing evidence")
    blocking_basis = _uids(document["blocking_basis"], "entity candidate blocking_basis", required=True)
    return {
        "uid": _text(document["uid"], "entity candidate uid"),
        "left": left,
        "right": right,
        "blocking_basis": blocking_basis,
        "evidence_uids": evidence_uids,
        "status": status,
    }


def validate_entity_candidate(document, *, node_ids=None, booklet_ids=None, evidence_ids=None):
    return _validate_entity_candidate(
        document,
        node_ids=_id_set(node_ids),
        booklet_ids=_id_set(booklet_ids),
        evidence_ids=_id_set(evidence_ids),
    )


def _validate_match_decision(document, *, candidate_ids, evidence_ids):
    if not isinstance(document, Mapping) or set(document) != DECISION_FIELDS:
        raise ValueError("entity match decision has an invalid shape")
    candidate_id = _text(document["candidate_id"], "match decision candidate_id")
    judgment = _text(document["judgment"], "match decision judgment")
    status = _text(document["status"], "match decision status")
    evidence_class = _text(document["evidence_class"], "match decision evidence_class")
    if judgment not in MATCH_JUDGMENTS:
        raise ValueError("match decision has an invalid judgment")
    if status not in MATCH_STATUSES - {"pending"}:
        raise ValueError("match decision has an invalid status")
    if evidence_class not in EVIDENCE_CLASSES:
        raise ValueError("match decision has an invalid evidence_class")
    expected_class = {"confirmed": "direct", "inferred": "inferred", "unresolved": "unresolved"}[status]
    if evidence_class != expected_class:
        raise ValueError("match decision status and evidence_class disagree")
    if status == "unresolved" and judgment != "uncertain":
        raise ValueError("unresolved match decision must have uncertain judgment")
    if status != "unresolved" and judgment not in {"matched", "not_matched"}:
        raise ValueError("resolved match decision must have matched or not_matched judgment")
    if candidate_ids is not None and candidate_id not in candidate_ids:
        raise ValueError("match decision refers to an unknown candidate")
    basis = _uids(document["basis"], "match decision basis", required=True)
    if any(item not in DECISION_BASIS for item in basis):
        raise ValueError("match decision has an invalid basis")
    evidence_uids = _uids(document["evidence_uids"], "match decision evidence_uids", required=True)
    if evidence_ids is not None and not evidence_ids.issuperset(evidence_uids):
        raise ValueError("match decision refers to unknown drawing evidence")
    return {
        "candidate_id": candidate_id,
        "judgment": judgment,
        "status": status,
        "evidence_class": evidence_class,
        "basis": basis,
        "evidence_uids": evidence_uids,
        "reason": _text(document["reason"], "match decision reason"),
    }


def validate_match_decision(document, *, candidate_ids=None, evidence_ids=None):
    return _validate_match_decision(
        document,
        candidate_ids=_id_set(candidate_ids),
        evidence_ids=_id_set(evidence_ids),
    )


def validate_match_decisions(documents, *, candidate_ids=None, evidence_ids=None):
    prepared_candidates = _id_set(candidate_ids)
    prepared_evidence = _id_set(evidence_ids)
    return [
        _validate_match_decision(
            row,
            candidate_ids=prepared_candidates,
            evidence_ids=prepared_evidence,
        )
        for row in documents
    ]


def validate_entity_candidate_graph(document, *, booklet_ids=None, evidence_ids=None):
    if not isinstance(document, Mapping) or set(document) != GRAPH_FIELDS:
        raise ValueError("entity candidate graph has an invalid shape")
    if document["schema_version"] != 1:
        raise ValueError("unsupported entity candidate graph schema")
    prepared_booklets = _id_set(booklet_ids)
    prepared_evidence = _id_set(evidence_ids)
    nodes = [
        _validate_entity_node(row, booklet_ids=prepared_booklets, evidence_ids=prepared_evidence)
        for row in document["nodes"]
    ]
    node_ids = {row["uid"] for row in nodes}
    object_ids = {row["object_uid"] for row in nodes}
    if len(node_ids) != len(nodes) or len(object_ids) != len(nodes):
        raise ValueError("entity candidate graph has repeated node identifiers")
    candidates = [
        _validate_entity_candidate(
            row,
            node_ids=node_ids,
            booklet_ids=prepared_booklets,
            evidence_ids=prepared_evidence,
        )
        for row in document["candidates"]
    ]
    candidate_ids = {row["uid"] for row in candidates}
    if len(candidate_ids) != len(candidates):
        raise ValueError("entity candidate graph has repeated candidate identifiers")
    uncovered_nodes = _uids(document["uncovered_nodes"], "entity candidate graph uncovered_nodes")
    if not node_ids.issuperset(uncovered_nodes):
        raise ValueError("entity candidate graph refers to an unknown uncovered node")
    return {
        "schema_version": 1,
        "nodes": nodes,
        "candidates": candidates,
        "uncovered_nodes": uncovered_nodes,
    }


def build_match_decision(candidate, *, judgment, status, basis, evidence_uids, reason):
    return validate_match_decision({
        "candidate_id": candidate["uid"],
        "judgment": judgment,
        "status": status,
        "evidence_class": {"confirmed": "direct", "inferred": "inferred", "unresolved": "unresolved"}[status],
        "basis": list(basis),
        "evidence_uids": list(evidence_uids),
        "reason": reason,
    })


def match_decision_metrics(decisions):
    counts = Counter(row["evidence_class"] for row in decisions)
    return {key: counts.get(key, 0) for key in sorted(EVIDENCE_CLASSES)}


def copy_candidate_graph(document):
    return deepcopy(validate_entity_candidate_graph(document))


def candidate_uid(station_id, left, right):
    return uid("registration", station_id, left["booklet_id"], right["booklet_id"], {
        "booklet_id": left["booklet_id"],
        "unit_uid": left.get("unit_uid") or left.get("node_uid"),
        "region_id": left.get("region_id"),
        "object_uid": left["object_uid"],
    }, {
        "booklet_id": right["booklet_id"],
        "unit_uid": right.get("unit_uid") or right.get("node_uid"),
        "region_id": right.get("region_id"),
        "object_uid": right["object_uid"],
    })
