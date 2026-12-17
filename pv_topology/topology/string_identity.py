"""Stable string identities that do not depend on business labels."""

from __future__ import annotations

from collections.abc import Mapping, MutableMapping
import hashlib
import json
from typing import Any


_UID_LENGTH = 32
_SCOPE_FIELDS = (
    "source_id", "unit_id", "page", "layout", "layer", "coordinate_frame",
)
_HANDLE_FIELDS = (
    "entity_handles", "source_entity_handles", "source_line_handle", "terminal_handles",
)
_CONTENT_FALLBACK_FIELDS = frozenset({
    "string_id", "string_uid", "label_text", "group_id", "status",
    "direction_basis", "direction_evidence", "trace_evidence", "continuations",
    "original_string_id", "electrical_assignment", "inverter_claims", "count_claims",
    "expected_count", "mppt", "terminal", "inverter_id",
})


def _json_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {
            str(key): _json_value(item)
            for key, item in sorted(value.items(), key=lambda pair: str(pair[0]))
        }
    if isinstance(value, (list, tuple)):
        return [_json_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted(
            (_json_value(item) for item in value),
            key=lambda item: json.dumps(item, ensure_ascii=False, sort_keys=True),
        )
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _canonical(value: Any) -> str:
    return json.dumps(
        _json_value(value), ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False,
    )


def _unique_sorted(values: list[Any]) -> list[Any]:
    unique = {_canonical(item): item for item in values}
    return [unique[key] for key in sorted(unique)]


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return list(value)
    return [value]


def _scope(reference: Mapping[str, Any], region_id: str) -> dict[str, Any]:
    scope: dict[str, Any] = {}
    reference_region = reference.get("region_id")
    effective_region = region_id if region_id not in (None, "") else reference_region
    if effective_region not in (None, ""):
        scope["region_id"] = _json_value(effective_region)
    if reference_region not in (None, "") and reference_region != effective_region:
        scope["source_region_id"] = _json_value(reference_region)
    for field in _SCOPE_FIELDS:
        if reference.get(field) is not None:
            scope[field] = _json_value(reference[field])
    return scope


def _handles(container: Mapping[str, Any]) -> list[Any]:
    handles = []
    for field in _HANDLE_FIELDS:
        for item in _as_list(container.get(field)):
            if item is not None:
                handles.append(_json_value(item))
    return handles


def _source_anchor(route: Mapping[str, Any], region_id: str) -> dict[str, Any] | None:
    source_ref = route.get("source_ref")
    primary = source_ref if isinstance(source_ref, Mapping) else None
    refs: list[Mapping[str, Any]] = []
    seen: set[str] = set()
    candidates = [primary] if primary is not None else []
    candidates.extend(ref for ref in route.get("source_refs") or [] if isinstance(ref, Mapping))
    for reference in candidates:
        key = _canonical(reference)
        if key in seen:
            continue
        seen.add(key)
        refs.append(reference)

    anchors: list[dict[str, Any]] = []

    def add_anchor(reference, *, primary_anchor, handles, seqnos, path_items):
        if not (handles or seqnos or path_items):
            return
        item: dict[str, Any] = {"scope": _scope(reference, region_id)}
        if primary_anchor:
            item["primary"] = True
        if handles:
            item["handles"] = _unique_sorted(handles)
        if seqnos:
            item["seqnos"] = _unique_sorted(seqnos)
        if path_items:
            item["path_items"] = _unique_sorted(path_items)
        anchors.append(item)

    route_handles = _handles(route)
    if primary is None and route_handles:
        add_anchor({}, primary_anchor=True, handles=route_handles, seqnos=[], path_items=[])
    for index, reference in enumerate(refs):
        is_primary = index == 0 and primary is not None
        handles = _handles(reference)
        if is_primary:
            handles = [*route_handles, *handles]
        add_anchor(
            reference,
            primary_anchor=is_primary,
            handles=handles,
            seqnos=[_json_value(item) for item in _as_list(reference.get("seqnos")) if item is not None],
            path_items=[_json_value(item) for item in _as_list(reference.get("path_items")) if item is not None],
        )
    if not anchors:
        return None
    unique = {_canonical(item): item for item in anchors}
    anchor: dict[str, Any] = {
        "kind": "source",
        "refs": [unique[key] for key in sorted(unique)],
    }
    if primary is not None:
        anchor["primary_scope"] = _scope(primary, region_id)
    return anchor


def derive_string_uid(
    route: Mapping[str, Any],
    *,
    region_id: str,
    fallback_key: str | int | None = None,
) -> str:
    """Return a deterministic string identity independent of its business label."""
    existing = route.get("string_uid")
    if isinstance(existing, str) and existing.strip():
        return existing
    anchor = _source_anchor(route, region_id)
    if anchor is None:
        route_id = route.get("route_id")
        if isinstance(route_id, str) and route_id:
            anchor = {"kind": "route", "region_id": region_id, "route_id": route_id}
        elif fallback_key is not None:
            anchor = {
                "kind": "fallback", "region_id": region_id,
                "fallback_key": _json_value(fallback_key),
            }
        else:
            content = {
                key: value for key, value in route.items()
                if key not in _CONTENT_FALLBACK_FIELDS
            }
            anchor = {"kind": "content", "region_id": region_id, "route": content}
    digest = hashlib.sha256(_canonical(anchor).encode("utf-8")).hexdigest()[:_UID_LENGTH]
    return f"str_{digest}"


def ensure_string_uid(
    route: MutableMapping[str, Any],
    *,
    region_id: str,
    fallback_key: str | int | None = None,
) -> str:
    """Return the route's stable string identity and write it back when missing."""
    uid = derive_string_uid(route, region_id=region_id, fallback_key=fallback_key)
    if route.get("string_uid") != uid:
        route["string_uid"] = uid
    return uid
