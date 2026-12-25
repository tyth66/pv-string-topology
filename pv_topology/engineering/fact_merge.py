"""Previewable merge and atomic revision operations for engineering facts drafts."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field as dataclass_field
from typing import Any, Iterable, Mapping, Sequence

from . import facts


normalized = facts.normalized
digest = facts.digest

_SECTIONS = ("survey", "evidence", "objects", "relations", "claims", "gaps", "computations")
_FIELD_KINDS = {"membership", "order", "inverter", "mppt", "terminal", "connection_order", "target"}
_SOFT_CODES = {"MISSING_GAP", "COMPUTED_WITHOUT_PROOF"}


class DraftError(ValueError):
    def __init__(self, message: str, report: dict[str, Any]):
        super().__init__(message)
        self.report = report


class StaleDraftError(DraftError):
    pass


class MergeConflictError(DraftError):
    pass


class RevisionError(DraftError):
    pass


def _doc(value: Any) -> dict[str, Any]:
    return facts._as_doc(value)


def _esc(value: str) -> str:
    return facts._esc(value)


def _path(section: str, identifier: str, field: str | None = None) -> str:
    value = f"/{_esc(section)}/{_esc(identifier)}"
    return value if field is None else f"{value}/{_esc(field)}"


def _record_path(section: str, row: Mapping[str, Any], index: int | None = None) -> str:
    if section == "survey":
        return _path("survey", str(row.get("unit_id")))
    if section == "claims":
        return f"/claims/{index if index is not None else 0}"
    if section == "gaps":
        return f"/gaps/{_esc(str(row.get('target')))}/{_esc(str(row.get('field')))}"
    return _path(section, str(row.get("id")))


def _conflict_id(code: str, section: str | None, identifier: Any, field: Any, candidates: Iterable[Any] = ()) -> str:
    value = [code, section, identifier, field, sorted(str(item) for item in candidates)]
    return "C-" + facts._fingerprint(value)[:16]


def _conflict(
    code: str,
    *,
    section: str | None,
    identifier: Any,
    field: str | None = None,
    fields: Sequence[str] | None = None,
    base: Any = None,
    incoming: Any = None,
    candidates: Iterable[Any] = (),
    allow_resolution: bool = False,
    **extra: Any,
) -> dict[str, Any]:
    candidate_values = list(candidates)
    pointers = list(fields) if fields is not None else (
        [_path(section, str(identifier), field)] if section and identifier is not None else []
    )
    return {
        "conflict_id": _conflict_id(code, section, identifier, field, candidate_values),
        "code": code,
        "section": section,
        "id": identifier,
        "field": field,
        "fields": pointers,
        "paths": pointers,
        "base": deepcopy(base),
        "incoming": deepcopy(incoming),
        "candidates": candidate_values,
        "choices": ["base", "incoming"] if allow_resolution else [],
        **extra,
    }


def _use_resolution(
    conflict: dict[str, Any],
    resolutions: Mapping[str, str],
    conflicts: list[dict[str, Any]],
    resolved: list[dict[str, Any]],
    used: set[str],
):
    conflict_id = conflict["conflict_id"]
    if conflict["choices"] and conflict_id in resolutions:
        choice = resolutions[conflict_id]
        used.add(conflict_id)
        if choice in {"base", "incoming"}:
            resolved.append({**deepcopy(conflict), "resolution": choice})
            return choice
        conflicts.append(
            _conflict(
                "INVALID_RESOLUTION",
                section="resolutions",
                identifier=conflict_id,
                fields=[_path("resolutions", conflict_id)],
                incoming=choice,
                candidates=["base", "incoming"],
            )
        )
        return None
    conflicts.append(conflict)
    return None


def _locations(refs: Iterable[str], evidence: Mapping[str, Mapping[str, Any]]) -> list[dict[str, Any]]:
    found, seen = [], set()
    for ref in refs:
        row = evidence.get(ref)
        if row is None or "unit_id" not in row or "bbox" not in row:
            continue
        value = {"unit_id": row["unit_id"], "bbox": list(row["bbox"])}
        key = facts._dump(value)
        if key not in seen:
            seen.add(key)
            found.append(value)
    return found


def _combine_refs(*values: Iterable[str] | None) -> list[str]:
    return sorted({item for value in values for item in (value or ())})


def _merge_basis(left: Any, right: Any) -> Any:
    if not isinstance(left, str):
        return deepcopy(right)
    if not isinstance(right, str):
        return left
    return " | ".join(sorted({left, right}))


def _canonical_polygon(value: Any):
    if value is None:
        return None
    points = tuple((facts._num(x), facts._num(y)) for x, y in value)
    return min(part[i:] + part[:i] for part in (points, tuple(reversed(points))) for i in range(len(part)))


def _object_identity(row: Mapping[str, Any], evidence: Mapping[str, Mapping[str, Any]]):
    locators = []
    for ref in sorted(row.get("refs") or []):
        item = evidence.get(ref)
        locators.append(facts._locator(item) if item is not None else ("missing", ref))
    code = (
        row.get("original_code"),
        row.get("inferred_code"),
        row.get("label_status"),
        row.get("label_basis"),
    )
    polygon = _canonical_polygon(row.get("polygon"))
    locations = tuple(sorted(locators))
    if row.get("kind") == "module":
        return row.get("kind"), row.get("original_code"), polygon, locations
    return row.get("kind"), code, polygon, locations


def _evidence_equal(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    return facts._same(facts._evidence_view(left), facts._evidence_view(right))


def _record_sort(doc: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(doc)
    result["survey"] = sorted(result["survey"], key=lambda row: str(row.get("unit_id")))
    for section in ("evidence", "objects", "relations", "computations"):
        result[section] = sorted(result[section], key=lambda row: str(row.get("id")))
    result["claims"] = sorted(
        result["claims"], key=lambda row: (str(row.get("inverter_id") or ""), str(row.get("field")))
    )
    result["gaps"] = sorted(result["gaps"], key=lambda row: (str(row.get("target")), str(row.get("field"))))
    scripts = sorted(set(result.get("scripts") or []))
    if scripts:
        result["scripts"] = scripts
    else:
        result.pop("scripts", None)
    return result


def _relation_object_ids(row: Mapping[str, Any]) -> set[str]:
    found = {row.get("subject")}
    for field in _FIELD_KINDS:
        value = row.get(field)
        if isinstance(value, dict):
            item = value.get("value")
            if isinstance(item, str):
                found.add(item)
            elif isinstance(item, list):
                found.update(item)
    for edge in row.get("edges") or []:
        if isinstance(edge, Mapping):
            found.update((edge.get("from"), edge.get("to")))
    return {item for item in found if isinstance(item, str)}


def _merge_judgment(
    field: str,
    left: Any,
    right: Any,
    *,
    relation_id: str,
    subject: str,
    resolutions: Mapping[str, str],
    conflicts: list[dict[str, Any]],
    resolved: list[dict[str, Any]],
    used: set[str],
):
    if left is None:
        return (
            deepcopy(right),
            right is not None,
            [] if right is None else [(_path("relations", relation_id, field), right)],
        )
    if right is None:
        return deepcopy(left), False, []
    if not isinstance(left, Mapping) or not isinstance(right, Mapping):
        if facts._same(left, right):
            return deepcopy(left), False, []
        item = _conflict(
            "RELATION_FIELD_CONFLICT", section="relations", identifier=relation_id, field=field,
            base=left, incoming=right, allow_resolution=True, subject=subject,
        )
        choice = _use_resolution(item, resolutions, conflicts, resolved, used)
        changed = choice == "incoming"
        return (
            deepcopy(right) if changed else deepcopy(left),
            changed,
            [(_path("relations", relation_id, field), right)] if changed else [],
        )
    managed = {"value", "status", "refs", "basis", "method", "direction"}
    def judgment_value(row: Mapping[str, Any]):
        value = row.get("value")
        return sorted(value) if field == "membership" and isinstance(value, list) else value

    mismatch = []
    if not facts._same(judgment_value(left), judgment_value(right)):
        mismatch.append("value")
    if not facts._same(left.get("status"), right.get("status")):
        mismatch.append("status")
    if mismatch:
        item = _conflict(
            "RELATION_FIELD_CONFLICT", section="relations", identifier=relation_id, field=field,
            base=left, incoming=right, allow_resolution=True, subject=subject,
            changed={"base": {key: left.get(key) for key in mismatch}, "incoming": {key: right.get(key) for key in mismatch}},
        )
        choice = _use_resolution(item, resolutions, conflicts, resolved, used)
        changed = choice == "incoming"
        return (
            deepcopy(right) if changed else deepcopy(left),
            changed,
            [(_path("relations", relation_id, field), right)] if changed else [],
        )

    merged = deepcopy(dict(left))
    if field == "membership" and isinstance(merged.get("value"), list):
        merged["value"] = sorted(merged["value"])
    pending: list[tuple[dict[str, Any], str]] = []
    if "refs" in left or "refs" in right:
        merged["refs"] = _combine_refs(left.get("refs"), right.get("refs"))
    if "basis" in left or "basis" in right:
        merged["basis"] = _merge_basis(left.get("basis"), right.get("basis"))
    for key in ("method", "direction"):
        if key not in left and key in right:
            merged[key] = deepcopy(right[key])
        elif key in left and key in right and not facts._same(left[key], right[key]):
            pending.append((
                _conflict(
                    "RELATION_METHOD_CONFLICT" if key == "method" else "RELATION_FIELD_CONFLICT",
                    section="relations", identifier=relation_id, field=field,
                    base=left, incoming=right, allow_resolution=True, subject=subject,
                ),
                key,
            ))
    for key in sorted((set(left) | set(right)) - managed):
        if key not in right:
            continue
        if key not in left:
            merged[key] = deepcopy(right[key])
        elif not facts._same(left[key], right[key]):
            pending.append((
                _conflict(
                    "RELATION_FIELD_CONFLICT", section="relations", identifier=relation_id, field=field,
                    base=left, incoming=right, allow_resolution=True, subject=subject,
                ),
                key,
            ))
    for item, key in pending:
        choice = _use_resolution(item, resolutions, conflicts, resolved, used)
        if choice == "incoming":
            merged[key] = deepcopy(right.get(key))
    changed = not facts._same(left, merged)
    return merged, changed, [(_path("relations", relation_id, field), merged)] if changed else []


def _merge_edges(left: Sequence[Mapping[str, Any]], right: Sequence[Mapping[str, Any]]):
    by_pair: dict[tuple[str, str], list[str]] = defaultdict(list)
    for edge in [*left, *right]:
        if not isinstance(edge, Mapping):
            continue
        pair = (str(edge.get("from")), str(edge.get("to")))
        by_pair[pair].extend(edge.get("refs") or [])
    merged = [
        {"from": pair[0], "to": pair[1], "refs": sorted(set(refs))}
        for pair, refs in sorted(by_pair.items())
    ]
    return merged, not facts._same(left, merged)


def _merge_relation(
    left: Mapping[str, Any],
    right: Mapping[str, Any],
    *,
    resolutions: Mapping[str, str],
    conflicts: list[dict[str, Any]],
    resolved: list[dict[str, Any]],
    used: set[str],
):
    merged = deepcopy(dict(left))
    changed_paths: list[tuple[str, Any]] = []
    for field in sorted(set(left) | set(right)):
        if field in {"id", "kind", "subject"} or field not in right:
            continue
        if field == "edges":
            value, changed = _merge_edges(left.get(field) or [], right.get(field) or [])
            if changed:
                merged[field] = value
                changed_paths.append((_path("relations", str(left["id"]), field), value))
            continue
        if field in _FIELD_KINDS:
            value, changed, paths = _merge_judgment(
                field,
                left.get(field),
                right.get(field),
                relation_id=str(left["id"]),
                subject=str(left["subject"]),
                resolutions=resolutions,
                conflicts=conflicts,
                resolved=resolved,
                used=used,
            )
            if changed:
                merged[field] = value
            changed_paths.extend(paths)
            continue
        if not facts._same(left.get(field), right.get(field)):
            item = _conflict(
                "RELATION_FIELD_CONFLICT", section="relations", identifier=str(left["id"]), field=field,
                base=left.get(field), incoming=right.get(field), allow_resolution=True,
                subject=str(left["subject"]),
            )
            choice = _use_resolution(item, resolutions, conflicts, resolved, used)
            if choice == "incoming":
                merged[field] = deepcopy(right.get(field))
                changed_paths.append((_path("relations", str(left["id"]), field), merged[field]))
    return merged, not facts._same(left, merged), changed_paths


def _issue(code: str, *, targets: Sequence[str] = (), fields: Sequence[str] = (), **extra: Any) -> dict[str, Any]:
    identity = [code, list(targets), list(fields), extra.get("subjects")]
    return {
        "issue_id": "I-" + facts._fingerprint(identity)[:16],
        "code": code,
        "severity": "blocking",
        "targets": sorted({str(target) for target in targets}),
        "fields": list(dict.fromkeys(fields)),
        **extra,
    }


def _checked_judgment(row: Mapping[str, Any], field: str, pointer: str, issues: list[dict[str, Any]]):
    value = row.get(field)
    if not isinstance(value, Mapping):
        issues.append(_issue("INVALID_FACTS", targets=[str(row.get("id"))], fields=[pointer], reason=f"{field} must be a judgment"))
        return None
    status, item = value.get("status"), value.get("value")
    if status not in {"confirmed", "unresolved"} or (status == "confirmed") != (item is not None):
        issues.append(_issue("INVALID_FACTS", targets=[str(row.get("id"))], fields=[pointer], reason=f"invalid {field} judgment"))
    if not isinstance(value.get("refs"), list) or not value["refs"] or not isinstance(value.get("basis"), str):
        issues.append(_issue("INVALID_FACTS", targets=[str(row.get("id"))], fields=[pointer], reason=f"invalid {field} evidence"))
    return value


def _check_doc(doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    issues: list[dict[str, Any]] = []
    evidence = {row.get("id"): row for row in doc.get("evidence", []) if isinstance(row, Mapping)}
    objects = {row.get("id"): row for row in doc.get("objects", []) if isinstance(row, Mapping)}
    relations = {row.get("id"): row for row in doc.get("relations", []) if isinstance(row, Mapping)}

    seen: set[str] = set()
    for section in ("evidence", "objects", "relations", "computations"):
        for row in doc.get(section, []):
            if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
                continue
            if row["id"] in seen:
                issues.append(_issue("DUPLICATE_ID", targets=[row["id"]], fields=[_path(section, row["id"], "id")]))
            seen.add(row["id"])

    for section, rows in ((name, doc.get(name, [])) for name in _SECTIONS):
        for index, row in enumerate(rows):
            if not isinstance(row, Mapping):
                issues.append(_issue("INVALID_FACTS", fields=[f"/{section}/{index}"], reason="record must be an object"))
                continue
            missing_refs = sorted(set(facts._refs(row)) - set(evidence))
            if missing_refs:
                issues.append(
                    _issue(
                        "UNKNOWN_EVIDENCE",
                        targets=[str(row.get("id") or row.get("unit_id") or index)],
                        fields=[_record_path(section, row, index)],
                        refs=missing_refs,
                    )
                )

    unresolved: dict[tuple[str, str], tuple[str, str, list[str]]] = {}
    membership_owners: dict[str, list[tuple[str, str]]] = defaultdict(list)
    terminals: dict[str, list[tuple[str, str, str]]] = defaultdict(list)
    positions: dict[tuple[str, int], list[tuple[str, str, str]]] = defaultdict(list)
    parent_relations: dict[str, tuple[str, str]] = {
        "mppt_inverters": ("mppt", "inverter"),
        "terminal_mppts": ("terminal", "mppt"),
    }
    for row in doc.get("relations", []):
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            continue
        rid, kind, subject = row["id"], row.get("kind"), row.get("subject")
        base_path = _path("relations", rid)
        subject_kind: str | None = None
        if kind in {"series", "string_connections"}:
            subject_kind = "string"
        elif isinstance(kind, str):
            subject_kind = parent_relations.get(kind, ("", ""))[0] or None
        if subject not in objects or objects[subject].get("kind") != subject_kind:
            issues.append(
                _issue("INVALID_SUBJECT", targets=[rid, str(subject)], fields=[_path("relations", rid, "subject")])
            )
        if kind == "series":
            membership = _checked_judgment(row, "membership", base_path + "/membership", issues)
            order = _checked_judgment(row, "order", base_path + "/order", issues)
            members = membership.get("value") if isinstance(membership, Mapping) else None
            members = members if isinstance(members, list) else []
            if len(members) != len(set(members)):
                issues.append(
                    _issue("DUPLICATE_MEMBER", targets=[str(subject)], fields=[base_path + "/membership"])
                )
            for member in members:
                if member not in objects or objects[member].get("kind") != "module":
                    issues.append(
                        _issue("INVALID_MEMBER", targets=[rid, str(member)], fields=[base_path + "/membership"])
                    )
                membership_owners[str(member)].append((str(subject), base_path + "/membership"))
            if isinstance(membership, Mapping) and membership.get("value") is None:
                unresolved[rid, "membership"] = "module", base_path + "/membership", list(membership.get("refs") or [])
            sequence = order.get("value") if isinstance(order, Mapping) else None
            if isinstance(order, Mapping) and sequence is None:
                unresolved[rid, "order"] = "module", base_path + "/order", list(order.get("refs") or [])
            if isinstance(sequence, list) and (
                len(sequence) != len(set(sequence)) or set(sequence) != set(members)
            ):
                issues.append(
                    _issue("INVALID_SERIES_ORDER", targets=[str(subject)], fields=[base_path + "/order"])
                )
            edges = row.get("edges") or []
            pairs = []
            for edge in edges:
                if not isinstance(edge, Mapping):
                    issues.append(_issue("INVALID_FACTS", targets=[rid], fields=[base_path + "/edges"]))
                    continue
                pairs.append((edge.get("from"), edge.get("to")))
                for endpoint in (edge.get("from"), edge.get("to")):
                    if endpoint not in objects or objects[endpoint].get("kind") != "module":
                        issues.append(
                            _issue("INVALID_MEMBER", targets=[rid, str(endpoint)], fields=[base_path + "/edges"])
                        )
            if isinstance(sequence, list):
                expected_pairs = list(zip(sequence, sequence[1:]))
                if sorted(pairs) != sorted(expected_pairs):
                    issues.append(
                        _issue(
                            "SERIES_EDGE_MISMATCH", targets=[str(subject)], fields=[base_path + "/edges"],
                            expected=expected_pairs, observed=pairs,
                        )
                    )
            elif pairs:
                starts = {left for left, _ in pairs}
                ends = {right for _, right in pairs}
                links = dict(pairs)
                visited: set[Any] = set()
                for node in starts - ends:
                    while node in links and node not in visited:
                        visited.add(node)
                        node = links[node]
                if len(visited) != len(pairs) or len(ends) != len(pairs) or not (starts | ends) <= set(members):
                    issues.append(
                        _issue("INVALID_SERIES_SEGMENTS", targets=[str(subject)], fields=[base_path + "/edges"])
                    )
        elif kind == "string_connections":
            for field, expected_kind in (
                ("inverter", "inverter"), ("mppt", "mppt"), ("terminal", "terminal")
            ):
                value = _checked_judgment(row, field, base_path + "/" + field, issues)
                if not isinstance(value, Mapping):
                    continue
                item = value.get("value")
                if item is None:
                    unresolved[rid, field] = expected_kind, base_path + "/" + field, list(value.get("refs") or [])
                elif item not in objects or objects[item].get("kind") != expected_kind:
                    issues.append(
                        _issue(
                            "INVALID_TARGET", targets=[rid, str(item)], fields=[base_path + "/" + field],
                            expected=expected_kind, observed=objects.get(item, {}).get("kind"),
                        )
                    )
                if field == "terminal" and item is not None:
                    terminals[str(item)].append((str(subject), rid, base_path + "/terminal"))
            position = row.get("connection_order")
            if isinstance(position, Mapping):
                pos_value = position.get("value")
                if pos_value is None:
                    unresolved[rid, "connection_order"] = (
                        "position", base_path + "/connection_order", list(position.get("refs") or [])
                    )
                elif isinstance(pos_value, bool) or not isinstance(pos_value, int) or pos_value <= 0:
                    issues.append(_issue("INVALID_FACTS", targets=[rid], fields=[base_path + "/connection_order"]))
                elif not isinstance(position.get("direction"), str) or not position["direction"].strip():
                    issues.append(_issue("INVALID_FACTS", targets=[rid], fields=[base_path + "/connection_order"]))
                else:
                    inverter = row.get("inverter", {}).get("value") if isinstance(row.get("inverter"), Mapping) else None
                    if inverter is None:
                        issues.append(_issue("ORDER_WITHOUT_INVERTER", targets=[str(subject)], fields=[base_path + "/connection_order"]))
                    else:
                        positions[(str(inverter), pos_value)].append((str(subject), rid, base_path + "/connection_order"))
        elif kind in parent_relations:
            value = _checked_judgment(row, "target", base_path + "/target", issues)
            if isinstance(value, Mapping) and value.get("value") is not None:
                expected_kind = parent_relations[kind][1]
                target = value["value"]
                if target not in objects or objects[target].get("kind") != expected_kind:
                    issues.append(_issue("INVALID_TARGET", targets=[rid, str(target)], fields=[base_path + "/target"]))
            elif isinstance(value, Mapping):
                unresolved[rid, "target"] = parent_relations[kind][1], base_path + "/target", list(value.get("refs") or [])

    for member, membership_entries in membership_owners.items():
        if len(membership_entries) > 1:
            subjects = sorted({subject for subject, _ in membership_entries})
            issues.append(
                _issue(
                    "MODULE_MULTIPLE_MEMBERSHIP", targets=[member, *subjects],
                    fields=[field for _, field in membership_entries],
                    subjects=subjects,
                )
            )
    for terminal, terminal_entries in terminals.items():
        if len(terminal_entries) > 1:
            subjects = sorted({subject for subject, _, _ in terminal_entries})
            issues.append(
                _issue(
                    "TERMINAL_OCCUPIED", targets=[terminal, *subjects],
                    fields=[field for _, _, field in terminal_entries],
                    subjects=subjects,
                )
            )
    for (inverter, _), position_entries in positions.items():
        if len(position_entries) > 1:
            subjects = sorted({subject for subject, _, _ in position_entries})
            issues.append(
                _issue(
                    "DUPLICATE_CONNECTION_ORDER", targets=[inverter, *subjects],
                    fields=[field for _, _, field in position_entries], subjects=subjects,
                )
            )

    gap_keys: set[tuple[str, str]] = set()
    for gap in doc.get("gaps", []):
        if not isinstance(gap, Mapping):
            continue
        target, field = str(gap.get("target")), str(gap.get("field"))
        key = (target, field)
        if target not in objects and target not in relations or key in gap_keys or key not in unresolved:
            issues.append(_issue("INVALID_GAP", targets=[target, field], fields=[_record_path("gaps", gap)]))
            continue
        gap_keys.add(key)
        candidates = gap.get("candidates")
        gap_expected = unresolved[key][0]
        if (
            not isinstance(candidates, list)
            or len(candidates) != len(set(candidates))
            or any(not isinstance(item, str) for item in candidates)
            or (gap_expected == "position" and candidates)
            or any(item not in objects or objects[item].get("kind") != gap_expected for item in candidates)
        ):
            issues.append(_issue("INVALID_GAP_CANDIDATE", targets=[target, field], fields=[_record_path("gaps", gap)]))
    for key, (_, pointer, _) in sorted(unresolved.items()):
        if key not in gap_keys:
            issues.append(_issue("MISSING_GAP", targets=[key[0], key[1]], fields=[pointer]))

    supported = {
        path for row in doc.get("computations", []) if isinstance(row, Mapping)
        for path in row.get("fact_paths") or []
    }
    for row in doc.get("computations", []):
        if not isinstance(row, Mapping):
            continue
        paths = row.get("fact_paths") or []
        if (
            not isinstance(paths, list)
            or not paths
            or len(paths) != len(set(paths))
            or any(facts._fact_state(doc, path, {}) is None for path in paths)
        ):
            issues.append(_issue("INVALID_COMPUTATION", targets=[str(row.get("id"))], fields=[_path("computations", str(row.get("id"))) ]))
    for row in doc.get("relations", []):
        if not isinstance(row, Mapping) or not isinstance(row.get("id"), str):
            continue
        for field in _FIELD_KINDS:
            value = row.get(field)
            if (
                isinstance(value, Mapping)
                and value.get("method") == "computed"
                and value.get("value") is not None
                and _path("relations", row["id"], field) not in supported
            ):
                issues.append(
                    _issue(
                        "COMPUTED_WITHOUT_PROOF", targets=[row["id"]],
                        fields=[_path("relations", row["id"], field)],
                    )
                )
    return sorted(issues, key=lambda row: (row["code"], row["targets"], row["fields"], row["issue_id"]))


def _changed_fields(diff: Mapping[str, Any]) -> list[str]:
    return list(diff["paths"]["changed"])


def _change_report(base: Mapping[str, Any], proposed: Mapping[str, Any]) -> dict[str, Any]:
    return facts.diff(base, proposed)


def _coverage(doc: Mapping[str, Any], expected_units: Iterable[str] | None, *sources: Any) -> dict[str, Any]:
    expected = sorted(set(expected_units)) if expected_units is not None else sorted({
        unit for source in sources for unit in (
            (getattr(source, "_inventory", None) or {}).get("units", ())
            if isinstance(source, facts.FactsDraft) else ()
        )
    })
    covered = sorted({str(row.get("unit_id")) for row in doc.get("survey", []) if isinstance(row, Mapping)})
    missing = sorted(set(expected) - set(covered))
    return {"expected": expected, "covered": covered, "missing": missing, "complete": bool(expected) and not missing}


def _empty_counts(sections: Iterable[str]) -> dict[str, int]:
    return {section: 0 for section in sections}


@dataclass
class _MergeState:
    resolutions: dict[str, str]
    conflicts: list[dict[str, Any]] = dataclass_field(default_factory=list)
    resolved: list[dict[str, Any]] = dataclass_field(default_factory=list)
    used: set[str] = dataclass_field(default_factory=set)
    counts: dict[str, dict[str, int]] = dataclass_field(
        default_factory=lambda: {name: _empty_counts(_SECTIONS) for name in ("added", "identical", "merged")}
    )

    def resolve(self, conflict: dict[str, Any]) -> str | None:
        return _use_resolution(
            conflict, self.resolutions, self.conflicts, self.resolved, self.used
        )


def _merge_preflight(
    base: Mapping[str, Any],
    incoming: Mapping[str, Any],
    *,
    expected_base_digest: str | None,
    expected_incoming_digest: str | None,
    state: _MergeState,
) -> tuple[str, str]:
    base_digest, incoming_digest = facts.digest(base), facts.digest(incoming)
    if expected_base_digest is not None and expected_base_digest != base_digest:
        state.conflicts.append(_conflict(
            "BASE_DIGEST_MISMATCH", section="base_digest", identifier="base", field="digest",
            fields=["/base_digest"], base=base_digest, incoming=expected_base_digest,
        ))
    if expected_incoming_digest is not None and expected_incoming_digest != incoming_digest:
        state.conflicts.append(_conflict(
            "INCOMING_DIGEST_MISMATCH", section="incoming_digest", identifier="incoming", field="digest",
            fields=["/incoming_digest"], base=incoming_digest, incoming=expected_incoming_digest,
        ))
    if base["inventory_id"] != incoming["inventory_id"]:
        state.conflicts.append(_conflict(
            "INVENTORY_MISMATCH", section="inventory_id", identifier="inventory", field="inventory_id",
            fields=["/inventory_id"], base=base["inventory_id"], incoming=incoming["inventory_id"],
        ))
    if base.get("schema") != incoming.get("schema"):
        state.conflicts.append(_conflict(
            "SCHEMA_CONFLICT", section="schema", identifier="schema", field="schema",
            fields=["/schema"], base=base.get("schema"), incoming=incoming.get("schema"),
        ))
    if base.get("parent") != incoming.get("parent"):
        state.conflicts.append(_conflict(
            "PARENT_CONFLICT", section="parent", identifier="parent", field="parent",
            fields=["/parent"], base=base.get("parent"), incoming=incoming.get("parent"),
        ))
    return base_digest, incoming_digest


def _merge_evidence(
    base: Mapping[str, Any], incoming: Mapping[str, Any], state: _MergeState
) -> dict[str, dict[str, Any]]:
    evidence: dict[str, dict[str, Any]] = {
        row["id"]: deepcopy(dict(row)) for row in base["evidence"] if isinstance(row, Mapping)
    }
    content_ids: dict[str, list[str]] = defaultdict(list)
    for identifier, row in evidence.items():
        content_ids[facts._fingerprint(facts._evidence_view(row))].append(identifier)
    for row in sorted(incoming["evidence"], key=lambda item: str(item.get("id"))):
        identifier = row["id"]
        if identifier in evidence:
            if _evidence_equal(evidence[identifier], row):
                state.counts["identical"]["evidence"] += 1
                continue
            item = _conflict(
                "EVIDENCE_ID_CONFLICT", section="evidence", identifier=identifier,
                base=evidence[identifier], incoming=row, allow_resolution=True,
                locations=_locations(facts._refs(row), evidence),
            )
            choice = state.resolve(item)
            if choice == "incoming":
                evidence[identifier] = deepcopy(row)
                state.counts["merged"]["evidence"] += 1
            elif choice == "base":
                state.counts["identical"]["evidence"] += 1
            continue
        content = facts._fingerprint(facts._evidence_view(row))
        duplicate_ids = sorted(item for item in content_ids.get(content, []) if item != identifier)
        if duplicate_ids:
            state.conflicts.append(_conflict(
                "EVIDENCE_IDENTITY_AMBIGUOUS", section="evidence", identifier=identifier,
                incoming=row, candidates=[identifier, *duplicate_ids],
                locations=_locations(facts._refs(row), evidence),
            ))
            continue
        evidence[identifier] = deepcopy(row)
        content_ids[content].append(identifier)
        state.counts["added"]["evidence"] += 1
    return evidence


def _merge_objects(
    base: Mapping[str, Any],
    incoming: Mapping[str, Any],
    evidence: Mapping[str, Mapping[str, Any]],
    state: _MergeState,
) -> dict[str, dict[str, Any]]:
    objects: dict[str, dict[str, Any]] = {
        row["id"]: deepcopy(dict(row)) for row in base["objects"] if isinstance(row, Mapping)
    }
    identity_ids: dict[Any, list[str]] = defaultdict(list)
    for identifier, row in objects.items():
        identity_ids[_object_identity(row, evidence)].append(identifier)
    for row in sorted(incoming["objects"], key=lambda item: str(item.get("id"))):
        identifier = row["id"]
        missing_refs = sorted(set(row.get("refs") or []) - set(evidence))
        if missing_refs:
            state.conflicts.append(_conflict(
                "MISSING_DEPENDENCY", section="objects", identifier=identifier, field="refs",
                incoming=row, refs=missing_refs, locations=_locations(missing_refs, evidence),
            ))
            continue
        identity = _object_identity(row, evidence)
        if identifier in objects:
            left = objects[identifier]
            if left.get("kind") != row.get("kind") or _object_identity(left, evidence) != identity:
                state.conflicts.append(_conflict(
                    "OBJECT_ID_CONFLICT", section="objects", identifier=identifier,
                    base=left, incoming=row,
                    locations=_locations([*(left.get("refs") or []), *(row.get("refs") or [])], evidence),
                ))
                continue
            merged = deepcopy(left)
            merged["refs"] = _combine_refs(left.get("refs"), row.get("refs"))
            for key in sorted((set(left) | set(row)) - {"id", "refs"}):
                if key not in row:
                    continue
                if key not in left:
                    merged[key] = deepcopy(row[key])
                elif not facts._same(left[key], row[key]):
                    item = _conflict(
                        "OBJECT_FIELD_CONFLICT", section="objects", identifier=identifier, field=key,
                        base=left[key], incoming=row[key], allow_resolution=True,
                    )
                    if state.resolve(item) == "incoming":
                        merged[key] = deepcopy(row[key])
            if facts._same(left, merged):
                state.counts["identical"]["objects"] += 1
            else:
                objects[identifier] = merged
                state.counts["merged"]["objects"] += 1
            continue
        duplicates = sorted(
            candidate for candidate in identity_ids.get(identity, []) if candidate != identifier
        )
        if duplicates:
            state.conflicts.append(_conflict(
                "OBJECT_IDENTITY_AMBIGUOUS", section="objects", identifier=identifier,
                incoming=row, candidates=[identifier, *duplicates],
                locations=_locations(row.get("refs") or [], evidence),
            ))
            continue
        added = deepcopy(row)
        added["refs"] = _combine_refs(row.get("refs"))
        objects[identifier] = added
        identity_ids[identity].append(identifier)
        state.counts["added"]["objects"] += 1
    return objects


def _merge_surveys(
    base: Mapping[str, Any], incoming: Mapping[str, Any], state: _MergeState
) -> dict[str, dict[str, Any]]:
    surveys: dict[str, dict[str, Any]] = {
        row["unit_id"]: deepcopy(dict(row)) for row in base["survey"] if isinstance(row, Mapping)
    }
    for row in incoming["survey"]:
        unit = row["unit_id"]
        if unit not in surveys:
            surveys[unit] = deepcopy(row)
            state.counts["added"]["survey"] += 1
            continue
        left = surveys[unit]
        merged = deepcopy(left)
        for key in ("decision", "duplicate_of"):
            if left.get(key) != row.get(key):
                item = _conflict(
                    "SURVEY_CONFLICT", section="survey", identifier=unit, field=key,
                    base=left.get(key), incoming=row.get(key), allow_resolution=True,
                    fields=[_path("survey", unit, key)],
                )
                if state.resolve(item) == "incoming":
                    merged[key] = deepcopy(row.get(key))
        merged["roles"] = sorted(set(left.get("roles") or []) | set(row.get("roles") or []))
        merged["refs"] = _combine_refs(left.get("refs"), row.get("refs"))
        merged["basis"] = _merge_basis(left.get("basis"), row.get("basis"))
        if facts._same(left, merged):
            state.counts["identical"]["survey"] += 1
        else:
            surveys[unit] = merged
            state.counts["merged"]["survey"] += 1
    return surveys


def _merge_claims(
    base: Mapping[str, Any], incoming: Mapping[str, Any], state: _MergeState
) -> dict[tuple[str | None, str], dict[str, Any]]:
    claims: dict[tuple[str | None, str], dict[str, Any]] = {
        (row.get("inverter_id"), row["field"]): deepcopy(row) for row in base["claims"]
    }
    for row in incoming["claims"]:
        key = (row.get("inverter_id"), row["field"])
        if key not in claims:
            claims[key] = deepcopy(row)
            state.counts["added"]["claims"] += 1
            continue
        left = claims[key]
        merged = deepcopy(left)
        if left.get("value") != row.get("value"):
            item = _conflict(
                "CLAIM_CONFLICT", section="claims", identifier=f"{key[0] or 'station'}:{key[1]}", field="value",
                base=left, incoming=row, allow_resolution=True,
            )
            if state.resolve(item) == "incoming":
                merged["value"] = row.get("value")
        merged["refs"] = _combine_refs(left.get("refs"), row.get("refs"))
        merged["basis"] = _merge_basis(left.get("basis"), row.get("basis"))
        if facts._same(left, merged):
            state.counts["identical"]["claims"] += 1
        else:
            claims[key] = merged
            state.counts["merged"]["claims"] += 1
    return claims


def _merge_gaps(
    base: Mapping[str, Any], incoming: Mapping[str, Any], state: _MergeState
) -> dict[tuple[str, str], dict[str, Any]]:
    gaps: dict[tuple[str, str], dict[str, Any]] = {
        (row["target"], row["field"]): deepcopy(row) for row in base["gaps"]
    }
    for row in incoming["gaps"]:
        key = (row["target"], row["field"])
        if key not in gaps:
            gaps[key] = deepcopy(row)
            state.counts["added"]["gaps"] += 1
            continue
        left = gaps[key]
        merged = deepcopy(left)
        if sorted(left.get("candidates") or []) != sorted(row.get("candidates") or []):
            item = _conflict(
                "GAP_CONFLICT", section="gaps", identifier=f"{key[0]}/{key[1]}", field="candidates",
                base=left, incoming=row, allow_resolution=True,
            )
            if state.resolve(item) == "incoming":
                merged["candidates"] = deepcopy(row.get("candidates") or [])
        merged["refs"] = _combine_refs(left.get("refs"), row.get("refs"))
        merged["attempts"] = _combine_refs(left.get("attempts"), row.get("attempts"))
        merged["reason"] = _merge_basis(left.get("reason"), row.get("reason"))
        if facts._same(left, merged):
            state.counts["identical"]["gaps"] += 1
        else:
            gaps[key] = merged
            state.counts["merged"]["gaps"] += 1
    return gaps


def _merge_relations(
    base: Mapping[str, Any],
    incoming: Mapping[str, Any],
    evidence: Mapping[str, Mapping[str, Any]],
    objects: Mapping[str, Mapping[str, Any]],
    state: _MergeState,
) -> dict[str, dict[str, Any]]:
    relations: dict[str, dict[str, Any]] = {
        row["id"]: deepcopy(dict(row)) for row in base["relations"] if isinstance(row, Mapping)
    }
    relation_by_key = {
        (row.get("kind"), row.get("subject")): identifier for identifier, row in relations.items()
    }
    for row in sorted(incoming["relations"], key=lambda item: str(item.get("id"))):
        identifier = row["id"]
        missing_refs = sorted(set(facts._refs(row)) - set(evidence))
        missing_objects = sorted(_relation_object_ids(row) - set(objects))
        if missing_refs or missing_objects:
            state.conflicts.append(_conflict(
                "MISSING_DEPENDENCY", section="relations", identifier=identifier,
                incoming=row, refs=missing_refs, objects=missing_objects,
                fields=[_path("relations", identifier)],
                locations=_locations(missing_refs, evidence),
            ))
            continue
        if identifier in relations:
            left = relations[identifier]
            if left.get("kind") != row.get("kind") or left.get("subject") != row.get("subject"):
                state.conflicts.append(_conflict(
                    "RELATION_ID_CONFLICT", section="relations", identifier=identifier,
                    base=left, incoming=row,
                ))
                continue
            merged, changed, _ = _merge_relation(
                left, row, resolutions=state.resolutions, conflicts=state.conflicts,
                resolved=state.resolved, used=state.used,
            )
            if changed:
                relations[identifier] = merged
                state.counts["merged"]["relations"] += 1
            else:
                state.counts["identical"]["relations"] += 1
            continue
        key = (row.get("kind"), row.get("subject"))
        if key in relation_by_key:
            state.conflicts.append(_conflict(
                "RELATION_IDENTITY_AMBIGUOUS", section="relations", identifier=identifier,
                incoming=row, candidates=[relation_by_key[key], identifier],
                fields=[_path("relations", identifier)],
            ))
            continue
        relations[identifier] = deepcopy(row)
        relation_by_key[key] = identifier
        state.counts["added"]["relations"] += 1
    return relations


def _merge_computations(
    base: Mapping[str, Any],
    incoming: Mapping[str, Any],
    proposed: dict[str, Any],
    state: _MergeState,
) -> tuple[list[str], list[dict[str, Any]]]:
    base_computations = {row["id"]: row for row in base["computations"]}
    candidates = {identifier: deepcopy(row) for identifier, row in base_computations.items()}
    invalidated_proofs: list[dict[str, Any]] = []
    for row in sorted(incoming["computations"], key=lambda item: str(item.get("id"))):
        identifier = row["id"]
        base_row = base_computations.get(identifier)
        if base_row is None:
            invalidated_proofs.append({
                "id": identifier,
                "source": row.get("source") or "program",
                "fact_paths": list(row.get("fact_paths") or []),
                "reason": "cross_draft_computation",
                "removed": True,
            })
            continue
        if facts._same(base_row, row):
            state.counts["identical"]["computations"] += 1
            continue
        item = _conflict(
            "COMPUTATION_ID_CONFLICT", section="computations", identifier=identifier,
            base=base_row, incoming=row, allow_resolution=True,
        )
        choice = state.resolve(item)
        if choice == "incoming":
            state.conflicts.append(
                _conflict(
                    "CROSS_DRAFT_COMPUTATION",
                    section="computations",
                    identifier=identifier,
                    base=base_row,
                    incoming=row,
                )
            )
            candidates.pop(identifier, None)
            invalidated_proofs.append({
                "id": identifier,
                "source": row.get("source") or "program",
                "fact_paths": list(row.get("fact_paths") or []),
                "reason": "cross_draft_computation",
                "removed": True,
            })
        elif choice == "base":
            candidates[identifier] = deepcopy(base_row)

    scripts = _combine_refs(base.get("scripts"), incoming.get("scripts"))
    if scripts:
        proposed["scripts"] = scripts
    else:
        proposed.pop("scripts", None)
    provisional = deepcopy(proposed)
    provisional["computations"] = []
    valid_computations: list[dict[str, Any]] = []
    valid_proofs: list[str] = []
    scripts_changed = not facts._same(base.get("scripts") or [], scripts)
    for identifier in sorted(candidates):
        row = candidates[identifier]
        paths = row.get("fact_paths")
        if (
            not isinstance(paths, list)
            or not paths
            or any(not isinstance(pointer, str) for pointer in paths)
        ):
            invalidated_proofs.append({
                "id": identifier, "source": row.get("source", "program"),
                "fact_paths": [], "reason": "invalid_fact_path", "removed": True,
            })
            continue
        if scripts_changed and (row.get("source") or "program") == "program":
            invalidated_proofs.append({
                "id": identifier,
                "source": "program",
                "fact_paths": list(paths),
                "reason": "scripts_changed",
                "removed": True,
            })
            continue
        changed_paths: set[str] = set()
        for pointer in paths:
            previous = facts._fact_state(base, pointer, {})
            current = facts._fact_state(provisional, pointer, {})
            if previous is None or current is None or not facts._same(previous, current):
                changed_paths.add(pointer)
        if not changed_paths:
            valid_computations.append(deepcopy(row))
            valid_proofs.append(identifier)
        else:
            invalidated_proofs.append({
                "id": identifier,
                "source": row.get("source", "program"),
                "fact_paths": sorted(changed_paths) or list(paths),
                "reason": "fact_dependency_changed" if changed_paths else "invalid_fact_path",
                "removed": True,
            })
    proposed["computations"] = sorted(valid_computations, key=lambda row: row["id"])
    return valid_proofs, invalidated_proofs


def _merge_documents(
    base_value: Any,
    incoming_value: Any,
    *,
    expected_base_digest: str | None = None,
    expected_incoming_digest: str | None = None,
    expected_units: Iterable[str] | None = None,
    resolutions: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    base, incoming = _doc(base_value), _doc(incoming_value)
    proposed = deepcopy(base)
    state = _MergeState(dict(resolutions or {}))
    base_digest, incoming_digest = _merge_preflight(
        base, incoming, expected_base_digest=expected_base_digest,
        expected_incoming_digest=expected_incoming_digest, state=state,
    )
    if state.conflicts:
        report = _merge_report(
            base, incoming, proposed, state.counts, state.conflicts, state.resolved,
            base_digest, incoming_digest, expected_units, base_value, incoming_value,
        )
        return proposed, report

    evidence = _merge_evidence(base, incoming, state)
    proposed["evidence"] = sorted(evidence.values(), key=lambda row: row["id"])
    objects = _merge_objects(base, incoming, evidence, state)
    proposed["objects"] = sorted(objects.values(), key=lambda row: row["id"])
    proposed["survey"] = sorted(
        _merge_surveys(base, incoming, state).values(), key=lambda row: row["unit_id"]
    )
    proposed["claims"] = sorted(
        _merge_claims(base, incoming, state).values(),
        key=lambda row: (str(row.get("inverter_id") or ""), str(row.get("field"))),
    )
    proposed["gaps"] = sorted(
        _merge_gaps(base, incoming, state).values(),
        key=lambda row: (row["target"], row["field"]),
    )
    proposed["relations"] = sorted(
        _merge_relations(base, incoming, evidence, objects, state).values(),
        key=lambda row: row["id"],
    )
    valid_proofs, invalidated_proofs = _merge_computations(base, incoming, proposed, state)
    proposed = _record_sort(proposed)

    for key in sorted(set(state.resolutions) - state.used):
        state.conflicts.append(_conflict(
            "INVALID_RESOLUTION", section="resolutions", identifier=key,
            fields=[_path("resolutions", key)], incoming=state.resolutions[key],
            candidates=["base", "incoming"],
        ))
    report = _merge_report(
        base, incoming, proposed, state.counts, state.conflicts, state.resolved,
        base_digest, incoming_digest, expected_units, base_value, incoming_value,
        valid_proofs, invalidated_proofs,
    )
    return proposed, report
def _merge_report(
    base: Mapping[str, Any],
    incoming: Mapping[str, Any],
    proposed: Mapping[str, Any],
    counts: Mapping[str, Mapping[str, int]],
    conflicts: list[dict[str, Any]],
    resolved: list[dict[str, Any]],
    base_digest: str,
    incoming_digest: str,
    expected_units: Iterable[str] | None,
    base_value: Any,
    incoming_value: Any,
    valid_proofs: Iterable[str] | None = None,
    invalidated_proofs: Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    changes = _change_report(base, proposed)
    issues = _check_doc(proposed)
    hard = [row for row in issues if row["code"] not in _SOFT_CODES]
    pending = [row for row in issues if row["code"] in _SOFT_CODES]
    result_digest = facts.digest(proposed)
    applicable = not conflicts and not hard
    tasks = {row["id"]: row for row in changes["affected_tasks"]}
    computation_rows = {
        row["id"]: row
        for row in (*base["computations"], *incoming["computations"], *proposed["computations"])
    }
    for item in invalidated_proofs or ():
        if item["id"] in tasks:
            continue
        row = computation_rows.get(item["id"])
        tasks[item["id"]] = facts._task(
            item["id"], row, item["reason"], item.get("fact_paths") or [], bool(item.get("removed"))
        )
    task_rows = [tasks[key] for key in sorted(tasks)]
    reported_invalidated = list(invalidated_proofs or ())
    reported_paths = set(changes["paths"]["changed"])
    invalidated_paths = set(changes["paths"]["invalidated"])
    reported_task_ids = {row["id"] for row in changes["affected_tasks"]}
    for row in task_rows:
        if row["id"] in reported_task_ids:
            continue
        reported_paths.update(row["fact_paths"])
        invalidated_paths.update(row["fact_paths"])
    changes["affected_tasks"] = task_rows
    changes["paths"] = {"changed": sorted(reported_paths), "invalidated": sorted(invalidated_paths)}
    changes["required_steps"] = facts._required_steps(task_rows, proposed, changes["paths"]["changed"])
    return {
        "applicable": applicable,
        "status": "conflict" if not applicable else "no_change" if base_digest == result_digest else "ready",
        "base_digest": base_digest,
        "incoming_digest": incoming_digest,
        "result_digest": result_digest,
        "counts": {**deepcopy(dict(counts)), "conflicts": len(conflicts)},
        "added": deepcopy(counts["added"]),
        "identical": deepcopy(counts["identical"]),
        "merged": deepcopy(counts["merged"]),
        "conflicts": conflicts,
        "resolved_conflicts": resolved,
        "proofs": {
            "valid": sorted(valid_proofs or ()),
            "invalidated": reported_invalidated,
        },
        "affected": changes["affected"],
        "affected_paths": changes["paths"]["changed"],
        "affected_tasks": task_rows,
        "required_steps": changes["required_steps"],
        "paths": changes["paths"],
        "scope": changes["scope"],
        "support": changes["support"],
        "deleted": changes["deleted"],
        "unresolved": changes["unresolved"],
        "subject_rebinding": changes["subject_rebinding"],
        "competition": changes["competition"],
        "field_changes": _changed_fields(changes),
        "changes": changes,
        "checks": {"hard": hard, "pending": pending, "issues": issues},
        "coverage": _coverage(proposed, expected_units, base_value, incoming_value),
    }


def preview_merge(
    base: Any,
    incoming: Any,
    *,
    expected_base_digest: str | None = None,
    expected_incoming_digest: str | None = None,
    expected_units: Iterable[str] | None = None,
    resolutions: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Preview a merge without changing either input."""
    _, report = _merge_documents(
        base, incoming, expected_base_digest=expected_base_digest,
        expected_incoming_digest=expected_incoming_digest, expected_units=expected_units,
        resolutions=resolutions,
    )
    return report


