"""Verifiable progress extraction from Worker-owned drawing fact results."""

from __future__ import annotations

from collections import Counter
from collections.abc import Mapping
from hashlib import sha256
import json
import math
from typing import Any, TypeGuard

from pv_topology.contracts.fact_snapshot import FACT_RULES
from pv_topology.engineering.fact_problems import failure_fingerprint


GRID = 64
CELLS = GRID * GRID
COVERAGE_EVENT_CELLS = max(1, CELLS // 20)
MAX_COVERAGE_UNITS = 256
MAX_CLAIMS = 8192
MAX_VALUES_PER_CLAIM = 16
MAX_REFS_PER_VALUE = 128
MAX_MILESTONES = 2048
MAX_ISSUES = 4096
MAX_RECEIPTS = 32
MAX_INVALIDATED_RECEIPTS = 24
MAX_DRAFT_ITEMS = 32
MAX_SCRIPT_PATH = 160
MAX_CHECK_STATES = 128

RULES_PREFIX = "REPLAY_"


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()[:32]


def _nonnegative_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _bbox(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if not all(_finite_number(item) for item in value):
        return None
    x0, y0, x1, y1 = (float(item) for item in value)
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1, y1]


def _quantized_bbox(value: Any) -> list[float] | None:
    box = _bbox(value)
    if box is None:
        return None
    return [round(item, 1) for item in box]


def _valid_digest(value: Any) -> str | None:
    if (isinstance(value, str) and len(value) == 64
            and all(char in "0123456789abcdef" for char in value)):
        return value
    return None


def _safe_token(value: Any, limit: int = 80) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= limit:
        return None
    if any(ord(char) < 32 or char.isspace() for char in value):
        return None
    return value


def _safe_path(value: Any, *, python: bool = False) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= MAX_SCRIPT_PATH:
        return None
    if any(ord(char) < 32 for char in value) or value.startswith(("/", "\\")) or "\\" in value:
        return None
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return None
    if python and not value.endswith(".py"):
        return None
    return value


def _safe_rule(value: Any) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 80:
        return None
    if any(ord(char) < 32 for char in value):
        return None
    return value


def _script_digest(files: Mapping[str, str]) -> str:
    encoded = json.dumps(
        sorted(files.items()), ensure_ascii=False, separators=(",", ":"), allow_nan=False
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _normalize_blocking_codes(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    for row in value[:MAX_DRAFT_ITEMS]:
        if not isinstance(row, Mapping):
            continue
        code = _safe_token(row.get("code"), 64)
        count = row.get("count")
        if code is not None and _nonnegative_int(count):
            result.append({"code": code, "count": int(count)})
    return result


def _normalize_draft(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    digest = _valid_digest(value.get("facts_digest"))
    if digest is None:
        return None
    raw_scripts = value.get("scripts")
    raw_outputs = value.get("outputs")
    raw_computations = value.get("computations")
    scripts: list[Any] = raw_scripts if isinstance(raw_scripts, list) else []
    outputs: list[Any] = raw_outputs if isinstance(raw_outputs, list) else []
    computations: list[Any] = raw_computations if isinstance(raw_computations, list) else []
    clean_scripts = list(dict.fromkeys(
        path for item in scripts if (path := _safe_path(item, python=True)) is not None
    ))[:MAX_DRAFT_ITEMS]
    clean_outputs = list(dict.fromkeys(
        path for item in outputs if (path := _safe_path(item)) is not None
    ))[:MAX_DRAFT_ITEMS]
    clean_computations = [
        item for raw in computations[:MAX_DRAFT_ITEMS]
        if (item := _safe_token(raw, 80)) is not None
    ]
    program_jobs = value.get("program_jobs")
    if not _nonnegative_int(program_jobs):
        program_jobs = 0
    return {
        "facts_digest": digest,
        "rules": _safe_rule(value.get("rules")),
        "scripts": clean_scripts,
        "outputs": clean_outputs,
        "computations": clean_computations,
        "program_jobs": program_jobs,
        "blocking_codes": _normalize_blocking_codes(value.get("blocking_codes")),
    }


def _normalize_scripts(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    digest = _valid_digest(value.get("sha256"))
    if digest is None:
        return None
    draft_digest = _valid_digest(value.get("draft_digest"))
    files = value.get("files")
    return {
        "sha256": digest,
        "draft_digest": draft_digest,
        "files": files if _nonnegative_int(files) else 0,
    }


def _normalize_receipt(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    kind = value.get("kind")
    if kind not in {"replay", "review", "accepted"}:
        return None
    if kind in {"replay", "review"}:
        receipt_id = _valid_digest(value.get("id"))
    else:
        receipt_id = _safe_token(value.get("id"), 128)
    facts_digest = _valid_digest(value.get("facts_digest"))
    if receipt_id is None or facts_digest is None:
        return None
    return {
        "kind": kind,
        "id": receipt_id,
        "facts_digest": facts_digest,
        "rules": _safe_rule(value.get("rules")),
        "scripts_sha256": _valid_digest(value.get("scripts_sha256")),
        "replay_id": _valid_digest(value.get("replay_id")),
    }


def _normalize_invalidation(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    kind = _safe_token(value.get("kind"), 32)
    reason = _safe_token(value.get("reason"), 64)
    receipt_id = _safe_token(value.get("id"), 128)
    if kind is None or reason is None or receipt_id is None:
        return None
    return {
        "kind": kind,
        "id": receipt_id,
        "facts_digest": _valid_digest(value.get("facts_digest")),
        "reason": reason,
    }


def _normalize_latest_reviewed(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    review_id = _valid_digest(value.get("review_id"))
    facts_digest = _valid_digest(value.get("facts_digest"))
    if review_id is None or facts_digest is None:
        return None
    return {
        "review_id": review_id,
        "facts_digest": facts_digest,
        "replay_id": _valid_digest(value.get("replay_id")),
        "rules": _safe_rule(value.get("rules")),
    }


def empty_fact_progress() -> dict[str, Any]:
    return {
        "coverage": {},
        "milestones": {"parse": [], "electrical": [], "replay": []},
        "claims": {},
        "scope_best_total": {},
        "issues_previous": {},
        "issues_pending": {},
        "issues_cleared": [],
        "replay_awards": [],
        "review_awards": [],
        "deliverable": None,
        "coverage_report": None,
        "draft": None,
        "scripts": None,
        "receipts": [],
        "invalidated_receipts": [],
        "latest_reviewed": None,
        "last_supported": {},
        "last_experiment": None,
        "last_check": None,
        "check_fingerprints": {},
    }


def ensure_fact_progress(value: Any) -> dict[str, Any]:
    """Fill fields absent from in-flight task budgets created before P3."""
    state = empty_fact_progress()
    if not isinstance(value, Mapping):
        return state
    for key in state:
        if key in value:
            state[key] = value[key]
    milestones = state.get("milestones")
    clean_milestones: dict[str, list[str]] = {"parse": [], "electrical": [], "replay": []}
    if isinstance(milestones, Mapping):
        for name in clean_milestones:
            raw = milestones.get(name)
            if isinstance(raw, list):
                clean_milestones[name] = [item for item in raw if isinstance(item, str)]
    state["milestones"] = clean_milestones
    for key in ("coverage", "claims", "scope_best_total", "issues_previous", "issues_pending"):
        if not isinstance(state.get(key), Mapping):
            state[key] = {}
    for key in ("issues_cleared", "replay_awards", "review_awards"):
        if not isinstance(state.get(key), list):
            state[key] = []
    if state.get("deliverable") is not None and not isinstance(state.get("deliverable"), Mapping):
        state["deliverable"] = None
    state["draft"] = _normalize_draft(state.get("draft"))
    state["scripts"] = _normalize_scripts(state.get("scripts"))
    raw_receipts_value = state.get("receipts")
    raw_receipts: list[Any] = raw_receipts_value if isinstance(raw_receipts_value, list) else []
    receipts: list[dict[str, Any]] = []
    for row in raw_receipts:
        normalized = _normalize_receipt(row)
        if normalized is not None and normalized not in receipts:
            receipts.append(normalized)
    state["receipts"] = receipts[:MAX_RECEIPTS]
    raw_invalidated = state.get("invalidated_receipts")
    invalidated: list[dict[str, Any]] = []
    if isinstance(raw_invalidated, list):
        for row in raw_invalidated:
            normalized = _normalize_invalidation(row)
            if normalized is not None and normalized not in invalidated:
                invalidated.append(normalized)
    state["invalidated_receipts"] = invalidated[-MAX_INVALIDATED_RECEIPTS:]
    state["latest_reviewed"] = _normalize_latest_reviewed(state.get("latest_reviewed"))
    raw_supported = state.get("last_supported")
    supported: dict[str, dict[str, Any]] = {}
    if isinstance(raw_supported, Mapping):
        for key, row in list(raw_supported.items())[:MAX_CLAIMS]:
            if not isinstance(key, str) or not isinstance(row, Mapping):
                continue
            value_hash = row.get("value_hash")
            if not isinstance(value_hash, str) or not value_hash:
                continue
            supported[key] = {
                "value_hash": value_hash,
                "kind": row.get("kind") if isinstance(row.get("kind"), str) else None,
                "field": row.get("field") if isinstance(row.get("field"), str) else None,
            }
    state["last_supported"] = supported
    state["last_experiment"] = (
        dict(state["last_experiment"])
        if isinstance(state.get("last_experiment"), Mapping)
        else None
    )
    state["last_check"] = (
        dict(state["last_check"])
        if isinstance(state.get("last_check"), Mapping)
        else None
    )
    raw_checks = state.get("check_fingerprints")
    checks: dict[str, dict[str, Any]] = {}
    if isinstance(raw_checks, Mapping):
        for key, row in list(raw_checks.items()):
            if not isinstance(key, str) or not isinstance(row, Mapping):
                continue
            fingerprint = row.get("fingerprint")
            digest = row.get("digest")
            if isinstance(fingerprint, str) and isinstance(digest, str):
                checks[key] = {"fingerprint": fingerprint, "digest": digest}
    state["check_fingerprints"] = dict(list(checks.items())[-MAX_CHECK_STATES:])
    return state


def _append_bounded(items: list[Any], value: Any, limit: int) -> bool:
    if value in items:
        return False
    if len(items) >= limit:
        return False
    items.append(value)
    return True


def _add_milestone(state: dict[str, Any], name: str, scope: str) -> bool:
    milestones = state["milestones"][name]
    return _append_bounded(milestones, scope, MAX_MILESTONES)


def _parse_raw(raw: Any) -> dict[str, Any] | None:
    try:
        if isinstance(raw, (bytes, bytearray)):
            text = bytes(raw).decode("utf-8")
        elif isinstance(raw, str):
            text = raw
        else:
            return None
        document = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
        return None
    return document if isinstance(document, dict) else None


def _point(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    if not all(_finite_number(item) for item in value):
        return None
    return [round(float(value[0]), 1), round(float(value[1]), 1)]


def _polygon(value: Any) -> list[list[float]] | None:
    if not isinstance(value, list) or len(value) < 3:
        return None
    points = [_point(item) for item in value]
    if any(point is None for point in points):
        return None
    clean = [point for point in points if point is not None]
    variants: list[list[list[float]]] = []
    for ordered in (clean, list(reversed(clean))):
        for index in range(len(ordered)):
            variants.append(ordered[index:] + ordered[:index])
    return min(variants)


def _evidence_keys(doc: Mapping[str, Any]) -> dict[str, str]:
    evidence = doc.get("evidence")
    if not isinstance(evidence, list):
        return {}
    keys: dict[str, str] = {}
    for row in evidence:
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            continue
        seqnos = row.get("seqnos")
        handles = row.get("entity_handles")
        normalized = [
            row.get("unit_id"),
            _quantized_bbox(row.get("bbox")),
            sorted(item for item in seqnos if _nonnegative_int(item)) if isinstance(seqnos, list) else None,
            sorted(item for item in handles if isinstance(item, str)) if isinstance(handles, list) else None,
        ]
        keys[row["id"]] = _digest(["evidence", normalized])
    return keys


def _object_index(
    doc: Mapping[str, Any],
    evidence: Mapping[str, str],
) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
    raw_objects = doc.get("objects")
    if not isinstance(raw_objects, list):
        return {}, {}
    objects: dict[str, dict[str, Any]] = {}
    ref_map: dict[str, list[str]] = {}
    for row in raw_objects:
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            continue
        oid = row["id"]
        kind = row.get("kind")
        code = row.get("original_code") or row.get("inferred_code")
        code_text = code.strip().upper() if isinstance(code, str) else ""
        refs = row.get("refs")
        raw_refs = [item for item in refs if isinstance(item, str)] if isinstance(refs, list) else []
        ref_keys = sorted({evidence[item] for item in raw_refs if item in evidence})
        unknown_refs = sorted(item for item in raw_refs if item not in evidence)
        polygon = _polygon(row.get("polygon"))
        if ref_keys or polygon or code_text:
            identity: Any = [kind, code_text, polygon, ref_keys, unknown_refs]
        else:
            identity = [kind, oid]
        phys = _digest(["object", identity])
        objects[oid] = {"phys": phys, "kind": kind, "refs": ref_keys}
        ref_map[oid] = ref_keys
    return objects, ref_map


def _object_value(value: Any, objects: Mapping[str, Mapping[str, Any]]) -> str | None:
    if not isinstance(value, str) or value not in objects:
        return None
    return str(objects[value]["phys"])


def _evidence_refs(value: Any, evidence: Mapping[str, str]) -> set[str]:
    if not isinstance(value, list):
        return set()
    return {evidence[item] for item in value if isinstance(item, str) and item in evidence}


def _judgment_refs(
    judgment: Mapping[str, Any],
    evidence: Mapping[str, str],
    objects: Mapping[str, Mapping[str, Any]],
    values: list[Any] | None = None,
) -> set[str]:
    refs = _evidence_refs(judgment.get("refs"), evidence)
    for value in values or ():
        if isinstance(value, str) and value in objects:
            refs.update(str(item) for item in objects[value].get("refs", []))
    return refs


def _claim_record(
    relation: Mapping[str, Any],
    field: str,
    objects: Mapping[str, Mapping[str, Any]],
    evidence: Mapping[str, str],
) -> dict[str, Any] | None:
    kind = relation.get("kind")
    subject = relation.get("subject")
    if not isinstance(kind, str) or not isinstance(subject, str) or subject not in objects:
        return None
    if field == "edges":
        edges = relation.get("edges")
        if not isinstance(edges, list):
            return None
        value_pairs: list[list[str]] = []
        refs = set(objects[subject].get("refs", []))
        for edge in edges:
            if not isinstance(edge, Mapping):
                return None
            left = _object_value(edge.get("from"), objects)
            right = _object_value(edge.get("to"), objects)
            if left is None or right is None:
                return None
            value_pairs.append([left, right])
            refs.update(_evidence_refs(edge.get("refs"), evidence))
            for endpoint in (edge.get("from"), edge.get("to")):
                if isinstance(endpoint, str) and endpoint in objects:
                    refs.update(str(item) for item in objects[endpoint].get("refs", []))
        value: Any = sorted(value_pairs)
    else:
        judgment = relation.get(field)
        if not isinstance(judgment, Mapping):
            return None
        raw_value = judgment.get("value")
        if raw_value is None:
            return None
        if field in ("membership", "order"):
            if not isinstance(raw_value, list):
                return None
            converted = [_object_value(item, objects) for item in raw_value]
            if any(item is None for item in converted):
                return None
            mapped = [item for item in converted if item is not None]
            value = sorted(mapped) if field == "membership" else mapped
            refs = _judgment_refs(judgment, evidence, objects, raw_value) | set(
                objects[subject].get("refs", [])
            )
        elif field == "connection_order":
            if not _nonnegative_int(raw_value):
                return None
            value = {"order": raw_value, "direction": judgment.get("direction")}
            refs = _judgment_refs(judgment, evidence, objects) | set(objects[subject].get("refs", []))
        else:
            mapped_value = _object_value(raw_value, objects)
            if mapped_value is None:
                return None
            value = mapped_value
            refs = _judgment_refs(judgment, evidence, objects, [raw_value]) | set(
                objects[subject].get("refs", [])
            )
    return {
        "key": _digest(["claim", kind, objects[subject]["phys"], field]),
        "value_hash": _digest(value),
        "refs": sorted({_digest(["ref", ref]) for ref in refs}),
    }


def _build_index(doc: Mapping[str, Any]) -> dict[str, Any] | None:
    evidence = _evidence_keys(doc)
    objects, _ = _object_index(doc, evidence)
    relations_raw = doc.get("relations")
    relations: dict[str, dict[str, Any]] = {}
    claims: dict[str, dict[str, Any]] = {}
    if isinstance(relations_raw, list):
        for relation in relations_raw:
            if not isinstance(relation, Mapping) or not isinstance(relation.get("id"), str):
                continue
            rid = relation["id"]
            kind = relation.get("kind")
            subject = relation.get("subject")
            if not isinstance(kind, str) or not isinstance(subject, str) or subject not in objects:
                continue
            relations[rid] = {
                "kind": kind,
                "subject": subject,
                "subject_phys": objects[subject]["phys"],
            }
            for field in (
                "membership",
                "order",
                "edges",
                "inverter",
                "mppt",
                "terminal",
                "connection_order",
                "target",
            ):
                if field not in relation:
                    continue
                claim = _claim_record(relation, field, objects, evidence)
                if claim is not None:
                    claims[claim["key"]] = {**claim, "kind": kind, "subject": subject, "field": field}
    index: dict[str, Any] = {
        "evidence": evidence,
        "objects": objects,
        "relations": relations,
        "claims": claims,
        "computations": {},
        "computation_indices": [],
    }
    computations_raw = doc.get("computations")
    computations: dict[str, str] = {}
    computation_indices: list[str] = []
    if isinstance(computations_raw, list):
        for row in computations_raw:
            if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
                continue
            raw_paths = row.get("fact_paths")
            paths = (
                sorted({_map_field(item, index) for item in raw_paths if isinstance(item, str)})
                if isinstance(raw_paths, list) else []
            )
            semantic = _digest([
                "computation",
                row.get("source") or "program",
                paths,
            ])
            computations[row["id"]] = semantic
            computation_indices.append(semantic)
    index["computations"] = computations
    index["computation_indices"] = computation_indices
    return index


def _support_claims(
    index: Mapping[str, Any] | None,
    verification: Any,
) -> dict[str, dict[str, Any]]:
    if not isinstance(index, Mapping) or not isinstance(verification, Mapping):
        return {}
    relations = index.get("relations")
    raw_claims = index.get("claims")
    if not isinstance(relations, Mapping) or not isinstance(raw_claims, Mapping):
        return {}
    supported: dict[str, dict[str, Any]] = {}
    for rid, checks in verification.items():
        if not isinstance(rid, str) or not isinstance(checks, Mapping):
            continue
        relation = relations.get(rid)
        if not isinstance(relation, Mapping):
            continue
        for field, status in checks.items():
            if status != "supported" or not isinstance(field, str):
                continue
            key = _digest(["claim", relation["kind"], relation["subject_phys"], field])
            raw_claim = raw_claims.get(key)
            if isinstance(raw_claim, Mapping):
                supported[key] = dict(raw_claim)
    return supported


def _scope_key(scope: Any, focus: Any, index: Mapping[str, Any] | None) -> str:
    if scope is None and focus is None:
        return "station"
    if scope == "station" and focus is None:
        return "station"
    objects = index.get("objects") if isinstance(index, Mapping) else None
    if isinstance(focus, str) and isinstance(objects, Mapping) and focus in objects:
        return f"local:{objects[focus]['phys']}"
    if isinstance(focus, str) and focus:
        return f"local:{focus}"
    if isinstance(scope, str) and isinstance(objects, Mapping):
        if scope in objects:
            return f"local:{objects[scope]['phys']}"
        relations = index.get("relations") if isinstance(index, Mapping) else None
        if isinstance(relations, Mapping) and scope in relations:
            relation = relations[scope]
            return f"local:{relation['subject_phys']}"
    if isinstance(scope, str) and scope:
        return f"local:{scope}"
    return "local:unknown"


def _public_scope(scope: str) -> str:
    return "station" if scope == "station" else "local"


def _semantic_digest(index: Mapping[str, Any] | None, fallback: str) -> str:
    if isinstance(index, Mapping):
        raw_claims = index.get("claims")
        if isinstance(raw_claims, Mapping) and raw_claims:
            rows = sorted(
                (key, claim.get("value_hash"))
                for key, claim in raw_claims.items()
                if isinstance(claim, Mapping)
            )
            return _digest(["semantics", rows])
        objects = index.get("objects")
        evidence = index.get("evidence")
        if isinstance(objects, Mapping) and objects:
            object_rows = sorted(
                (key, row.get("kind"), row.get("phys"))
                for key, row in objects.items()
                if isinstance(row, Mapping)
            )
            refs = sorted(evidence.values()) if isinstance(evidence, Mapping) else []
            return _digest(["semantics", "objects", object_rows, refs])
    return _digest(["semantics", fallback])


def _map_identifier(value: Any, index: Mapping[str, Any] | None) -> str:
    if not isinstance(value, str):
        return _digest(["other", value])
    if isinstance(index, Mapping):
        objects = index.get("objects")
        relations = index.get("relations")
        evidence = index.get("evidence")
        if isinstance(objects, Mapping) and value in objects:
            return f"object:{objects[value]['phys']}"
        if isinstance(relations, Mapping) and value in relations:
            relation = relations[value]
            return "relation:" + _digest(["relation", relation["kind"], relation["subject_phys"]])
        if isinstance(evidence, Mapping) and value in evidence:
            return f"evidence:{evidence[value]}"
        computations = index.get("computations")
        if isinstance(computations, Mapping) and value in computations:
            return f"computation:{computations[value]}"
    return f"id:{value}"


def _map_field(value: Any, index: Mapping[str, Any] | None) -> str:
    if not isinstance(value, str):
        return _digest(["field", value])
    parts = value.split("/")
    if len(parts) >= 4 and parts[0] == "":
        section = parts[1].replace("~1", "/").replace("~0", "~")
        identifier = parts[2].replace("~1", "/").replace("~0", "~")
        tail = "/".join(parts[3:])
        objects = index.get("objects") if isinstance(index, Mapping) else None
        relations = index.get("relations") if isinstance(index, Mapping) else None
        evidence = index.get("evidence") if isinstance(index, Mapping) else None
        computations = index.get("computation_indices") if isinstance(index, Mapping) else None
        if section == "relations" and isinstance(relations, Mapping) and identifier in relations:
            relation = relations[identifier]
            if len(parts) == 4:
                return "claim:" + _digest(
                    ["claim", relation["kind"], relation["subject_phys"], parts[3]]
                )
            return "relation:" + _digest(
                ["relation", relation["kind"], relation["subject_phys"], tail]
            )
        if section == "objects" and isinstance(objects, Mapping) and identifier in objects:
            return f"object:{objects[identifier]['phys']}:{tail}"
        if section == "evidence" and isinstance(evidence, Mapping) and identifier in evidence:
            return f"evidence:{evidence[identifier]}:{tail}"
        if section == "computations" and isinstance(computations, list):
            if identifier.isdigit() and int(identifier) < len(computations):
                return f"computation:{computations[int(identifier)]}:{tail}"
    return f"field:{value}"


def _issue_records(
    issues: Any,
    index: Mapping[str, Any] | None,
) -> dict[str, dict[str, list[str]]]:
    records: dict[str, dict[str, list[str]]] = {}
    if not isinstance(issues, list):
        return records
    for issue in issues:
        if not isinstance(issue, Mapping):
            continue
        if issue.get("severity") != "blocking":
            continue
        code = issue.get("code")
        if not isinstance(code, str) or not code:
            continue
        raw_targets = issue.get("targets")
        raw_fields = issue.get("fields")
        targets: list[Any] = raw_targets if isinstance(raw_targets, list) else []
        fields: list[Any] = raw_fields if isinstance(raw_fields, list) else []
        mapped_targets = sorted({_map_identifier(item, index) for item in targets})
        mapped_fields = sorted({_map_field(item, index) for item in fields})
        claim_keys = sorted({part[len("claim:") :] for part in mapped_fields if part.startswith("claim:")})
        key = _digest(["issue", code, mapped_targets, mapped_fields])
        records[key] = {
            "claims": claim_keys,
            "subjects": mapped_targets,
            "fields": mapped_fields,
        }
        if len(records) >= MAX_ISSUES:
            break
    return records


def _advance_claims(
    state: dict[str, Any],
    supported: Mapping[str, Mapping[str, Any]],
) -> tuple[int, int, bool]:
    claims = state["claims"]
    new_values = 0
    new_refs = 0
    changed = False
    for key in sorted(supported):
        claim = supported[key]
        value_hash = claim.get("value_hash")
        if not isinstance(value_hash, str):
            continue
        raw_refs = claim.get("refs")
        refs = sorted({item for item in raw_refs if isinstance(item, str)}) if isinstance(raw_refs, list) else []
        entry = claims.get(key)
        if not isinstance(entry, dict):
            if len(claims) >= MAX_CLAIMS:
                continue
            entry = {"values": {}, "saturated": False}
            claims[key] = entry
            changed = True
        values = entry.get("values")
        if not isinstance(values, dict):
            values = {}
            entry["values"] = values
        if entry.get("saturated"):
            continue
        existing_refs = values.get(value_hash)
        if isinstance(existing_refs, list):
            known = {item for item in existing_refs if isinstance(item, str)}
            added = sorted(set(refs) - known)
            if added:
                merged = sorted(known | set(refs))[:MAX_REFS_PER_VALUE]
                values[value_hash] = merged
                new_refs += 1
                changed = True
        else:
            if len(values) >= MAX_VALUES_PER_CLAIM:
                entry["saturated"] = True
                changed = True
                continue
            values[value_hash] = refs[:MAX_REFS_PER_VALUE]
            new_values += 1
            changed = True
    return new_values, new_refs, changed


def _advance_issues(
    state: dict[str, Any],
    issues: Any,
    index: Mapping[str, Any] | None,
    supported: Mapping[str, Mapping[str, Any]],
    denominator_ok: bool,
) -> tuple[int, bool]:
    if not denominator_ok:
        return 0, False
    current = _issue_records(issues, index)
    previous = state.get("issues_previous")
    previous_map = previous if isinstance(previous, Mapping) else {}
    pending = state.get("issues_pending")
    pending_map = dict(pending) if isinstance(pending, Mapping) else {}
    cleared_list = state.get("issues_cleared")
    if not isinstance(cleared_list, list):
        cleared_list = []
        state["issues_cleared"] = cleared_list
    already_cleared = {item for item in cleared_list if isinstance(item, str)}
    cleared = 0

    def claim_supported(record: Any) -> bool:
        claims = record.get("claims") if isinstance(record, Mapping) else None
        return isinstance(claims, list) and any(claim in supported for claim in claims)

    disappeared = set(previous_map) - set(current)
    for key in sorted(disappeared):
        if key in already_cleared:
            continue
        record = previous_map.get(key)
        if claim_supported(record):
            if _append_bounded(cleared_list, key, MAX_ISSUES):
                already_cleared.add(key)
                cleared += 1
        elif isinstance(record, Mapping):
            pending_map[key] = record

    for key in sorted(set(pending_map) - set(current)):
        if key in already_cleared:
            pending_map.pop(key, None)
            continue
        record = pending_map.get(key)
        if claim_supported(record):
            if _append_bounded(cleared_list, key, MAX_ISSUES):
                already_cleared.add(key)
                cleared += 1
            pending_map.pop(key, None)

    for key in set(pending_map) & set(current):
        pending_map.pop(key, None)

    state["issues_pending"] = pending_map
    changed = current != previous_map
    state["issues_previous"] = current
    return cleared, changed


def _program_jobs(doc: Mapping[str, Any]) -> int:
    computations = doc.get("computations")
    if not isinstance(computations, list):
        return 0
    count = 0
    for job in computations:
        if isinstance(job, Mapping) and (job.get("source") or "program") == "program":
            count += 1
    return count


def _reserve_for_steps(steps: list[str], program_jobs: int) -> dict[str, int]:
    model_calls = min(6, max(1, len(steps))) if steps else 0
    tool_calls = 0
    if "repair" in steps:
        tool_calls += 2
    if "replay" in steps:
        tool_calls += max(1, program_jobs)
    if "review" in steps:
        tool_calls += 1
    if "submit" in steps:
        tool_calls += 1
    return {"model_calls": model_calls, "tool_calls": min(24, tool_calls)}


def _draft_record(
    doc: Mapping[str, Any],
    facts_digest: str,
    rules: str | None,
    issues: list[Any],
) -> dict[str, Any] | None:
    if _valid_digest(facts_digest) is None:
        return None
    raw_computations = doc.get("computations")
    computations: list[str] = []
    outputs: list[str] = []
    program_jobs = 0
    if isinstance(raw_computations, list):
        for row in raw_computations[:MAX_DRAFT_ITEMS]:
            if not isinstance(row, Mapping):
                continue
            job_id = _safe_token(row.get("id"), 80)
            if job_id is not None:
                computations.append(job_id)
            if (row.get("source") or "program") == "program":
                program_jobs += 1
            raw_outputs = row.get("outputs")
            if isinstance(raw_outputs, list):
                for item in raw_outputs:
                    path = _safe_path(item)
                    if path is not None and path not in outputs:
                        outputs.append(path)
    counts = Counter(
        code for issue in issues
        if isinstance(issue, Mapping) and issue.get("severity") == "blocking"
        and (code := _safe_token(issue.get("code"), 64)) is not None
    )
    blocking_codes = [
        {"code": code, "count": count}
        for code, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:MAX_DRAFT_ITEMS]
    ]
    raw_scripts = doc.get("scripts")
    scripts = []
    if isinstance(raw_scripts, list):
        for item in raw_scripts:
            path = _safe_path(item, python=True)
            if path is not None and path not in scripts:
                scripts.append(path)
    return _normalize_draft({
        "facts_digest": facts_digest,
        "rules": rules,
        "scripts": scripts[:MAX_DRAFT_ITEMS],
        "outputs": outputs[:MAX_DRAFT_ITEMS],
        "computations": computations[:MAX_DRAFT_ITEMS],
        "program_jobs": program_jobs,
        "blocking_codes": blocking_codes,
    })


def _record_invalidation(
    state: dict[str, Any],
    kind: str,
    receipt_id: str,
    facts_digest: str | None,
    reason: str,
) -> bool:
    entry = {
        "kind": kind,
        "id": receipt_id,
        "facts_digest": facts_digest,
        "reason": reason,
    }
    invalidated = state.setdefault("invalidated_receipts", [])
    if entry in invalidated:
        return False
    invalidated.append(entry)
    if len(invalidated) > MAX_INVALIDATED_RECEIPTS:
        del invalidated[:-MAX_INVALIDATED_RECEIPTS]
    return True


def _upsert_receipt(state: dict[str, Any], receipt: dict[str, Any]) -> bool:
    normalized = _normalize_receipt(receipt)
    if normalized is None:
        return False
    receipts = state.setdefault("receipts", [])
    changed = False
    replaced = False
    for index, row in enumerate(receipts):
        if isinstance(row, Mapping) and row.get("kind") == normalized["kind"] and row.get("id") == normalized["id"]:
            if row != normalized:
                receipts[index] = normalized
                changed = True
            replaced = True
            break
    if not replaced:
        receipts.append(normalized)
        changed = True
    if len(receipts) > MAX_RECEIPTS:
        del receipts[:-MAX_RECEIPTS]
        changed = True
    invalidated = state.setdefault("invalidated_receipts", [])
    original = len(invalidated)
    invalidated[:] = [
        row for row in invalidated
        if not (isinstance(row, Mapping) and row.get("kind") == normalized["kind"]
                and row.get("id") == normalized["id"])
    ]
    changed = changed or len(invalidated) != original
    return changed


def _invalidate_receipts(
    state: dict[str, Any],
    *,
    reason: str,
    facts_digest: str | None = None,
    invalidated_ids: set[str] | None = None,
) -> bool:
    kept: list[dict[str, Any]] = []
    changed = False
    for row in state.get("receipts", []):
        if not isinstance(row, dict):
            changed = True
            continue
        remove = facts_digest is not None and row.get("facts_digest") != facts_digest
        row_reason = reason
        if not remove and invalidated_ids is not None:
            if row.get("kind") in {"replay", "review"} and row.get("id") in invalidated_ids:
                remove = True
                row_reason = reason if row.get("kind") == "replay" else "replay_invalidated"
            elif row.get("kind") == "review" and row.get("replay_id") in invalidated_ids:
                remove = True
                row_reason = "replay_invalidated"
        if remove:
            changed |= _record_invalidation(
                state, str(row.get("kind")), str(row.get("id")), row.get("facts_digest"), row_reason
            )
        else:
            kept.append(row)
    state["receipts"] = kept
    return changed


def _invalidate_deliverable(state: dict[str, Any]) -> bool:
    deliverable = state.get("deliverable")
    if not isinstance(deliverable, Mapping) or deliverable.get("accepted") is True:
        return False
    steps = [item for item in deliverable.get("steps", []) if isinstance(item, str)]
    program_jobs = deliverable.get("program_jobs")
    program_jobs = program_jobs if _nonnegative_int(program_jobs) else 0
    if not program_jobs and "replay" not in steps:
        return False
    new_steps = ["repair"] if "repair" in steps else []
    for step in ("replay", "review", "submit"):
        if step not in new_steps:
            new_steps.append(step)
    updated = dict(deliverable)
    updated.update(replay_id=None, review_id=None, steps=new_steps,
                   reserve=_reserve_for_steps(new_steps, program_jobs), accepted=False)
    if updated == deliverable:
        return False
    state["deliverable"] = updated
    return True


def invalidate_facts_evidence(state: dict[str, Any], reason: str, *, clear_draft: bool = False) -> bool:
    changed = False
    for row in state.get("receipts", []):
        if isinstance(row, Mapping):
            changed |= _record_invalidation(
                state, str(row.get("kind")), str(row.get("id")), row.get("facts_digest"), reason
            )
    if state.get("receipts"):
        state["receipts"] = []
        changed = True
    if state.get("deliverable") is not None:
        state["deliverable"] = None
        changed = True
    if clear_draft and state.get("draft") is not None:
        state["draft"] = None
        changed = True
    if changed:
        state["invalidated_receipts"] = state.get("invalidated_receipts", [])[-MAX_INVALIDATED_RECEIPTS:]
    return changed


def observe_scripts(state: dict[str, Any], files: Mapping[str, str]) -> dict[str, Any]:
    """Record a content-free workspace script snapshot and invalidate stale replay evidence."""
    clean: dict[str, str] = {}
    for raw_path, raw_digest in files.items():
        path = _safe_path(raw_path, python=True)
        digest = _valid_digest(raw_digest)
        if path is None or digest is None:
            raise ValueError("Script observations require relative .py paths and sha256 digests")
        clean[path] = digest
    digest = _script_digest(clean)
    previous = state.get("scripts") if isinstance(state.get("scripts"), Mapping) else None
    draft = state.get("draft") if isinstance(state.get("draft"), Mapping) else None
    draft_digest = draft.get("facts_digest") if draft is not None else None
    scripts_changed = previous is not None and previous.get("sha256") != digest
    changed = (
        previous is None
        or scripts_changed
        or previous.get("files") != len(clean)
        or previous.get("draft_digest") != draft_digest
    )
    state["scripts"] = {"sha256": digest, "draft_digest": draft_digest, "files": len(clean)}
    invalidated_ids: set[str] = set()
    for row in list(state.get("receipts", [])):
        if not isinstance(row, dict) or row.get("facts_digest") != draft_digest:
            continue
        if row.get("kind") == "replay" and row.get("rules") == FACT_RULES:
            if row.get("scripts_sha256") is None:
                if scripts_changed:
                    invalidated_ids.add(str(row.get("id")))
                else:
                    row["scripts_sha256"] = digest
                    changed = True
            elif row.get("scripts_sha256") != digest:
                invalidated_ids.add(str(row.get("id")))
    if invalidated_ids:
        changed |= _invalidate_receipts(state, reason="scripts_changed", invalidated_ids=invalidated_ids)
    if scripts_changed and draft is not None \
            and int(draft.get("program_jobs") or 0) > 0:
        changed |= _invalidate_deliverable(state)
    return {"changed": changed, "invalidated": sorted(invalidated_ids)}


def _deliverable(
    state: dict[str, Any],
    *,
    doc: Mapping[str, Any] | None,
    facts_digest: str,
    issues: list[Any],
    checked: set[str],
    replay_id: str,
    review_id: str,
) -> tuple[bool, dict[str, Any] | None]:
    if doc is None or not facts_digest:
        return False, None
    previous = state.get("deliverable")
    previous = dict(previous) if isinstance(previous, Mapping) else {}
    same_digest = previous.get("facts_digest") == facts_digest
    accepted = bool(previous.get("accepted")) if same_digest else False
    stored_replay = str(previous.get("replay_id") or "") if same_digest else ""
    stored_review = str(previous.get("review_id") or "") if same_digest else ""
    if replay_id:
        stored_replay = replay_id
    if review_id:
        stored_review = review_id
    blocking_codes = {
        str(issue.get("code"))
        for issue in issues
        if isinstance(issue, Mapping) and issue.get("severity") == "blocking" and issue.get("code")
    }
    all_codes = {
        str(issue.get("code"))
        for issue in issues
        if isinstance(issue, Mapping) and issue.get("code")
    }
    replay_ready = bool(stored_replay) and not any(
        code.startswith(RULES_PREFIX) for code in all_codes
    )
    review_ready = bool(stored_review) and not blocking_codes
    program_jobs = _program_jobs(doc)
    repair_needed = bool(blocking_codes - {"REPLAY_REQUIRED"})
    replay_needed = (program_jobs > 0 and not replay_ready) or any(
        code.startswith(RULES_PREFIX) for code in all_codes
    )
    review_needed = not review_ready
    submit_needed = not accepted
    steps: list[str] = []
    if repair_needed:
        steps.append("repair")
    if replay_needed:
        steps.append("replay")
    if review_needed:
        steps.append("review")
    if submit_needed:
        steps.append("submit")
    deliverable = {
        "facts_digest": facts_digest,
        "steps": steps,
        "blocking": len(blocking_codes),
        "program_jobs": program_jobs,
        "replay_id": stored_replay or None,
        "review_id": stored_review or None,
        "accepted": accepted,
        "reserve": _reserve_for_steps(steps, program_jobs),
    }
    changed = deliverable != previous
    state["deliverable"] = deliverable
    return changed, deliverable


def _record_view(state: dict[str, Any], payload: Mapping[str, Any]) -> tuple[dict[str, Any] | None, bool]:
    if payload.get("can_cite") is not True or payload.get("overlay") is True:
        return None, False
    if payload.get("kind") == "overlay" or "text_cluster_bbox" in payload:
        return None, False
    for key in ("scale", "effective_scale"):
        if key in payload:
            scale = payload[key]
            if not _finite_number(scale) or float(scale) < 1.0:
                return None, False
    unit_id = payload.get("unit_id")
    source_id = payload.get("source_id")
    if not isinstance(unit_id, str) or not unit_id:
        return None, False
    if not isinstance(source_id, str) or not source_id:
        source_id = ""
    crop = _bbox(payload.get("bbox"))
    unit_box = _bbox(payload.get("unit_bbox"))
    if crop is None or unit_box is None:
        return None, False
    ux0, uy0, ux1, uy1 = unit_box
    x0, y0, x1, y1 = crop
    if x0 < ux0 - 1e-3 or y0 < uy0 - 1e-3 or x1 > ux1 + 1e-3 or y1 > uy1 + 1e-3:
        return None, False
    width = ux1 - ux0
    height = uy1 - uy0
    if width <= 0 or height <= 0:
        return None, False
    c0 = max(0, min(GRID - 1, int(math.floor((x0 - ux0) / width * GRID))))
    c1 = max(c0 + 1, min(GRID, int(math.ceil((x1 - ux0) / width * GRID))))
    r0 = max(0, min(GRID - 1, int(math.floor((y0 - uy0) / height * GRID))))
    r1 = max(r0 + 1, min(GRID, int(math.ceil((y1 - uy0) / height * GRID))))
    unit_key = f"{source_id}:{unit_id}"
    coverage = state["coverage"]
    unit = coverage.get(unit_key)
    if not isinstance(unit, dict):
        if len(coverage) >= MAX_COVERAGE_UNITS:
            return None, False
        unit = {"rows": {}, "pending": 0, "events": 0}
        coverage[unit_key] = unit
    rows = unit.get("rows")
    if not isinstance(rows, dict):
        rows = {}
        unit["rows"] = rows
    new_cells = 0
    for row_index in range(r0, r1):
        row_key = str(row_index)
        raw_intervals = rows.get(row_key)
        intervals = [list(item) for item in raw_intervals] if isinstance(raw_intervals, list) else []
        overlap = 0
        for start, end in intervals:
            if not isinstance(start, int) or not isinstance(end, int):
                continue
            left = max(c0, start)
            right = min(c1, end)
            if right > left:
                overlap += right - left
        added = (c1 - c0) - overlap
        if added <= 0:
            continue
        new_cells += added
        intervals.append([c0, c1])
        intervals.sort()
        merged: list[list[int]] = []
        for start, end in intervals:
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([int(start), int(end)])
        rows[row_key] = merged
    if new_cells <= 0:
        return None, False
    pending = int(unit.get("pending", 0)) + new_cells
    events_count = int(unit.get("events", 0))
    emit = events_count == 0 or pending >= COVERAGE_EVENT_CELLS
    if emit:
        events_count += 1
        pending = 0
    unit["pending"] = pending
    unit["events"] = events_count
    covered = sum(
        end - start
        for intervals in rows.values()
        if isinstance(intervals, list)
        for start, end in intervals
        if isinstance(start, int) and isinstance(end, int)
    )
    event = None
    if emit:
        event = {
            "event": "verified_progress",
            "kind": "coverage",
            "unit_id": unit_id,
            "source_id": source_id,
            "covered_fraction": round(covered / CELLS, 4),
        }
    return event, True


def _supported_snapshot(supported: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    snapshot: dict[str, dict[str, Any]] = {}
    for key, claim in supported.items():
        value_hash = claim.get("value_hash")
        if not isinstance(key, str) or not isinstance(value_hash, str) or not value_hash:
            continue
        snapshot[key] = {
            "value_hash": value_hash,
            "kind": claim.get("kind") if isinstance(claim.get("kind"), str) else None,
            "field": claim.get("field") if isinstance(claim.get("field"), str) else None,
        }
    return snapshot


def _support_changes(
    previous: Mapping[str, Mapping[str, Any]],
    current: Mapping[str, Mapping[str, Any]],
    *,
    station: bool,
) -> tuple[list[dict[str, Any]], int, int]:
    changed: Counter[str] = Counter()
    eliminated = 0
    for key, claim in current.items():
        old = previous.get(key)
        kind = claim.get("kind") if isinstance(claim.get("kind"), str) else None
        field = claim.get("field") if isinstance(claim.get("field"), str) else None
        if old is not None and old.get("value_hash") == claim.get("value_hash"):
            continue
        if old is not None:
            kind = kind or (old.get("kind") if isinstance(old.get("kind"), str) else None)
            field = field or (old.get("field") if isinstance(old.get("field"), str) else None)
            eliminated += 1
        label = ".".join(item for item in (kind, field) if item) or "supported"
        changed[label] += 1
    dropped = sum(1 for key in previous if key not in current) if station else 0
    changed_fields = [
        {"field": field, "count": count}
        for field, count in sorted(changed.items())
    ]
    return changed_fields, eliminated, dropped


def _remaining_summary(issues: list[Any]) -> dict[str, Any]:
    counts: Counter[str] = Counter()
    blocking = 0
    unresolved = 0
    for issue in issues:
        if not isinstance(issue, Mapping):
            continue
        severity = issue.get("severity")
        if severity == "blocking":
            blocking += 1
        elif severity == "unresolved":
            unresolved += 1
        else:
            continue
        code = issue.get("code")
        if isinstance(code, str) and code:
            counts[code] += 1
    return {
        "blocking": blocking,
        "unresolved": unresolved,
        "by_code": [
            {"code": code, "count": count}
            for code, count in sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:32]
        ],
    }


def _payload_digest(raw: Any, facts_digest: str, issues: list[Any], verification: Mapping[str, Any]) -> str:
    if _valid_digest(facts_digest) is not None:
        return facts_digest
    if isinstance(raw, (bytes, bytearray)):
        return sha256(bytes(raw)).hexdigest()
    if isinstance(raw, str):
        return sha256(raw.encode("utf-8")).hexdigest()
    return _digest({"issues": issues, "verification": verification})


def advance_fact_progress(state: dict[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
    """Consume a Worker-owned drawing_facts result without trusting Agent claims."""
    events: list[dict[str, Any]] = []
    changed = False
    if not isinstance(payload, Mapping) or payload.get("error"):
        return {"events": events, "changed": False, "deliverable": state.get("deliverable")}
    action = payload.get("action")
    if not isinstance(action, str):
        return {"events": events, "changed": False, "deliverable": state.get("deliverable")}
    if action == "view":
        event, view_changed = _record_view(state, payload)
        if event:
            events.append(event)
        changed = view_changed
        return {"events": events, "changed": changed, "deliverable": state.get("deliverable")}
    if action == "coverage":
        report = {
            "complete": payload.get("complete") is True,
            "missing_units": payload.get("missing_units") if _nonnegative_int(payload.get("missing_units")) else 0,
            "view_count": payload.get("view_count") if _nonnegative_int(payload.get("view_count")) else 0,
            "coverage_id": payload.get("coverage_id") if isinstance(payload.get("coverage_id"), str) else None,
        }
        if state.get("coverage_report") != report:
            state["coverage_report"] = report
            changed = True
        return {"events": events, "changed": changed, "deliverable": state.get("deliverable")}
    if action == "submit":
        accepted = isinstance(payload.get("accepted"), str) and bool(payload["accepted"])
        if accepted:
            draft = state.get("draft") if isinstance(state.get("draft"), Mapping) else None
            version = _safe_token(payload["accepted"], 128)
            if draft is not None and version is not None:
                changed |= _upsert_receipt(state, {
                    "kind": "accepted",
                    "id": version,
                    "facts_digest": draft.get("facts_digest"),
                    "rules": FACT_RULES,
                    "scripts_sha256": None,
                    "replay_id": None,
                })
            current = state.get("deliverable")
            if isinstance(current, dict):
                updated = dict(current)
                updated.update(accepted=True, steps=[], reserve={"model_calls": 0, "tool_calls": 0})
                if updated != current:
                    state["deliverable"] = updated
                    changed = True
                    events.append({"event": "delivery_accepted"})
            else:
                deliverable: dict[str, Any] = {
                    "facts_digest": None,
                    "steps": [],
                    "blocking": 0,
                    "program_jobs": 0,
                    "replay_id": None,
                    "review_id": None,
                    "accepted": True,
                    "reserve": {"model_calls": 0, "tool_calls": 0},
                }
                state["deliverable"] = deliverable
                changed = True
                events.append({"event": "delivery_accepted"})
        return {"events": events, "changed": changed, "deliverable": state.get("deliverable")}
    if action not in ("validate", "replay", "review"):
        return {"events": events, "changed": False, "deliverable": state.get("deliverable")}

    receipt = payload.get("receipt") if isinstance(payload.get("receipt"), Mapping) else {}

    def field(name: str) -> Any:
        value = payload.get(name)
        if value is None and isinstance(receipt, Mapping):
            value = receipt.get(name)
        return value

    raw = payload.get("raw")
    doc = _parse_raw(raw)
    index = _build_index(doc) if doc is not None else None
    checked_raw = field("checked")
    checked = {item for item in checked_raw if isinstance(item, str)} if isinstance(checked_raw, list) else set()
    issues_raw = field("issues")
    issues = list(issues_raw) if isinstance(issues_raw, list) else []
    requirements = field("requirements") if isinstance(field("requirements"), Mapping) else {}
    verification = field("verification") if isinstance(field("verification"), Mapping) else {}
    facts_digest = field("facts_digest") if isinstance(field("facts_digest"), str) else ""
    replay_id = field("replay_id") if isinstance(field("replay_id"), str) else ""
    review_id = field("review_id") if isinstance(field("review_id"), str) else ""
    rules = _safe_rule(field("rules"))
    all_codes = {
        str(issue.get("code"))
        for issue in issues
        if isinstance(issue, Mapping) and issue.get("code")
    }
    blocking = [
        issue
        for issue in issues
        if isinstance(issue, Mapping) and issue.get("severity") == "blocking"
    ]
    scope_key = _scope_key(field("scope"), field("focus"), index)
    station = scope_key == "station"
    valid_parse = doc is not None and "INVALID_FACTS" not in all_codes
    report_fingerprint = failure_fingerprint(payload)
    report_digest = _payload_digest(raw, facts_digest, issues, verification)
    checks = state.get("check_fingerprints")
    checks = dict(checks) if isinstance(checks, Mapping) else {}
    check_key = _digest(["fact-check", action, rules, scope_key, payload.get("fragment") is True])
    previous_check = checks.get(check_key) if isinstance(checks.get(check_key), Mapping) else None
    duplicate = bool(
        previous_check
        and previous_check.get("digest") == report_digest
        and previous_check.get("fingerprint") == report_fingerprint
    )
    new_competing_evidence = bool(
        previous_check
        and previous_check.get("digest") == report_digest
        and previous_check.get("fingerprint") != report_fingerprint
    )
    failure_changed = bool(previous_check and previous_check.get("fingerprint") != report_fingerprint)
    checks[check_key] = {"digest": report_digest, "fingerprint": report_fingerprint}
    state["check_fingerprints"] = dict(list(checks.items())[-MAX_CHECK_STATES:])
    last_check = {
        "action": action,
        "digest": report_digest,
        "failure_fingerprint": report_fingerprint,
        "duplicate": duplicate,
        "new_competing_evidence": new_competing_evidence,
    }
    state["last_check"] = last_check
    if valid_parse and doc is not None:
        draft = _draft_record(doc, facts_digest, rules, issues)
        previous_draft = state.get("draft") if isinstance(state.get("draft"), Mapping) else None
        if draft is not None and draft != previous_draft:
            if previous_draft is None or previous_draft.get("facts_digest") != draft["facts_digest"]:
                changed |= _invalidate_receipts(state, reason="facts_changed", facts_digest=draft["facts_digest"])
                if state.get("deliverable") is not None:
                    state["deliverable"] = None
                    changed = True
            state["draft"] = draft
            changed = True
    if valid_parse and _add_milestone(state, "parse", scope_key):
        changed = True
        events.append({
            "event": "verified_progress",
            "kind": "milestone",
            "milestone": "parse",
            "scope": _public_scope(scope_key),
        })
    if valid_parse and "electrical" in checked and _add_milestone(state, "electrical", scope_key):
        changed = True
        events.append({
            "event": "verified_progress",
            "kind": "milestone",
            "milestone": "electrical",
            "scope": _public_scope(scope_key),
        })
    replay_stage = "replay" in checked and not any(code.startswith(RULES_PREFIX) for code in all_codes)
    if valid_parse and replay_stage and _add_milestone(state, "replay", scope_key):
        changed = True
        events.append({
            "event": "verified_progress",
            "kind": "milestone",
            "milestone": "replay",
            "scope": _public_scope(scope_key),
        })

    denominator_ok = True
    if station:
        total = requirements.get("total")
        if _nonnegative_int(total):
            best = state["scope_best_total"].get("station", 0)
            if not _nonnegative_int(best):
                best = 0
            denominator_ok = total >= best
            if total > best:
                state["scope_best_total"]["station"] = total
                changed = True

    supported = _support_claims(index, verification)
    previous_supported_raw = state.get("last_supported")
    previous_supported: Mapping[str, Mapping[str, Any]] = (
        previous_supported_raw if isinstance(previous_supported_raw, Mapping) else {}
    )
    current_supported = _supported_snapshot(supported)
    changed_fields: list[dict[str, Any]] = []
    eliminated_candidates = 0
    dropped_supported = 0
    if valid_parse and denominator_ok:
        changed_fields, eliminated_candidates, dropped_supported = _support_changes(
            previous_supported, current_supported, station=station
        )
    new_values = 0
    new_refs = 0
    claims_changed = False
    if denominator_ok:
        new_values, new_refs, claims_changed = _advance_claims(state, supported)
        changed = changed or claims_changed
    cleared = 0
    if station and index is not None:
        cleared, issues_changed = _advance_issues(state, issues, index, supported, denominator_ok)
        changed = changed or issues_changed
    if denominator_ok and (new_values or new_refs or cleared):
        changed = True
        events.append({
            "event": "verified_progress",
            "kind": "fact_evidence",
            "scope": _public_scope(scope_key),
            "new_supported": new_values,
            "new_evidence": new_refs,
            "cleared_issues": cleared,
        })

    if valid_parse and denominator_ok:
        if station:
            state["last_supported"] = current_supported
        else:
            merged = dict(previous_supported)
            merged.update(current_supported)
            state["last_supported"] = merged
    remaining = _remaining_summary(issues)
    meaningful = bool(
        denominator_ok
        and not duplicate
        and (new_values or new_refs or cleared or eliminated_candidates)
    )
    state["last_experiment"] = {
        "action": action,
        "digest": report_digest,
        "failure_fingerprint": report_fingerprint,
        "changed_fields": changed_fields,
        "new_supported": new_values,
        "new_evidence": new_refs,
        "eliminated_candidates": eliminated_candidates,
        "dropped_supported": dropped_supported,
        "cleared_issues": cleared,
        "meaningful": meaningful,
        "duplicate": duplicate,
        "new_competing_evidence": new_competing_evidence,
        "remaining": remaining,
    }
    if duplicate:
        events.append({
            "event": "duplicate_fact_check",
            "action": action,
            "failure_fingerprint": report_fingerprint,
        })
    elif failure_changed:
        events.append({
            "event": "fact_check_changed",
            "action": action,
            "failure_fingerprint": report_fingerprint,
            "new_competing_evidence": new_competing_evidence,
        })

    semantic = _semantic_digest(index, facts_digest or "unknown")
    if station and replay_id and replay_stage and not blocking:
        if _append_bounded(state["replay_awards"], semantic, MAX_MILESTONES):
            changed = True
            events.append({
                "event": "verified_progress",
                "kind": "replay_passed",
                "scope": "station",
            })
    if station and review_id and not blocking:
        if _append_bounded(state["review_awards"], semantic, MAX_MILESTONES):
            changed = True
            events.append({
                "event": "verified_progress",
                "kind": "review_passed",
                "scope": "station",
            })

    current_draft = state.get("draft") if isinstance(state.get("draft"), Mapping) else None
    current_digest = current_draft.get("facts_digest") if current_draft is not None else None
    program_jobs = current_draft.get("program_jobs", 0) if current_draft is not None else 0
    observed_scripts = state.get("scripts") if isinstance(state.get("scripts"), Mapping) else None
    observed_sha = (
        observed_scripts.get("sha256")
        if observed_scripts is not None and observed_scripts.get("draft_digest") == current_digest
        else None
    )
    if action == "replay" and (safe_replay := _valid_digest(replay_id)) is not None:
        if rules != FACT_RULES:
            changed |= _record_invalidation(state, "replay", safe_replay, current_digest, "rules_changed")
        elif valid_parse and current_digest == facts_digest and replay_stage and not blocking:
            existing = next((row for row in state["receipts"] if row["kind"] == "replay"
                             and row["id"] == safe_replay), None)
            changed |= _upsert_receipt(state, {
                "kind": "replay",
                "id": safe_replay,
                "facts_digest": current_digest,
                "rules": FACT_RULES,
                "scripts_sha256": (existing.get("scripts_sha256") if existing is not None else observed_sha),
                "replay_id": None,
            })
    if action == "review" and (safe_review := _valid_digest(review_id)) is not None:
        if rules != FACT_RULES:
            changed |= _record_invalidation(state, "review", safe_review, current_digest, "rules_changed")
        elif station and valid_parse and current_digest == facts_digest and not blocking:
            safe_replay = _valid_digest(replay_id) if replay_id else None
            replay_receipt = next((
                row for row in state["receipts"]
                if row["kind"] == "replay" and row["id"] == safe_replay
                and row["facts_digest"] == current_digest and row["rules"] == FACT_RULES
            ), None)
            review_bound = (
                (program_jobs == 0 and (safe_replay is None or replay_receipt is not None))
                or (program_jobs > 0 and replay_receipt is not None)
            )
            if review_bound:
                scripts_sha = replay_receipt.get("scripts_sha256") if replay_receipt is not None else None
                changed |= _upsert_receipt(state, {
                    "kind": "review",
                    "id": safe_review,
                    "facts_digest": current_digest,
                    "rules": FACT_RULES,
                    "scripts_sha256": scripts_sha,
                    "replay_id": safe_replay,
                })
                latest = {
                    "review_id": safe_review,
                    "facts_digest": current_digest,
                    "replay_id": safe_replay,
                    "rules": FACT_RULES,
                }
                if state.get("latest_reviewed") != latest:
                    state["latest_reviewed"] = latest
                    changed = True

    if station and doc is not None:
        deliverable_changed, _ = _deliverable(
            state,
            doc=doc,
            facts_digest=facts_digest,
            issues=issues,
            checked=checked,
            replay_id=replay_id if replay_stage and not any(
                code.startswith(RULES_PREFIX) for code in all_codes
            ) else "",
            review_id=review_id if not blocking else "",
        )
        changed = changed or deliverable_changed

    return {"events": events, "changed": changed, "deliverable": state.get("deliverable")}
