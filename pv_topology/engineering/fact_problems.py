"""Derived engineering problem groups over an existing validation report.

This module is read-only.  It never changes validation decisions, issue numbers or
supported fields.  Groups are merged only through an explicit dependency drawn
from the fact document or the issue locator, and every original issue remains
available in the returned report for Python callers and exported files.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import asdict, dataclass, is_dataclass
from hashlib import sha256
import json
import math
from typing import Any


MAX_GROUP_VIEWS = 24
MAX_GROUP_ACTIONS = 32
MAX_PENDING_GAPS = 16
MAX_GROUP_FIELDS = 24
MAX_FEEDBACK_BYTES = 6000

PROOF_CODES = frozenset({
    "COMPUTED_WITHOUT_PROOF", "ENGINE_PROOF_BINDING", "ENGINE_PROOF_CORRUPTED",
    "ENGINE_PROOF_FIELDS", "ENGINE_PROOF_MISMATCH", "ENGINE_PROOF_REQUIRED",
    "ENGINE_PROOF_STALE", "ENGINE_PROOF_TARGET", "ENGINE_PROOF_UNKNOWN",
    "INVALID_COMPUTATION", "INVALID_SCRIPT_SELECTION", "REPLAY_BINDING",
    "REPLAY_FIELDS", "REPLAY_LOCATION_REQUIRED", "REPLAY_MISMATCH",
    "REPLAY_REQUIRED", "REPLAY_TARGET",
})

ACCESS_CODES = frozenset({
    "ACCESS_COUNT_CONFLICT", "ACCESS_ORDER_UNRESOLVED", "ACCESS_SCOPE_CONFLICT",
    "ACCESS_SOURCE_CONFLICT", "ACCESS_SURVEY_CONFLICT", "ACCESS_VALUE_CONFLICT",
    "ACCESS_VALUE_UNRESOLVED", "MISSING_CONNECTION_ORDER",
})

SERIES_CODES = frozenset({
    "DUPLICATE_MEMBER", "INVALID_MEMBER", "INVALID_SERIES_ORDER",
    "INVALID_SERIES_SEGMENTS", "MODULE_COUNT_MISMATCH", "MODULE_MULTIPLE_MEMBERSHIP",
    "MODULE_OUTLINE_UNRESOLVED", "SERIES_DIRECTION_REQUIRED", "SERIES_EDGE_CONFLICT",
    "SERIES_EDGE_EVIDENCE", "SERIES_EDGE_MISMATCH", "SERIES_MEMBERSHIP_EVIDENCE",
    "SERIES_OWNER_CONFLICT", "SERIES_OWNER_UNRESOLVED",
})

ACCESS_DIRECT = frozenset({
    "ACCESS_SCOPE_CONFLICT", "ACCESS_SOURCE_CONFLICT", "ACCESS_SURVEY_CONFLICT",
})
ACCESS_COLLATERAL = frozenset({
    "ACCESS_COUNT_CONFLICT", "ACCESS_ORDER_UNRESOLVED", "ACCESS_VALUE_CONFLICT",
    "ACCESS_VALUE_UNRESOLVED", "MISSING_CONNECTION_ORDER",
})
SERIES_DIRECT = frozenset({
    "DUPLICATE_MEMBER", "INVALID_MEMBER", "MODULE_COUNT_MISMATCH",
    "MODULE_MULTIPLE_MEMBERSHIP", "MODULE_OUTLINE_UNRESOLVED",
    "SERIES_MEMBERSHIP_EVIDENCE", "SERIES_OWNER_CONFLICT", "SERIES_OWNER_UNRESOLVED",
})
SERIES_COLLATERAL = frozenset({
    "INVALID_SERIES_ORDER", "INVALID_SERIES_SEGMENTS", "SERIES_DIRECTION_REQUIRED",
    "SERIES_EDGE_CONFLICT", "SERIES_EDGE_EVIDENCE", "SERIES_EDGE_MISMATCH",
})
SOURCE_CODES = frozenset({
    "DUPLICATE_SOURCE_CONFLICT", "EMPTY_EXTRACTION", "GAP_COVERAGE_INCOMPLETE",
    "IGNORED_SOURCE", "INVALID_DUPLICATE", "MISSING_SOURCE_STRING", "MISSING_SURVEY",
    "SURVEY_SOURCE_MISMATCH", "WIRING_SOURCE_CONFLICT",
})
PAGE_COVERAGE_CODES = frozenset({
    "EVIDENCE_NOT_VIEWED", "INCOMPLETE_PAGE_VIEW", "INDEPENDENT_COUNT_COVERAGE",
})


def _digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        default=str,
    ).encode("utf-8")
    return sha256(encoded).hexdigest()


def _report_mapping(report: Any) -> dict[str, Any]:
    if isinstance(report, Mapping):
        return dict(report)
    if is_dataclass(report) and not isinstance(report, type):
        return asdict(report)
    raise TypeError("problem_report expects a mapping or validation dataclass")


def _document_mapping(doc: Any) -> dict[str, Any] | None:
    if isinstance(doc, Mapping):
        return dict(doc)
    if isinstance(doc, (bytes, bytearray)):
        try:
            decoded = json.loads(bytes(doc).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            return None
        return decoded if isinstance(decoded, dict) else None
    if isinstance(doc, str):
        try:
            decoded = json.loads(doc)
        except json.JSONDecodeError:
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


@dataclass
class _DocumentIndex:
    objects: dict[str, dict[str, Any]]
    relations: dict[str, dict[str, Any]]
    relation_order: list[dict[str, Any]]
    evidence: dict[str, dict[str, Any]]
    computations: list[dict[str, Any]]
    computation_by_id: dict[str, dict[str, Any]]
    units: set[str]
    strings_by_code: dict[str, list[str]]
    inverters_by_code: dict[str, list[str]]


def _string_values(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _object_code(row: Mapping[str, Any]) -> str:
    for key in ("original_code", "inferred_code", "name"):
        value = row.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _index_document(doc: Mapping[str, Any] | None) -> _DocumentIndex:
    if doc is None:
        return _DocumentIndex({}, {}, [], {}, [], {}, set(), {}, {})
    raw_objects = doc.get("objects")
    objects: dict[str, dict[str, Any]] = {}
    strings_by_code: dict[str, list[str]] = defaultdict(list)
    inverters_by_code: dict[str, list[str]] = defaultdict(list)
    for row in raw_objects if isinstance(raw_objects, list) else []:
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            continue
        oid = row["id"]
        kind = row.get("kind") if isinstance(row.get("kind"), str) else ""
        code = _object_code(row)
        objects[oid] = {
            "id": oid,
            "kind": kind,
            "code": code,
            "refs": _string_values(row.get("refs")),
        }
        if kind == "string" and code:
            strings_by_code[code.upper()].append(oid)
        if kind == "inverter" and code:
            inverters_by_code[code.upper()].append(oid)

    raw_evidence = doc.get("evidence")
    evidence: dict[str, dict[str, Any]] = {}
    for row in raw_evidence if isinstance(raw_evidence, list) else []:
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            continue
        evidence[row["id"]] = dict(row)

    raw_relations = doc.get("relations")
    relations: dict[str, dict[str, Any]] = {}
    relation_order: list[dict[str, Any]] = []
    for row in raw_relations if isinstance(raw_relations, list) else []:
        if not isinstance(row, Mapping):
            continue
        relation_order.append(dict(row))
        if isinstance(row.get("id"), str):
            relations[row["id"]] = dict(row)

    raw_computations = doc.get("computations")
    computations = [dict(row) for row in (raw_computations if isinstance(raw_computations, list) else [])
                    if isinstance(row, Mapping)]
    computation_by_id = {
        row["id"]: row for row in computations
        if isinstance(row.get("id"), str)
    }

    units: set[str] = set()
    raw_survey = doc.get("survey")
    for row in raw_survey if isinstance(raw_survey, list) else []:
        if isinstance(row, Mapping) and isinstance(row.get("unit_id"), str):
            units.add(row["unit_id"])
    for row in evidence.values():
        if isinstance(row.get("unit_id"), str):
            units.add(row["unit_id"])

    return _DocumentIndex(
        objects=objects,
        relations=relations,
        relation_order=relation_order,
        evidence=evidence,
        computations=computations,
        computation_by_id=computation_by_id,
        units=units,
        strings_by_code=strings_by_code,
        inverters_by_code=inverters_by_code,
    )


def _normalized_issues(report: Mapping[str, Any]) -> list[dict[str, Any]]:
    raw = report.get("issues")
    if not isinstance(raw, list):
        return []
    issues: list[dict[str, Any]] = []
    for index, item in enumerate(raw):
        if not isinstance(item, Mapping):
            continue
        issue = deepcopy(dict(item))
        if not isinstance(issue.get("issue_id"), str) or not issue["issue_id"]:
            issue["issue_id"] = f"issue-{_digest(['missing-id', index, issue])[:24]}"
        issues.append(issue)
    return issues


def _unescape_pointer(part: str) -> str:
    return part.replace("~1", "/").replace("~0", "~")


def _issue_fields(issue: Mapping[str, Any]) -> list[str]:
    fields: list[str] = []
    for key in ("fields", "pointers"):
        raw = issue.get(key)
        if isinstance(raw, list):
            fields.extend(item for item in raw if isinstance(item, str) and item.startswith("/"))
    identity = issue.get("identity")
    if isinstance(identity, str) and identity.startswith("/"):
        fields.append(identity)
    return list(dict.fromkeys(fields))


def _pointer_section(pointer: str) -> tuple[str, str, str] | None:
    parts = pointer.split("/")[1:]
    if len(parts) < 2 or not parts[0] or not parts[1]:
        return None
    return _unescape_pointer(parts[0]), _unescape_pointer(parts[1]), "/".join(parts[2:])


def _field_relations(fields: Sequence[str], index: _DocumentIndex) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for pointer in fields:
        decoded = _pointer_section(pointer)
        if decoded is None or decoded[0] != "relations":
            continue
        token = decoded[1]
        row = index.relations.get(token)
        if row is None and token.isdigit() and int(token) < len(index.relation_order):
            row = index.relation_order[int(token)]
        if row is None:
            continue
        rid = row.get("id")
        key = rid if isinstance(rid, str) else _digest(row)
        if key not in seen:
            seen.add(key)
            rows.append(row)
    return rows


def _issue_targets(issue: Mapping[str, Any]) -> list[str]:
    raw = issue.get("targets")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, str) and item]


def _issue_locations(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
    locations: list[dict[str, Any]] = []
    raw = issue.get("locations")
    for row in raw if isinstance(raw, list) else []:
        if not isinstance(row, Mapping) or not isinstance(row.get("unit_id"), str):
            continue
        bbox = _valid_bbox(row.get("bbox"))
        if bbox is None:
            continue
        locations.append({"unit_id": row["unit_id"], "bbox": bbox})
    return locations


def _valid_bbox(value: Any) -> list[float] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) or not math.isfinite(float(item))
           for item in value):
        return None
    x0, y0, x1, y1 = (float(item) for item in value)
    if x1 <= x0 or y1 <= y0:
        return None
    return [x0, y0, x1, y1]


def _issue_units(issue: Mapping[str, Any], index: _DocumentIndex) -> list[str]:
    units = {row["unit_id"] for row in _issue_locations(issue)}
    for ref in _string_values(issue.get("refs")):
        row = index.evidence.get(ref)
        if row is not None and isinstance(row.get("unit_id"), str):
            units.add(row["unit_id"])
    units.update(target for target in _issue_targets(issue) if target in index.units)
    return sorted(units)


def _unique_object(value: str, index: _DocumentIndex, kind: str | None = None) -> str | None:
    row = index.objects.get(value)
    if row is not None and (kind is None or row.get("kind") == kind):
        return value
    code = value.strip().upper()
    if kind == "string":
        matches = index.strings_by_code.get(code, [])
    elif kind == "inverter":
        matches = index.inverters_by_code.get(code, [])
    else:
        matches = [oid for oid, item in index.objects.items()
                   if item.get("kind") == kind and str(item.get("code", "")).upper() == code]
    return matches[0] if len(matches) == 1 else None


def _string_subjects(issue: Mapping[str, Any], relations: Sequence[Mapping[str, Any]],
                     index: _DocumentIndex) -> list[str]:
    subjects: set[str] = set()
    for row in relations:
        subject = row.get("subject")
        if isinstance(subject, str) and index.objects.get(subject, {}).get("kind") == "string":
            subjects.add(subject)
    for target in _issue_targets(issue):
        if index.objects.get(target, {}).get("kind") == "string":
            subjects.add(target)
        else:
            resolved = _unique_object(target, index, kind="string")
            if resolved is not None:
                subjects.add(resolved)
    return sorted(subjects)


def _connection_inverter(subjects: Sequence[str], relations: Sequence[Mapping[str, Any]],
                         issue: Mapping[str, Any], index: _DocumentIndex) -> str | None:
    values: set[str] = set()
    for row in relations:
        if row.get("kind") != "string_connections":
            continue
        judgment = row.get("inverter")
        if isinstance(judgment, Mapping) and judgment.get("value") is not None:
            values.add(str(judgment["value"]))
    for subject in subjects:
        for row in index.relations.values():
            if row.get("kind") != "string_connections" or row.get("subject") != subject:
                continue
            judgment = row.get("inverter")
            if isinstance(judgment, Mapping) and judgment.get("value") is not None:
                values.add(str(judgment["value"]))
    for target in _issue_targets(issue):
        if index.objects.get(target, {}).get("kind") == "inverter":
            values.add(target)
    resolved = {
        oid for value in values
        if (oid := _unique_object(value, index, kind="inverter")) is not None
    }
    return next(iter(resolved)) if len(resolved) == 1 else None


def _access_dependency(issue: Mapping[str, Any], index: _DocumentIndex,
                       relations: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    subjects = _string_subjects(issue, relations, index)
    inverter = _connection_inverter(subjects, relations, issue, index)
    units = _issue_units(issue, index)
    if inverter is not None and (units or subjects):
        identity: list[Any] = ["inverter", inverter]
        if units:
            identity.append(["units", list(units)])
        if not units:
            refs = sorted(set(_string_values(issue.get("refs"))))
            identity.append(["refs", refs] if refs else ["subjects", subjects])
        return {
            "kind": "access_source",
            "identity": identity,
            "subjects": subjects,
            "units": units,
            "relations": [str(row.get("id")) for row in relations if isinstance(row.get("id"), str)],
        }
    return None


def _proof_dependency(issue: Mapping[str, Any], fields: Sequence[str],
                      index: _DocumentIndex) -> dict[str, Any] | None:
    code = str(issue.get("code") or "")
    targets = _issue_targets(issue)
    if code.startswith("ENGINE_PROOF_") and any(target.strip().lower() == "engine" for target in targets):
        return {"kind": "proof", "identity": ["engine"]}
    for pointer in fields:
        decoded = _pointer_section(pointer)
        if decoded is None or decoded[0] != "computations":
            continue
        token = decoded[1]
        job = index.computation_by_id.get(token)
        if job is None and token.isdigit() and int(token) < len(index.computations):
            job = index.computations[int(token)]
        if job is not None and isinstance(job.get("id"), str):
            return {"kind": "proof", "identity": ["computation", job["id"]], "computation": job["id"]}
    for target in targets:
        if target in index.computation_by_id:
            return {"kind": "proof", "identity": ["computation", target], "computation": target}
    if code in {"REPLAY_BINDING", "REPLAY_REQUIRED", "ENGINE_PROOF_REQUIRED"}:
        return {"kind": "proof", "identity": ["station", code]}
    if code == "COMPUTED_WITHOUT_PROOF" and fields:
        return {"kind": "proof", "identity": ["field", fields[0]]}
    return None


def _page_dependency(issue: Mapping[str, Any]) -> dict[str, Any] | None:
    units = sorted({row["unit_id"] for row in _issue_locations(issue)})
    if not units:
        return None
    return {
        "kind": "page_coverage",
        "identity": ["unit", units[0]] if len(units) == 1 else ["units", units],
        "subjects": [],
        "units": units,
        "relations": [],
    }


def _dependencies(issue: Mapping[str, Any], index: _DocumentIndex) -> dict[str, Any]:
    code = str(issue.get("code") or "UNKNOWN")
    fields = _issue_fields(issue)
    relations = _field_relations(fields, index)
    targets = _issue_targets(issue)
    subjects = _string_subjects(issue, relations, index)
    units = _issue_units(issue, index)

    if code in PAGE_COVERAGE_CODES:
        page = _page_dependency(issue)
        if page is not None:
            return page

    if code in PROOF_CODES:
        proof = _proof_dependency(issue, fields, index)
        if proof is not None:
            proof.update(subjects=subjects, units=units,
                         relations=[str(row.get("id")) for row in relations if isinstance(row.get("id"), str)])
            return proof

    if code == "ACCESS_SURVEY_CONFLICT":
        return {"kind": "access_survey", "identity": ["global"], "subjects": subjects, "units": units,
                "relations": []}

    if code in ACCESS_CODES or any(row.get("kind") == "string_connections" for row in relations):
        access = _access_dependency(issue, index, relations)
        if access is not None:
            return access

    module_targets = sorted({target for target in targets
                             if index.objects.get(target, {}).get("kind") == "module"})
    if module_targets and (code in SERIES_CODES or code == "MODULE_MULTIPLE_MEMBERSHIP"):
        return {"kind": "member", "identity": module_targets, "subjects": subjects, "units": units,
                "relations": [str(row.get("id")) for row in relations if isinstance(row.get("id"), str)]}

    if relations:
        kinds = {str(row.get("kind") or "") for row in relations}
        if "series" in kinds:
            series_subjects = sorted({str(row["subject"]) for row in relations
                                      if row.get("kind") == "series" and isinstance(row.get("subject"), str)})
            if len(series_subjects) == 1:
                return {"kind": "series", "identity": series_subjects, "subjects": subjects or series_subjects,
                        "units": units, "relations": [str(row.get("id")) for row in relations
                                                       if isinstance(row.get("id"), str)]}
            if series_subjects:
                return {"kind": "series_set", "identity": series_subjects, "subjects": subjects or series_subjects,
                        "units": units, "relations": [str(row.get("id")) for row in relations
                                                       if isinstance(row.get("id"), str)]}
        if kinds <= {"mppt_inverters", "terminal_mppts"}:
            relation_subjects = sorted({str(row["subject"]) for row in relations
                                        if isinstance(row.get("subject"), str)})
            return {"kind": "parent", "identity": relation_subjects, "subjects": subjects, "units": units,
                    "relations": [str(row.get("id")) for row in relations if isinstance(row.get("id"), str)]}
        if len(subjects) == 1:
            return {"kind": "connection", "identity": subjects, "subjects": subjects, "units": units,
                    "relations": [str(row.get("id")) for row in relations if isinstance(row.get("id"), str)]}
        relation_ids = sorted(str(row.get("id")) for row in relations if isinstance(row.get("id"), str))
        if relation_ids:
            return {"kind": "relation_set", "identity": relation_ids, "subjects": subjects, "units": units,
                    "relations": relation_ids}

    object_targets = sorted({target for target in targets if target in index.objects})
    if len(object_targets) == 1:
        oid = object_targets[0]
        kind = str(index.objects[oid].get("kind") or "object")
        dep_kind = "series" if kind == "string" and code in SERIES_CODES else "object"
        return {"kind": dep_kind, "identity": [kind, oid], "subjects": subjects or ([oid] if kind == "string" else []),
                "units": units, "relations": []}

    if code in {"MISSING_SURVEY", "SURVEY_SOURCE_MISMATCH"} and len(targets) == 1:
        return {"kind": "survey", "identity": [targets[0]], "subjects": [], "units": units, "relations": []}

    source_labels = [target for target in targets if target not in index.units]
    ambiguous_labels = any(len(index.strings_by_code.get(label.upper(), [])) > 1 for label in source_labels)
    if code in SOURCE_CODES and (units or source_labels) and not ambiguous_labels:
        identity: list[Any] = []
        if units:
            identity.append(["units", sorted(units)])
        if source_labels:
            identity.append(["labels", sorted(source_labels)])
        return {"kind": "source", "identity": identity or ["source", code], "subjects": subjects,
                "units": units, "relations": []}

    issue_id = str(issue["issue_id"])
    return {"kind": "issue", "identity": [issue_id], "subjects": subjects, "units": units, "relations": []}


def _merge_dependency(target: dict[str, Any], incoming: Mapping[str, Any]) -> None:
    for key in ("subjects", "units", "relations"):
        values = set(_string_values(target.get(key))) | set(_string_values(incoming.get(key)))
        if values:
            target[key] = sorted(values)


def _issue_brief(issue: Mapping[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {
        key: deepcopy(issue[key])
        for key in ("issue_id", "code", "severity", "targets", "fields", "refs")
        if key in issue
    }
    if "competitors" in issue and isinstance(issue["competitors"], list):
        result["competitors"] = len(issue["competitors"])
    return result


def _blocker_brief(issue: Mapping[str, Any]) -> dict[str, Any]:
    result = _issue_brief(issue)
    result["evidence_refs"] = len(_string_values(issue.get("refs")))
    result["has_locations"] = bool(_issue_locations(issue) or issue.get("next_views"))
    return result


def _view_requests(issue: Mapping[str, Any]) -> list[dict[str, Any]]:
    views: list[dict[str, Any]] = []
    raw_views = issue.get("next_views")
    for row in raw_views if isinstance(raw_views, list) else []:
        if not isinstance(row, Mapping) or not isinstance(row.get("unit_id"), str):
            continue
        bbox = _valid_bbox(row.get("bbox"))
        if bbox is None:
            continue
        scale = row.get("scale")
        if isinstance(scale, bool) or not isinstance(scale, (int, float)) or float(scale) <= 0:
            scale = 1
        view: dict[str, Any] = {
            "action": "view",
            "unit_id": row["unit_id"],
            "bbox": bbox,
            "scale": float(scale),
        }
        if isinstance(row.get("page"), int):
            view["page"] = row["page"]
        views.append(view)
    for location in _issue_locations(issue):
        views.append({"action": "view", "unit_id": location["unit_id"],
                      "bbox": location["bbox"], "scale": 1.0})
    unique: list[dict[str, Any]] = []
    seen: set[str] = set()
    for view in views:
        key = _digest(view)
        if key not in seen:
            seen.add(key)
            unique.append(view)
    return unique


def _related_relations(group: Sequence[Mapping[str, Any]], dependency: Mapping[str, Any],
                       index: _DocumentIndex) -> list[dict[str, Any]]:
    subjects = set(_string_values(dependency.get("subjects")))
    wanted = set(_string_values(dependency.get("relations")))
    related_ids = set(subjects)
    for issue in group:
        for target in _issue_targets(issue):
            if target in index.objects:
                related_ids.add(target)
    for subject in subjects:
        for rid, row in index.relations.items():
            if row.get("subject") != subject:
                continue
            wanted.add(rid)
            for name in ("inverter", "mppt", "terminal"):
                judgment = row.get(name)
                if isinstance(judgment, Mapping) and isinstance(judgment.get("value"), str):
                    related_ids.add(judgment["value"])
    for rid, row in index.relations.items():
        if row.get("subject") in related_ids:
            wanted.add(rid)
            for issue in group:
                for target in _issue_targets(issue):
                    if target in index.objects and index.objects[target].get("kind") in {"mppt", "terminal"}:
                        wanted.add(rid)
    return [index.relations[rid] for rid in sorted(wanted) if rid in index.relations]


def _supported_and_pending(related: Sequence[Mapping[str, Any]], verification: Mapping[str, Any],
                           report: Mapping[str, Any], doc: Mapping[str, Any] | None,
                           dependency: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    supported: list[dict[str, Any]] = []
    unverified: list[dict[str, Any]] = []
    for row in related:
        rid = row.get("id")
        if not isinstance(rid, str):
            continue
        checks = verification.get(rid)
        if not isinstance(checks, Mapping):
            continue
        good = sorted(field for field, status in checks.items() if status == "supported" and isinstance(field, str))
        if good:
            supported.append({
                "relation_id": rid,
                "kind": row.get("kind"),
                "subject": row.get("subject"),
                "fields": good,
            })
        pending = {
            str(field): str(status) for field, status in checks.items()
            if isinstance(field, str)
            and status in {"not_checked", "unresolved", "insufficient", "missing"}
        }
        if pending:
            unverified.append({"relation_id": rid, "subject": row.get("subject"), "fields": pending})

    gaps: list[dict[str, Any]] = []
    if doc is not None and isinstance(doc.get("gaps"), list):
        related_ids = set(_string_values(dependency.get("subjects")))
        for row in doc["gaps"]:
            if not isinstance(row, Mapping):
                continue
            target = row.get("target")
            if target not in related_ids and target not in index_relation_subjects(related):
                continue
            candidates = _string_values(row.get("candidates"))
            gaps.append({
                "target": target,
                "field": row.get("field"),
                "candidate_ids": candidates[:MAX_GROUP_ACTIONS],
                "candidates_omitted": max(0, len(candidates) - MAX_GROUP_ACTIONS),
                "reason": row.get("reason") if isinstance(row.get("reason"), str) else None,
            })
            if len(gaps) >= MAX_PENDING_GAPS:
                break
    not_checked = _string_values(report.get("not_checked"))
    return supported, {"not_checked": not_checked, "unverified": unverified, "gaps": gaps}


def index_relation_subjects(related: Sequence[Mapping[str, Any]]) -> set[str]:
    return {str(row["subject"]) for row in related
            if isinstance(row.get("subject"), str)}


def _group_classification(group: Sequence[Mapping[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    codes = {str(issue.get("code") or "") for issue in group}
    has_access_root = bool(codes & ACCESS_DIRECT)
    has_series_root = bool(codes & SERIES_DIRECT)
    direct: list[dict[str, Any]] = []
    collateral: list[dict[str, Any]] = []
    for issue in group:
        code = str(issue.get("code") or "")
        is_collateral = ((has_access_root and code in ACCESS_COLLATERAL)
                         or (has_series_root and code in SERIES_COLLATERAL))
        (collateral if is_collateral else direct).append(_blocker_brief(issue))
    return direct, collateral


def _contrary_explanations(codes: set[str], dependency: Mapping[str, Any], units: Sequence[str]) -> list[dict[str, Any]]:
    view_units = list(units)
    if codes & PAGE_COVERAGE_CODES or dependency.get("kind") == "page_coverage":
        return [
            {"hypothesis": "相关原图区域已经查看，只是视图收据未绑定到当前页或证据",
             "test": "按同页未覆盖范围重新查看原始非叠加视图，核对页号、bbox 与收据绑定",
             "views": view_units},
            {"hypothesis": "已有视图只覆盖页面一部分，或误用了缩略图、叠加图",
             "test": "逐块检查同页缺失区域，分别补看并确认 can_cite 原图视图",
             "views": view_units},
        ]
    if codes & ACCESS_CODES or dependency.get("kind") == "access_source":
        return [
            {"hypothesis": "草案中的接入值或串行映射与接入表不一致",
             "test": "核对表头、行号、所属逆变器以及 MPPT/端子/顺序列，再与草案逐字段比较",
             "views": view_units},
            {"hypothesis": "接入表属于另一逆变器、重复页或不完整表格",
             "test": "核对表题、页角色、重复来源声明和跨页边界，检查漏行或串行错位",
             "views": view_units},
            {"hypothesis": "原图接线与接入表本身冲突，需先确认采用哪一来源",
             "test": "分别重建接线标签与设备编号，再独立核对表格中的同名设备",
             "views": view_units},
        ]
    if codes & SERIES_CODES or dependency.get("kind") in {"series", "series_set", "member"}:
        return [
            {"hypothesis": "接线确实进入当前组串轮廓",
             "test": "沿路径核验入口、出口、接点、连续线段和两端极性",
             "views": view_units},
            {"hypothesis": "邻近穿线、仅擦边或图示偏移被误判为串入",
             "test": "比较轮廓交点、相邻串竞争线路、端点和折返位置，分别给支持与反证",
             "views": view_units},
            {"hypothesis": "图面能支持无序成员集合，但方向或边界仍未决",
             "test": "先确认完整成员集合，再单独核验方向，不把方向缺失当作集合反证",
             "views": view_units},
        ]
    if codes & PROOF_CODES or dependency.get("kind") == "proof":
        return [
            {"hypothesis": "证明或缓存绑定的是旧稿、旧输入或旧规则版本",
             "test": "核对 facts_digest、原图哈希、规则版本和计算任务输入",
             "views": []},
            {"hypothesis": "计算逻辑或输出与提交字段、物理主体不一致",
             "test": "在干净环境重跑同一计算任务，比较字段路径、值和主体绑定",
             "views": []},
        ]
    if codes & SOURCE_CODES or dependency.get("kind") in {"source", "survey", "access_survey"}:
        return [
            {"hypothesis": "页角色、忽略或重复页判断不完整",
             "test": "查看整页、表头或图例，核对页角色、重复来源和原件范围",
             "views": view_units},
            {"hypothesis": "原件存在对应对象，但草案未建立对象或未绑定标签",
             "test": "核对跨页同名主体、丢失标签和未分配对象，保留不同页的主体编号",
             "views": view_units},
        ]
    return [
        {"hypothesis": "提交值与原图独立观察不一致",
         "test": "对照期望值、观察值和原始位置，区分解析、绑定与真实冲突",
         "views": view_units},
        {"hypothesis": "证据不足，或同一图元被转换件、截图和多个视口重复表达",
         "test": "区分原件、转换件和多视口来源，补充可区分解释的独立观察",
         "views": view_units},
    ]


def _actions(file: str, dependency: Mapping[str, Any], index: _DocumentIndex) -> tuple[list[dict[str, Any]], int]:
    scopes = [subject for subject in _string_values(dependency.get("subjects"))
              if index.objects.get(subject, {}).get("kind") == "string"]
    if not scopes:
        return [{"action": "validate", "file": file}], 0
    actions = [{"action": "validate", "file": file, "scope": scope} for scope in scopes[:MAX_GROUP_ACTIONS]]
    return actions, max(0, len(scopes) - len(actions))


def _object_descriptions(dependency: Mapping[str, Any], index: _DocumentIndex) -> list[dict[str, Any]]:
    objects: list[dict[str, Any]] = []
    seen: set[str] = set()
    for oid in _string_values(dependency.get("subjects")):
        row = index.objects.get(oid)
        if row is None or oid in seen:
            continue
        seen.add(oid)
        objects.append({key: row[key] for key in ("id", "kind", "code") if row.get(key)})
    return objects


def _build_group(issues: Sequence[Mapping[str, Any]], dependency: Mapping[str, Any], *,
                 index: _DocumentIndex, report: Mapping[str, Any], doc: Mapping[str, Any] | None,
                 file: str, limit: int) -> dict[str, Any]:
    group_id = "PG-" + _digest([dependency.get("kind"), dependency.get("identity")])[:12]
    codes = Counter(str(issue.get("code") or "UNKNOWN") for issue in issues)
    blocking = sum(issue.get("severity") == "blocking" for issue in issues)
    unresolved = sum(issue.get("severity") == "unresolved" for issue in issues)
    fields = sorted({field for issue in issues for field in _issue_fields(issue)})
    refs = sorted({ref for issue in issues for ref in _string_values(issue.get("refs"))})
    views: list[dict[str, Any]] = []
    seen_views: set[str] = set()
    for issue in issues:
        for view in _view_requests(issue):
            key = _digest(view)
            if key not in seen_views:
                seen_views.add(key)
                views.append(view)
    views_omitted = max(0, len(views) - MAX_GROUP_VIEWS)
    views = views[:MAX_GROUP_VIEWS]
    units = sorted(set(_string_values(dependency.get("units")))
                   | {view["unit_id"] for view in views})
    direct, collateral = _group_classification(issues)
    related = _related_relations(issues, dependency, index)
    raw_verification = report.get("verification")
    verification: Mapping[str, Any] = raw_verification if isinstance(raw_verification, Mapping) else {}
    supported, pending = _supported_and_pending(
        related, verification, report, doc, dependency,
    )
    actions, actions_omitted = _actions(file, dependency, index)
    dependency_view = {
        key: deepcopy(dependency[key])
        for key in ("kind", "identity", "subjects", "units", "relations", "computation")
        if key in dependency
    }
    dependency_view["key"] = _digest([dependency.get("kind"), dependency.get("identity")])[:16]
    return {
        "group_id": group_id,
        "dependency": dependency_view,
        "source_summary": {
            "codes": dict(sorted(codes.items())),
            "blocking": blocking,
            "unresolved": unresolved,
            "reasons": sorted({str(issue["reason"]) for issue in issues
                               if isinstance(issue.get("reason"), str) and issue["reason"]})[:8],
        },
        "issue_ids": [str(issue["issue_id"]) for issue in issues],
        "objects": _object_descriptions(dependency, index),
        "fields": fields,
        "refs": refs,
        "units": units,
        "direct_blockers": direct,
        "possible_collateral": collateral,
        "contrary_explanations": _contrary_explanations(set(codes), dependency, units),
        "distinguishing_views": views,
        "views_omitted": views_omitted,
        "actions": actions,
        "actions_omitted": actions_omitted,
        "supported": supported,
        "pending": pending,
        "representative_issues": [deepcopy(issue) for issue in issues[:limit]],
    }


def failure_fingerprint(report: Any) -> str:
    """Hash the full issue observables and verification states, not just issue IDs."""
    data = _report_mapping(report)
    issues = _normalized_issues(data)
    issue_hashes = sorted(_digest(issue) for issue in issues)
    verification = data.get("verification")
    states: list[Any] = []
    if isinstance(verification, Mapping):
        for relation_id in sorted(key for key in verification if isinstance(key, str)):
            checks = verification[relation_id]
            if isinstance(checks, Mapping):
                states.append([relation_id, sorted(
                    [str(field), str(status)] for field, status in checks.items() if isinstance(field, str)
                )])
    return sha256(json.dumps(
        {"issues": issue_hashes, "verification": states},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _bounded_feedback_value(value: Any, *, list_limit: int = 4, depth: int = 0) -> Any:
    if isinstance(value, str):
        return value if len(value) <= 120 else value[:117] + "..."
    if depth >= 3:
        return value
    if isinstance(value, list):
        items = [_bounded_feedback_value(item, list_limit=list_limit, depth=depth + 1)
                 for item in value[:list_limit]]
        if len(value) > list_limit:
            items.append({"items_omitted": len(value) - list_limit})
        return items
    if isinstance(value, Mapping):
        mapping: dict[str, Any] = {}
        for index, (key, item) in enumerate(value.items()):
            if index >= list_limit:
                mapping["fields_omitted"] = len(value) - list_limit
                break
            mapping[str(key)] = _bounded_feedback_value(item, list_limit=list_limit, depth=depth + 1)
        return mapping
    return value


def _feedback_brief(issue: Mapping[str, Any]) -> dict[str, Any]:
    result = {
        key: deepcopy(issue[key])
        for key in ("issue_id", "code", "severity")
        if key in issue
    }
    targets = _issue_targets(issue)
    if targets:
        result["targets"] = targets[:2]
    fields = _issue_fields(issue)
    if fields:
        result["fields"] = fields[:2]
    if "competitors" in issue and isinstance(issue["competitors"], list):
        result["competitors"] = len(issue["competitors"])
    return result


def _feedback_group(group: Mapping[str, Any], examples: int, level: int) -> dict[str, Any]:
    dependency_value = group.get("dependency")
    raw_dependency: Mapping[str, Any] = dependency_value if isinstance(dependency_value, Mapping) else {}
    subjects = _string_values(raw_dependency.get("subjects"))
    relations = _string_values(raw_dependency.get("relations"))
    units = _string_values(raw_dependency.get("units"))
    dependency: dict[str, Any] = {
        "kind": raw_dependency.get("kind"),
        "identity": _bounded_feedback_value(raw_dependency.get("identity"), list_limit=4),
    }
    if level >= 1 and raw_dependency.get("key") is not None:
        dependency["key"] = raw_dependency["key"]
    if subjects:
        dependency["subjects"] = subjects[:2 if level == 0 else 4]
        if len(subjects) > len(dependency["subjects"]):
            dependency["subjects_omitted"] = len(subjects) - len(dependency["subjects"])
    if units:
        dependency["units"] = units[:2 if level == 0 else 4]
    if relations and level >= 1:
        dependency["relations"] = relations[:2]
        if len(relations) > 2:
            dependency["relations_omitted"] = len(relations) - 2

    summary_value = group.get("source_summary")
    raw_summary: Mapping[str, Any] = summary_value if isinstance(summary_value, Mapping) else {}
    codes = raw_summary.get("codes") if isinstance(raw_summary.get("codes"), Mapping) else {}
    source_summary: dict[str, Any] = {
        "codes": _bounded_feedback_value(codes, list_limit=6),
        "blocking": int(raw_summary.get("blocking") or 0),
        "unresolved": int(raw_summary.get("unresolved") or 0),
    }
    reasons = _string_values(raw_summary.get("reasons"))
    if reasons and level == 2:
        source_summary["reason"] = reasons[0][:180]

    issue_ids = _string_values(group.get("issue_ids"))
    issue_sample = 1 if level == 0 else examples
    direct = list(group.get("direct_blockers") or [])
    collateral = list(group.get("possible_collateral") or [])
    views = list(group.get("distinguishing_views") or [])
    actions = list(group.get("actions") or [])
    contrary = list(group.get("contrary_explanations") or [])
    objects = list(group.get("objects") or [])
    fields = _string_values(group.get("fields"))

    result: dict[str, Any] = {
        "group_id": group.get("group_id"),
        "dependency": dependency,
        "source_summary": source_summary,
        "issue_count": len(issue_ids),
        "issue_ids_sample": issue_ids[:issue_sample],
        "issue_ids_omitted": max(0, len(issue_ids) - issue_sample),
        "direct_blockers": [_feedback_brief(issue) for issue in direct[:issue_sample]],
        "possible_collateral": [_feedback_brief(issue) for issue in collateral[:issue_sample]],
        "distinguishing_views": views[:2 if level == 2 else 1],
        "actions": actions[:2 if level == 2 else 1],
    }
    if level >= 1 and objects:
        result["objects"] = objects[:3 if level == 2 else 1]
    if level >= 1 and fields:
        result["fields"] = fields[:4 if level == 2 else 2]
    if contrary:
        contrary_limit = 2 if level == 2 else 1
        result["contrary_explanations"] = [
            {key: row[key] for key in ("hypothesis", "test" if level == 2 else None) if key in row}
            for row in contrary[:contrary_limit] if isinstance(row, Mapping)
        ]
    supported = list(group.get("supported") or [])
    if supported:
        result["supported"] = {"count": len(supported)}
        if level == 2:
            result["supported"]["sample"] = supported[:1]
    pending_value = group.get("pending")
    pending: Mapping[str, Any] = pending_value if isinstance(pending_value, Mapping) else {}
    unverified = list(pending.get("unverified") or [])
    gaps = list(pending.get("gaps") or [])
    if level >= 1:
        pending_view: dict[str, Any] = {
            "not_checked": _string_values(pending.get("not_checked"))[:4],
            "unverified_count": len(unverified),
            "gaps_count": len(gaps),
        }
        if level == 2 and unverified:
            pending_view["unverified_sample"] = unverified[:1]
        if level == 2 and gaps:
            pending_view["gaps_sample"] = gaps[:1]
        result["pending"] = pending_view
    return result


def _feedback_size(value: Mapping[str, Any]) -> int:
    return len(json.dumps(value, ensure_ascii=False).encode("utf-8"))


def problem_report(report: Any, *, doc: Any = None, file: str = "facts.json", limit: int = 3) -> dict[str, Any]:
    """Return the full dependency-grouped report while retaining every raw issue."""
    if limit < 1:
        raise ValueError("limit must be positive")
    data = _report_mapping(report)
    document = _document_mapping(doc)
    index = _index_document(document)
    issues = _normalized_issues(data)
    grouped: dict[str, tuple[dict[str, Any], list[dict[str, Any]]]] = {}
    for issue in issues:
        dependency = _dependencies(issue, index)
        key = _digest([dependency.get("kind"), dependency.get("identity")])
        if key not in grouped:
            grouped[key] = (dependency, [])
        else:
            _merge_dependency(grouped[key][0], dependency)
        grouped[key][1].append(issue)
    groups = [
        _build_group(items, dependency, index=index, report=data, doc=document, file=file or "facts.json", limit=limit)
        for _, (dependency, items) in grouped.items()
    ]
    groups.sort(key=lambda group: (
        -int(group["source_summary"]["blocking"]),
        -len(group["issue_ids"]),
        str(group["dependency"]["kind"]),
        str(group["group_id"]),
    ))
    blocking = sum(issue.get("severity") == "blocking" for issue in issues)
    unresolved = sum(issue.get("severity") == "unresolved" for issue in issues)
    fingerprint = failure_fingerprint(data)
    return {
        "version": 1,
        "file": file or "facts.json",
        "fingerprint": fingerprint,
        "source": {
            "facts_digest": data.get("facts_digest"),
            "rules": data.get("rules"),
            "scope": data.get("scope"),
            "checked": _string_values(data.get("checked")),
            "not_checked": _string_values(data.get("not_checked")),
        },
        "summary": {
            "issues": len(issues),
            "blocking": blocking,
            "unresolved": unresolved,
            "groups": len(groups),
        },
        "groups": groups,
        "issues": issues,
    }


def feedback_from_problem_report(full: Mapping[str, Any], *, groups: int = 4,
                                 examples: int = 2) -> dict[str, Any]:
    """Bound an existing problem report without rebuilding its dependency groups."""
    if groups < 1 or examples < 1:
        raise ValueError("groups and examples must be positive")
    candidates = list(full["groups"])[:groups]
    fallback: dict[str, Any] | None = None
    for count in range(len(candidates), 0, -1):
        for level in (2, 1, 0):
            payload = {
                "version": 1,
                "file": full["file"],
                "fingerprint": full["fingerprint"],
                "summary": full["summary"],
                "groups_total": len(full["groups"]),
                "groups_omitted": len(full["groups"]) - count,
                "groups": [_feedback_group(group, examples, level) for group in candidates[:count]],
            }
            fallback = payload
            if _feedback_size(payload) <= MAX_FEEDBACK_BYTES:
                return payload
    if fallback is not None:
        return fallback
    return {
        "version": 1,
        "file": full["file"],
        "fingerprint": full["fingerprint"],
        "summary": full["summary"],
        "groups_total": len(full["groups"]),
        "groups_omitted": len(full["groups"]),
        "groups": [],
    }


def problem_feedback(report: Any, *, doc: Any = None, file: str = "facts.json",
                     groups: int = 4, examples: int = 2) -> dict[str, Any]:
    """Return a bounded model projection; the exported report retains all issues."""
    if groups < 1 or examples < 1:
        raise ValueError("groups and examples must be positive")
    full = problem_report(report, doc=doc, file=file, limit=examples)
    return feedback_from_problem_report(full, groups=groups, examples=examples)


__all__ = [
    "MAX_FEEDBACK_BYTES", "failure_fingerprint", "feedback_from_problem_report",
    "problem_feedback", "problem_report",
]