def apply_merge(
    base: Any,
    incoming: Any,
    *,
    expected_base_digest: str | None = None,
    expected_incoming_digest: str | None = None,
    expected_units: Iterable[str] | None = None,
    resolutions: Mapping[str, str] | None = None,
) -> tuple[facts.FactsDraft, dict[str, Any]]:
    """Return an adopted copy, refusing stale inputs or unresolved conflicts."""
    proposed, report = _merge_documents(
        base, incoming, expected_base_digest=expected_base_digest,
        expected_incoming_digest=expected_incoming_digest, expected_units=expected_units,
        resolutions=resolutions,
    )
    if not report["applicable"]:
        stale = {row["code"] for row in report["conflicts"]} & {
            "BASE_DIGEST_MISMATCH", "INCOMING_DIGEST_MISMATCH"
        }
        error_type = StaleDraftError if stale else MergeConflictError
        codes = sorted({row["code"] for row in report["conflicts"]} | {row["code"] for row in report["checks"]["hard"]})
        raise error_type(f"Merge refused: {', '.join(codes)}", report)
    inventory = getattr(base, "_inventory", None)
    draft = facts.FactsDraft(proposed, _inventory=inventory)
    draft.last_change = _change_report(_doc(base), proposed)
    draft.last_invalidated = deepcopy(report["proofs"]["invalidated"])
    return draft, report


