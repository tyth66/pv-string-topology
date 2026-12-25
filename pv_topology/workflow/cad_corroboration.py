"""Corroborate CAD and PDF observations with explicit provenance grouping."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
import json
from typing import Any


CAD_CORROBORATION_RULES = "cad-corroboration/1"

_PROVENANCE_ALIASES = {
    "origin": ("origin_sha256", "original_sha256", "origin_fingerprint"),
    "converted": ("converted_sha256", "conversion_sha256"),
    "content": ("content_fingerprint", "fingerprint", "file_sha256"),
    "lineage": ("lineage", "lineage_id", "engine_lineage"),
}


class _UnionFind:
    def __init__(self, size: int) -> None:
        self.parent = list(range(size))

    def find(self, value: int) -> int:
        while self.parent[value] != value:
            self.parent[value] = self.parent[self.parent[value]]
            value = self.parent[value]
        return value

    def union(self, left: int, right: int) -> None:
        left_root, right_root = self.find(left), self.find(right)
        if left_root != right_root:
            self.parent[right_root] = left_root


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _scope_key(value: Any) -> str | None:
    if not isinstance(value, Mapping) or not value:
        return None
    return _canonical(dict(value))


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _provenance_tokens(record: Mapping[str, Any]) -> set[str]:
    tokens: set[str] = set()
    for namespace, keys in _PROVENANCE_ALIASES.items():
        for key in keys:
            value = _text(record.get(key))
            if value is not None:
                tokens.add(f"{namespace}:{value}")
    nested = record.get("provenance")
    if isinstance(nested, Mapping):
        for namespace, keys in _PROVENANCE_ALIASES.items():
            for key in keys:
                value = _text(nested.get(key))
                if value is not None:
                    tokens.add(f"{namespace}:{value}")
    return tokens


def _group_records(records: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    count = len(records)
    parent = _UnionFind(count)
    token_owner: dict[str, int] = {}
    tokens_by_record: list[list[str]] = []
    for index, record in enumerate(records):
        tokens = sorted(_provenance_tokens(record))
        tokens_by_record.append(tokens)
        for token in tokens:
            if token in token_owner:
                parent.union(index, token_owner[token])
            else:
                token_owner[token] = index
    members: dict[int, list[int]] = defaultdict(list)
    for index in range(count):
        members[parent.find(index)].append(index)
    groups: list[dict[str, Any]] = []
    duplicate_groups: list[dict[str, Any]] = []
    for root, indices in sorted(members.items(), key=lambda item: min(item[1])):
        shared = sorted(set.intersection(*(set(tokens_by_record[index]) for index in indices))) \
            if len(indices) > 1 else []
        group = dict(
            group_id=f"provenance:{root}",
            evidence_ids=[str(records[index].get("evidence_id", index)) for index in indices],
            shared_tokens=shared,
            count=len(indices),
        )
        groups.append(group)
        if len(indices) > 1:
            duplicate_groups.append(group)
    return groups, duplicate_groups


def corroborate(records: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Compare CAD/PDF observations after subject, scope and provenance checks."""
    normalized = [dict(record) for record in records]
    by_subject: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for record in normalized:
        subject = _text(record.get("subject"))
        if subject is not None:
            by_subject[subject.casefold()].append(record)

    subject_conflicts: list[dict[str, Any]] = []
    conflicted_subjects: dict[str, list[str]] = {}
    for subject_key, subject_records in by_subject.items():
        physical = sorted({
            value for record in subject_records
            if (value := _text(record.get("physical_subject"))) is not None
        })
        if len(physical) > 1:
            conflicted_subjects[subject_key] = physical
            subject_conflicts.append(dict(
                subject=next(
                    str(record["subject"]) for record in subject_records
                    if _text(record.get("subject")) is not None
                ),
                physical_subjects=physical,
            ))

    fields: list[dict[str, Any]] = []
    groups_out: list[dict[str, Any]] = []
    duplicates: list[dict[str, Any]] = []
    by_field: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for record in normalized:
        subject = _text(record.get("subject"))
        field = _text(record.get("field"))
        if subject is not None and field is not None:
            by_field[(subject.casefold(), field)].append(record)

    for (subject_key, field), field_records in sorted(by_field.items()):
        subject = next(
            str(record["subject"]) for record in field_records
            if _text(record.get("subject")) is not None
        )
        groups, duplicates_for_field = _group_records(field_records)
        for group in groups:
            groups_out.append(dict(field=field, subject=subject, **group))
        if duplicates_for_field:
            duplicates.extend(dict(field=field, subject=subject, **group)
                             for group in duplicates_for_field)

        missing_subject = any(_text(record.get("physical_subject")) is None for record in field_records)
        missing_scope = any(_scope_key(record.get("scope")) is None for record in field_records)
        if subject_key in conflicted_subjects:
            fields.append(dict(
                subject=subject,
                field=field,
                status="unverifiable",
                independent_groups=len(groups),
                reason="subject_conflict",
                physical_subjects=conflicted_subjects[subject_key],
                evidence_ids=[str(record.get("evidence_id", index))
                              for index, record in enumerate(field_records)],
                groups=groups,
            ))
            continue
        if missing_subject:
            fields.append(dict(
                subject=subject, field=field, status="unverifiable",
                independent_groups=0, reason="missing_subject",
                evidence_ids=[str(record.get("evidence_id", index))
                              for index, record in enumerate(field_records)],
                groups=groups,
            ))
            continue
        if missing_scope:
            fields.append(dict(
                subject=subject, field=field, status="unverifiable",
                independent_groups=0, reason="missing_scope",
                evidence_ids=[str(record.get("evidence_id", index))
                              for index, record in enumerate(field_records)],
                groups=groups,
            ))
            continue

        supported = [record for record in field_records if record.get("status") == "supported"]
        if not supported:
            fields.append(dict(
                subject=subject, field=field, status="unverifiable",
                independent_groups=0, reason="insufficient_supported_evidence",
                evidence_ids=[str(record.get("evidence_id", index))
                              for index, record in enumerate(field_records)],
                groups=groups,
            ))
            continue
        supported_groups, _ = _group_records(supported)
        values: dict[str, Any] = {}
        for record in supported:
            values.setdefault(_canonical(record.get("value")), record.get("value"))
        scopes = sorted({scope for record in supported if (scope := _scope_key(record.get("scope"))) is not None})
        common = dict(
            subject=subject,
            field=field,
            scopes=[json.loads(scope) for scope in scopes],
            evidence_ids=[str(record.get("evidence_id", index))
                          for index, record in enumerate(field_records)],
            kinds=sorted({str(record.get("kind") or "unknown") for record in field_records}),
            groups=groups,
        )
        if len(values) > 1:
            fields.append(dict(
                **common,
                status="conflict",
                independent_groups=len(supported_groups),
                values=list(values.values()),
                reason="value_conflict",
            ))
        elif len(supported_groups) < 2:
            fields.append(dict(
                **common,
                status="unverifiable",
                independent_groups=len(supported_groups),
                value=next(iter(values.values()), None),
                reason="requires_independent_evidence",
            ))
        else:
            fields.append(dict(
                **common,
                status="supported",
                independent_groups=len(supported_groups),
                value=next(iter(values.values())),
                reason=None,
            ))

    fields.sort(key=lambda item: (item["subject"].casefold(), item["field"]))
    return dict(
        rules=CAD_CORROBORATION_RULES,
        groups=groups_out,
        fields=fields,
        duplicates=duplicates,
        subject_conflicts=subject_conflicts,
    )