def _relation_context(doc: Mapping[str, Any], operation: Mapping[str, Any]) -> tuple[str | None, str | None]:
    key = operation.get("relation")
    if not isinstance(key, str):
        return None, None
    kind = operation.get("kind")
    matches = [
        row for row in doc.get("relations", [])
        if isinstance(row, Mapping)
        and (row.get("id") == key or row.get("subject") == key)
        and (kind is None or row.get("kind") == kind)
    ]
    if len(matches) == 1:
        return matches[0].get("id"), matches[0].get("kind")
    return key, None


def _error_code(error: Exception) -> str:
    message = str(error)
    if isinstance(error, KeyError):
        if "Unknown evidence" in message:
            return "UNKNOWN_EVIDENCE"
        if "Unknown gap" in message:
            return "UNKNOWN_GAP"
        return "UNKNOWN_TARGET"
    for code in ("INVALID_TARGET", "INVALID_MEMBER", "INVALID_SERIES_ORDER"):
        if code in message:
            return code
    if "Unsupported revision operation" in message:
        return "UNSUPPORTED_OPERATION"
    if "Ambiguous" in message:
        return "AMBIGUOUS_TARGET"
    if any(phrase in message for phrase in ("refs are required", "attempts are required", "reason is required")):
        return "MISSING_FIELD"
    if "duplicate" in message:
        return "DUPLICATE_VALUE"
    if any(phrase in message for phrase in ("has no current", "must be", "must contain", "is not valid")):
        return "INVALID_VALUE"
    return "INVALID_OPERATION"


def _operation_error(
    doc: Mapping[str, Any], operation: Mapping[str, Any], index: int, error: Exception
) -> dict[str, Any]:
    relation_id, relation_type = _relation_context(doc, operation)
    field = operation.get("field")
    name = operation.get("op")
    pointer = None
    if name in {"replace_gap", "remove_gap"} and operation.get("target") is not None:
        target_relation, target_type = _relation_context(
            doc, {"relation": operation.get("target"), "kind": operation.get("kind")}
        )
        relation_id, relation_type = target_relation, target_type
        if field is not None:
            pointer = f"/gaps/{_esc(str(operation.get('target')))}/{_esc(str(field))}"
    elif relation_id is not None and field is not None:
        pointer = _path("relations", str(relation_id), str(field))
    elif name == "update_evidence" and operation.get("id") is not None:
        identifier = str(operation["id"])
        pointer = _path("evidence", identifier)
        if field is not None:
            pointer += "/" + _esc(str(field))
    refs = operation.get("refs")
    if not isinstance(refs, list):
        refs = []
    evidence: dict[str, Mapping[str, Any]] = {}
    for row in doc.get("evidence", []):
        if isinstance(row, Mapping) and isinstance(row.get("id"), str):
            evidence[row["id"]] = row
    code = _error_code(error)
    return {
        "issue_id": "OP-" + facts._fingerprint([index, code, operation.get("op"), relation_id, field])[:16],
        "code": code,
        "severity": "blocking",
        "operation": index,
        "op": operation.get("op"),
        "targets": [value for value in (operation.get("relation"), relation_id, operation.get("target"), operation.get("id")) if isinstance(value, str)],
        "fields": [pointer] if pointer else [],
        "refs": refs,
        "relation_type": relation_type,
        "relation_id": relation_id,
        "error_reason": code,
        "reason": str(error),
        "locations": _locations(refs, evidence),
    }


def _apply_operation(doc: facts.FactsDraft, operation: Mapping[str, Any]) -> None:
    if not isinstance(operation, Mapping):
        raise TypeError("revision operation must be an object")
    name = operation.get("op")
    if name == "replace_field":
        relation = doc.relation(str(operation.get("relation")), kind=operation.get("kind"))
        kwargs = {}
        for key in ("value", "refs", "basis", "method", "direction", "edges"):
            if key in operation:
                kwargs[key] = operation[key]
        relation.replace(str(operation.get("field")), **kwargs)
        return
    if name == "set_unresolved":
        relation = doc.relation(str(operation.get("relation")), kind=operation.get("kind"))
        field = str(operation.get("field"))
        kwargs = {"value": None}
        for key in ("refs", "basis", "method", "direction"):
            if key in operation:
                kwargs[key] = operation[key]
        relation.replace(field, **kwargs)
        gap = operation.get("gap")
        if gap is not None:
            if not isinstance(gap, Mapping):
                raise TypeError("gap must be an object")
            gap_refs = gap.get("refs", operation.get("refs"))
            if not isinstance(gap_refs, list) or not gap_refs:
                raise ValueError("gap refs are required")
            gap_candidates = gap.get("candidates", [])
            if not isinstance(gap_candidates, list):
                raise TypeError("gap candidates must be a list")
            gap_attempts = gap.get("attempts")
            if not isinstance(gap_attempts, list) or not gap_attempts:
                raise ValueError("gap attempts are required")
            gap_reason = gap.get("reason")
            if not isinstance(gap_reason, str) or not gap_reason.strip():
                raise ValueError("gap reason is required")
            doc.replace_gap(
                str(gap.get("target", relation.relation_id)),
                str(gap.get("field", field)),
                gap_refs,
                gap_candidates,
                gap_attempts,
                gap_reason,
            )
        return
    if name == "update_evidence":
        identifier = operation.get("id")
        if not isinstance(identifier, str):
            raise ValueError("update_evidence requires id")
        kwargs = {
            key: operation[key]
            for key in ("unit_id", "bbox", "observation", "seqnos", "entity_handles")
            if key in operation
        }
        doc.update_evidence(identifier, **kwargs)
        return
    if name == "replace_gap":
        gap_refs = operation.get("refs")
        gap_candidates = operation.get("candidates", [])
        gap_attempts = operation.get("attempts")
        gap_reason = operation.get("reason")
        if not isinstance(gap_refs, list) or not gap_refs:
            raise ValueError("gap refs are required")
        if not isinstance(gap_candidates, list):
            raise TypeError("gap candidates must be a list")
        if not isinstance(gap_attempts, list) or not gap_attempts:
            raise ValueError("gap attempts are required")
        if not isinstance(gap_reason, str) or not gap_reason.strip():
            raise ValueError("gap reason is required")
        doc.replace_gap(
            str(operation.get("target")), str(operation.get("field")), gap_refs,
            gap_candidates, gap_attempts, gap_reason,
        )
        return
    if name == "remove_gap":
        doc.remove_gap(str(operation.get("target")), str(operation.get("field")))
        return
    raise ValueError(f"Unsupported revision operation: {name!r}")


def _progress(doc: Mapping[str, Any]) -> dict[str, int]:
    confirmed = unresolved = fields = 0
    for row in doc.get("relations", []):
        if not isinstance(row, Mapping):
            continue
        for field in _FIELD_KINDS:
            value = row.get(field)
            if not isinstance(value, Mapping):
                continue
            fields += 1
            if value.get("status") == "confirmed" and value.get("value") is not None:
                confirmed += 1
            else:
                unresolved += 1
    return {"fields": fields, "confirmed": confirmed, "unresolved": unresolved}


def _review_revision(
    draft: Any,
    operations: Sequence[Mapping[str, Any]],
    *,
    expected_digest: str | None,
) -> tuple[facts.FactsDraft, dict[str, Any]]:
    base = _doc(draft)
    base_digest = facts.digest(base)
    base_issues = _check_doc(base)
    if expected_digest is not None and expected_digest != base_digest:
        error = {
            "issue_id": "OP-STALE",
            "code": "STALE_DRAFT",
            "severity": "blocking",
            "fields": ["/base_digest"],
            "reason": "Base draft digest differs from expected_digest",
        }
        report = _revision_report(base, base, base_digest, [error], base_issues, [], {"invalidated": []})
        return facts.FactsDraft(base, _inventory=getattr(draft, "_inventory", None)), report

    proposed = facts.FactsDraft(base, _inventory=getattr(draft, "_inventory", None))
    operation_errors: list[dict[str, Any]] = []
    with proposed.batch():
        for index, operation in enumerate(operations):
            before = proposed._data_copy()
            try:
                _apply_operation(proposed, operation)
            except (KeyError, TypeError, ValueError) as error:
                proposed._doc = before
                operation_errors.append(_operation_error(before, operation, index, error))
    proposed_doc = proposed.to_dict()
    introduced = [
        issue for issue in _check_doc(proposed_doc)
        if (issue["code"], facts._dump(issue["targets"]), facts._dump(issue["fields"])) not in {
            (row["code"], facts._dump(row["targets"]), facts._dump(row["fields"])) for row in base_issues
        }
    ]
    blocking = [row for row in introduced if row["code"] not in {"COMPUTED_WITHOUT_PROOF"}]
    errors = operation_errors + blocking
    proofs = {
        "valid": [row["id"] for row in proposed_doc["computations"]],
        "invalidated": deepcopy(proposed.last_invalidated),
    }
    report = _revision_report(base, proposed_doc, base_digest, errors, base_issues, blocking, proofs)
    return proposed, report


def _revision_report(
    base: Mapping[str, Any],
    proposed: Mapping[str, Any],
    base_digest: str,
    errors: list[dict[str, Any]],
    base_issues: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    proofs: Mapping[str, Any],
) -> dict[str, Any]:
    changes = _change_report(base, proposed)
    after_issues = _check_doc(proposed)
    remaining = {
        (row["code"], facts._dump(row["targets"]), facts._dump(row["fields"]))
        for row in after_issues
    }
    resolved = [
        row for row in base_issues
        if (row["code"], facts._dump(row["targets"]), facts._dump(row["fields"])) not in remaining
    ]
    applicable = not errors
    result = {
        "applicable": applicable,
        "status": "ready" if applicable else "conflict",
        "base_digest": base_digest,
        "result_digest": facts.digest(proposed),
        "operations": len(errors),
        "changed": not facts._same(base, proposed),
        "changes": changes,
        "affected": changes["affected"],
        "affected_paths": changes["paths"]["changed"],
        "affected_tasks": changes["affected_tasks"],
        "required_steps": changes["required_steps"],
        "paths": changes["paths"],
        "scope": changes["scope"],
        "support": changes["support"],
        "deleted": changes["deleted"],
        "unresolved": changes["unresolved"],
        "subject_rebinding": changes["subject_rebinding"],
        "competition": changes["competition"],
        "field_changes": _changed_fields(changes),
        "proofs": deepcopy(dict(proofs)),
        "progress": {"before": _progress(base), "after": _progress(proposed)},
        "checks": {
            "base_issues": base_issues,
            "issues": after_issues,
            "introduced": conflicts,
        },
        "conflicts_added": conflicts,
        "conflicts_removed": resolved,
        "conflicts": conflicts,
        "errors": errors,
        "diagnostics": facts.diagnostics(
            {"issues": errors, "blocking": [row["code"] for row in errors], "not_checked": []},
            doc=proposed,
            limit=3,
        ),
    }
    return result


def preview_revision(
    draft: Any,
    operations: Sequence[Mapping[str, Any]],
    *,
    expected_digest: str | None = None,
) -> dict[str, Any]:
    """Preview an atomic revision batch without changing the input draft."""
    _, report = _review_revision(draft, operations, expected_digest=expected_digest)
    return report


def apply_revision(
    draft: Any,
    operations: Sequence[Mapping[str, Any]],
    *,
    expected_digest: str | None = None,
) -> tuple[facts.FactsDraft, dict[str, Any]]:
    """Adopt a revision batch only when the base digest and all checks pass."""
    proposed, report = _review_revision(draft, operations, expected_digest=expected_digest)
    if not report["applicable"]:
        if any(row["code"] == "STALE_DRAFT" for row in report["errors"]):
            raise StaleDraftError("Revision refused: base draft changed", report)
        raise RevisionError("Revision refused", report)
    proposed.last_change = _change_report(_doc(draft), proposed.to_dict())
    proposed.last_invalidated = deepcopy(report["proofs"]["invalidated"])
    return proposed, report
