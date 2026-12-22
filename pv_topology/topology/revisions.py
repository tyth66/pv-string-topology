"""Structured, evidence-backed revisions over business intermediate objects.

Revisions wrap the existing corrections contract. They keep stable identity,
base/dependency bindings, supersede/revoke history and invalidation feedback
while keeping plan.changes as the flat correction list consumed downstream.
"""
from typing import Any

from copy import deepcopy

from pv_topology.extract.region_extraction import fingerprint
from pv_topology.topology.artifact_targets import artifact_address, artifact_key
from pv_topology.topology.corrections import (
    apply_module_update, normalize_changes, stored_change_key, update_changes,
)
from pv_topology.topology.string_identity import derive_string_uid


REVISION_ACTIONS = frozenset({"propose", "supersede", "revoke"})
REVISION_TARGET_KINDS = frozenset({
    "module", "label", "route", "access_row", "electrical", "continuation", "unresolved", "artifact",
})

_VOLATILE_FIELDS = frozenset({
    "reused", "schema_version", "content_digest", "glyph_review", "outline_review",
    "physical_id", "transform", "registration", "calibration",
})
_REVISION_FIELDS = frozenset({
    "revision_id", "action", "target", "change", "replaces",
    "base", "base_digest", "depends_on", "basis", "source_ref",
})
_HISTORY_FIELDS = (_REVISION_FIELDS - {"base"}) | frozenset({
    "status", "effective_targets", "expected_digest", "dependency_digests",
    "base_ref", "content", "applied_changes", "restore", "base_objects",
    "post_objects", "invalidated", "superseded_by", "revoked_by",
})
_ADDRESS_FIELDS = {
    "module": (("region_id",), ("module_id", "module_uid", "route_id", "string_uid")),
    "label": (("region_id",), ("route_id", "string_uid")),
    "route": (("region_id",), ("route_id", "string_uid")),
    "access_row": (("region_id", "row_id"), ()),
    "electrical": (("region_id",), ("route_id", "string_uid")),
    "continuation": ((), ("region_id", "from_route_id", "from_string_uid", "to_route_id", "to_string_uid")),
    "unresolved": (("issue_id",), ()),
}
_LABEL_FIELDS = (
    "string_id", "group_id", "label_text", "expected_count", "declared_module_count",
    "status", "label_status", "evidence", "basis", "match_evidence", "source_ref",
    "source_refs", "inverter_id", "inverter_status", "inverter_basis",
    "mppt", "mppt_status", "mppt_basis", "terminal", "terminal_status", "terminal_basis",
    "electrical_assignment", "inverter_claims", "count_claims", "access_row_correction_ids",
)
_ELECTRICAL_FIELDS = (
    "region_id", "route_id", "string_id", "string_uid",
    "inverter_id", "inverter_status", "inverter_basis",
    "mppt", "mppt_status", "mppt_basis",
    "terminal", "terminal_status", "terminal_basis",
    "electrical_assignment", "inverter_claims", "access_row_correction_ids",
)
_OBJECT_KINDS = ("module", "route", "label", "access_row", "electrical", "issue")
_FORBIDDEN_CHANGE_KEYS = frozenset({
    "cache", "cache_key", "cache_root", "acceptance", "accepted", "original",
    "original_sha256", "source_sha256", "drawing_sha256", "sha256",
})


def _clean(value):
    if isinstance(value, dict):
        return {key: _clean(item) for key, item in value.items() if key not in _VOLATILE_FIELDS}
    if isinstance(value, list):
        return [_clean(item) for item in value]
    return value


def _reject_forbidden_change_keys(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in _FORBIDDEN_CHANGE_KEYS:
                raise ValueError(f"A revision change may not set {key!r}.")
            _reject_forbidden_change_keys(item)
    elif isinstance(value, list):
        for item in value:
            _reject_forbidden_change_keys(item)


def _digest(value):
    return fingerprint(_clean(value))


def _region_of(value, default=None):
    if isinstance(value, dict):
        region_id = value.get("region_id")
        if isinstance(region_id, str) and region_id:
            return region_id
        source_ref = value.get("source_ref")
        if isinstance(source_ref, dict) and isinstance(source_ref.get("region_id"), str):
            return source_ref["region_id"] or default
    return default


def _normalize_address(value, *, allow_digest=False, label="target"):
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be an object.")
    kind = value.get("kind")
    if kind not in REVISION_TARGET_KINDS:
        raise ValueError(f"{label}.kind must be one of {sorted(REVISION_TARGET_KINDS)}.")
    if kind == "artifact":
        return artifact_address(value, allow_digest=allow_digest)
    required, optional = _ADDRESS_FIELDS[kind]
    allowed = {"kind", *required, *optional}
    if allow_digest:
        allowed.add("digest")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unsupported fields: {extra}.")
    result = {"kind": kind}
    for field in required:
        item = value.get(field)
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label}.{field} must be a non-empty string.")
        result[field] = item
    for field in optional:
        item = value.get(field)
        if item is None:
            continue
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{label}.{field} must be a non-empty string.")
        result[field] = item
    if kind == "module" and not (result.get("module_id") or result.get("module_uid")):
        raise ValueError(f"{label} requires module_id or module_uid.")
    if kind in ("label", "route") and not (result.get("route_id") or result.get("string_uid")):
        raise ValueError(f"{label} requires route_id or string_uid.")
    if kind == "continuation":
        for side in ("from", "to"):
            if not (result.get(f"{side}_route_id") or result.get(f"{side}_string_uid")):
                raise ValueError(f"{label}.{side} requires route_id or string_uid.")
        if result.get("from_route_id") and result.get("from_route_id") == result.get("to_route_id"):
            raise ValueError(f"{label} must name two different routes.")
        if (result.get("from_string_uid") and result.get("from_string_uid") == result.get("to_string_uid")
                and not result.get("from_route_id") and not result.get("to_route_id")):
            raise ValueError(f"{label} must name two different routes.")
    if allow_digest and "digest" in value:
        digest = value["digest"]
        if not isinstance(digest, str) or not digest:
            raise ValueError(f"{label}.digest must be a non-empty string.")
        result["digest"] = digest
    return result


def _normalize_targets(value, *, label="target"):
    if isinstance(value, dict):
        return [_normalize_address(value, label=label)]
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be an object or a non-empty list of objects.")
    return [_normalize_address(item, label=f"{label}[{index}]") for index, item in enumerate(value)]


def _normalize_dependencies(value):
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("depends_on must be a list of addresses or revision references.")
    result = []
    for index, item in enumerate(value):
        label = f"depends_on[{index}]"
        if isinstance(item, dict) and set(item) == {"revision_id"}:
            ref = item["revision_id"]
            if not isinstance(ref, str) or not ref.strip():
                raise ValueError(f"{label}.revision_id must be a non-empty string.")
            result.append({"revision_id": ref})
        else:
            result.append(_normalize_address(item, allow_digest=True, label=label))
    return result


def _address_key(address):
    kind = address["kind"]
    if kind == "artifact":
        return kind, *artifact_key(address)
    if kind == "module":
        return kind, address["region_id"], address.get("module_id") or ("uid", address["module_uid"])
    if kind in ("label", "route"):
        return kind, address["region_id"], address.get("route_id") or ("uid", address.get("string_uid"))
    if kind == "access_row":
        return kind, address["region_id"], address["row_id"]
    if kind == "electrical":
        return kind, address["region_id"], address.get("route_id") or ("uid", address.get("string_uid"))
    if kind == "continuation":
        return (kind,
                address.get("from_route_id") or ("uid", address.get("from_string_uid")),
                address.get("to_route_id") or ("uid", address.get("to_string_uid")))
    return kind, address["issue_id"]


def _route_data(route):
    if not isinstance(route, dict):
        return {}
    data = route.get("manifest") if route.get("manifest") is not None else route.get("compiled")
    return data if isinstance(data, dict) else {}


def _label_data(label):
    if not isinstance(label, dict):
        return {}
    data = label.get("manifest") if label.get("manifest") is not None else label.get("compiled")
    return data if isinstance(data, dict) else {}


def _route_uid(route):
    if not isinstance(route, dict):
        return None
    for container in (route, route.get("manifest"), route.get("compiled")):
        if isinstance(container, dict):
            uid = container.get("string_uid")
            if isinstance(uid, str) and uid.strip():
                return uid
    data = _route_data(route)
    region_id = route.get("region_id")
    if not isinstance(region_id, str) or not region_id:
        return None
    if not (data.get("string_id") or data.get("route_id") or data.get("source_ref")):
        return None
    return derive_string_uid(data, region_id=region_id)


def _uid_index(state):
    scoped: dict[Any, Any] = {}
    global_index: dict[Any, Any] = {}
    for (region_id, route_id), route in state["objects"]["route"].items():
        uid = _route_uid(route)
        if not uid:
            continue
        key = (region_id, uid)
        scoped[key] = None if key in scoped and scoped[key] != route_id else route_id
        value = (region_id, route_id)
        global_index[uid] = None if uid in global_index and global_index[uid] != value else value
    modules = {}
    for (region, mid), value in state["objects"]["module"].items():
        identifier = _pick(value["manifest"], "module_uid", value["compiled"])
        if identifier:
            key = region, identifier
            modules[key] = None if key in modules else mid
    return {"scoped": scoped, "global": global_index, "modules": modules}


def _resolve_route_ref(state, region_id, route_id=None, string_uid=None, index=None):
    if route_id and string_uid:
        route = state["objects"]["route"].get((region_id, route_id)) if region_id else None
        if not state.get("available"):
            return route_id
        if route is None or _route_uid(route) != string_uid:
            return None
        return route_id
    if route_id:
        return route_id
    if not string_uid:
        return None
    if index is None:
        index = _uid_index(state)
    if region_id:
        return index["scoped"].get((region_id, string_uid))
    resolved = index["global"].get(string_uid)
    return resolved[1] if resolved else None


def _resolve_module(index, region, address):
    identifier = address["module_uid"]
    if not isinstance(identifier, str) or not isinstance(region, str):
        return None
    mid = index["modules"].get((region, identifier))
    return mid if address.get("module_id", mid) == mid else None


def _canonical_address(state, address, index=None):
    kind = address["kind"]
    digest = address.get("digest")
    if kind in ("route", "label", "electrical"):
        if kind == "electrical" and not (address.get("route_id") or address.get("string_uid")):
            result = {"kind": kind, "region_id": address["region_id"]}
        else:
            route_id = _resolve_route_ref(state, address["region_id"], address.get("route_id"),
                                          address.get("string_uid"), index)
            if route_id is None:
                return None
            result = {"kind": kind, "region_id": address["region_id"], "route_id": route_id}
        if digest is not None:
            result["digest"] = digest
        return result
    if kind == "module":
        module_id = address.get("module_id")
        if "module_uid" in address:
            module_id = _resolve_module(index or _uid_index(state), address["region_id"], address)
            if module_id is None:
                return None
        if address.get("string_uid") or address.get("route_id"):
            route_id = _resolve_route_ref(state, address["region_id"], address.get("route_id"),
                                          address.get("string_uid"), index)
            if route_id is None:
                return None
            if state.get("available"):
                module = state["objects"]["module"].get((address["region_id"], module_id))
                if module is not None and (module.get("association") or {}).get("route_id") != route_id:
                    return None
        result = {"kind": kind, "region_id": address["region_id"], "module_id": module_id}
        if digest is not None:
            result["digest"] = digest
        return result
    if kind == "access_row":
        return deepcopy(address)
    if kind == "continuation":
        region_id = address.get("region_id")
        from_id = _resolve_route_ref(state, region_id, address.get("from_route_id"),
                                     address.get("from_string_uid"), index)
        to_id = _resolve_route_ref(state, region_id, address.get("to_route_id"),
                                   address.get("to_string_uid"), index)
        if from_id is None or to_id is None or from_id == to_id:
            return None
        result = {"kind": kind, "from_route_id": from_id, "to_route_id": to_id}
        if digest is not None:
            result["digest"] = digest
        return result
    return deepcopy(address)


def _label_projection(value):
    return {field: deepcopy(value.get(field)) for field in _LABEL_FIELDS if field in value}


def _electrical_projection(value):
    if not isinstance(value, dict):
        return {}
    return {field: deepcopy(value[field]) for field in _ELECTRICAL_FIELDS if field in value}


def _refresh_associations(state):
    objects = state["objects"]
    for module in objects["module"].values():
        module["association"] = None
    for route in objects["route"].values():
        data = _route_data(route)
        ordered = data.get("ordered_module_ids")
        members = data.get("member_ids")
        selected = ordered if isinstance(ordered, list) and ordered else (
            members if isinstance(members, list) else None)
        if selected is None:
            continue
        ordered_mode = isinstance(ordered, list) and bool(ordered)
        uid = _route_uid(route)
        for index, module_id in enumerate(selected):
            module = objects["module"].get((route["region_id"], module_id))
            if module is None:
                matches = [item for (_, mid), item in objects["module"].items() if mid == module_id]
                if len(matches) != 1:
                    continue
                module = matches[0]
            module["association"] = {
                "region_id": route["region_id"], "route_id": route["route_id"],
                "string_uid": uid, "string_id": data.get("string_id"),
                "series_index": index + 1 if ordered_mode else None,
                "membership": "ordered" if ordered_mode else "unordered",
                "route_status": data.get("status"), "direction_basis": data.get("direction_basis"),
            }
    for (region_id, route_id), label in objects["label"].items():
        route = objects["route"].get((region_id, route_id))
        label["route_string_id"] = _route_data(route).get("string_id") if route else None
        label["route_string_uid"] = _route_uid(route) if route else None
        electrical = objects["electrical"].setdefault((region_id, route_id), {
            "region_id": region_id, "route_id": route_id, "string_uid": None,
            "label": {}, "compiled": None, "access_rows": [],
        })
        electrical["label"] = _electrical_projection(_label_data(label))
        electrical["string_uid"] = _route_uid(route) if route else None
    for (region_id, route_id), electrical in objects["electrical"].items():
        label = objects["label"].get((region_id, route_id))
        label_data = _label_data(label) if label is not None else {}
        string_id = label_data.get("string_id") or (electrical.get("label") or {}).get("string_id")
        row_ids = set()
        assignment = label_data.get("electrical_assignment") or {}
        for claim in assignment.get("claims") or []:
            if isinstance(claim, dict) and isinstance(claim.get("row_id"), str) and claim["row_id"]:
                row_ids.add(claim["row_id"])
        for (row_region, row_id), row in objects["access_row"].items():
            if row_region == region_id and string_id and row.get("string_id") == string_id:
                row_ids.add(row_id)
        electrical["access_rows"] = [
            {"row_id": row_id, "row": deepcopy(objects["access_row"][(region_id, row_id)])}
            for row_id in sorted(row_ids) if (region_id, row_id) in objects["access_row"]
        ]


def semantic_state(manifest=None, topology=None, issues=None):
    """Build a deterministic semantic snapshot from existing official artifacts."""
    for name, value in (("manifest", manifest), ("topology", topology), ("issues", issues)):
        if value is not None and not isinstance(value, dict):
            raise ValueError(f"{name} must be an object or None.")
    state: dict[str, Any] = {
        "available": any(value is not None for value in (manifest, topology, issues)),
        "objects": {kind: {} for kind in _OBJECT_KINDS},
    }
    objects: dict[str, Any] = state["objects"]
    manifest = _clean(manifest) if manifest is not None else None
    topology = _clean(topology) if topology is not None else None
    issues = _clean(issues) if issues is not None else None
    if manifest is not None:
        source_region = _region_of(manifest.get("source"))
        modules = (manifest.get("inventory") or {}).get("modules") or []
        if isinstance(modules, dict):
            modules = [{"module_id": key, **value} for key, value in modules.items() if isinstance(value, dict)]
        for module in modules:
            if isinstance(module, dict) and isinstance(module.get("module_id"), str):
                region_id = _region_of(module, source_region)
                if region_id:
                    objects["module"][(region_id, module["module_id"])] = {
                        "region_id": region_id, "module_id": module["module_id"],
                        "manifest": deepcopy(module), "compiled": None, "association": None,
                    }
        for route in manifest.get("routes") or []:
            if not isinstance(route, dict):
                continue
            route_id = route.get("route_id") or route.get("string_id")
            region_id = _region_of(route, source_region)
            if isinstance(route_id, str) and route_id and region_id:
                objects["route"][(region_id, route_id)] = {
                    "region_id": region_id, "route_id": route_id,
                    "manifest": deepcopy(route), "compiled": None,
                }
        for label in manifest.get("labels") or []:
            if not isinstance(label, dict):
                continue
            route_id = label.get("route_id")
            region_id = _region_of(label, source_region)
            if not route_id and label.get("string_id"):
                matches = [rid for (reg, rid), route in objects["route"].items()
                           if reg == region_id and _route_data(route).get("string_id") == label["string_id"]]
                if len(matches) == 1:
                    route_id = matches[0]
            if isinstance(route_id, str) and route_id and region_id:
                objects["label"][(region_id, route_id)] = {
                    "region_id": region_id, "route_id": route_id,
                    "manifest": deepcopy(label), "compiled": None,
                    "route_string_id": None, "route_string_uid": None,
                }
        for row in manifest.get("access_rows") or []:
            if isinstance(row, dict) and isinstance(row.get("row_id"), str) and row["row_id"]:
                region_id = _region_of(row, source_region)
                if region_id:
                    objects["access_row"][(region_id, row["row_id"])] = {
                        **deepcopy(row), "region_id": region_id, "row_id": row["row_id"],
                    }
    route_regions: dict[Any, Any] = {}
    for region_id, route_id in objects["route"]:
        route_regions.setdefault(route_id, set()).add(region_id)
    if topology is not None:
        for string in topology.get("strings") or []:
            if not isinstance(string, dict):
                continue
            route_id = string.get("route_id") or string.get("string_id")
            region_id = _region_of(string)
            if not region_id and route_id in route_regions and len(route_regions[route_id]) == 1:
                region_id = next(iter(route_regions[route_id]))
            if not (isinstance(route_id, str) and route_id and region_id):
                continue
            route = objects["route"].setdefault((region_id, route_id), {
                "region_id": region_id, "route_id": route_id, "manifest": None, "compiled": None,
            })
            route["compiled"] = deepcopy(string)
            label = objects["label"].setdefault((region_id, route_id), {
                "region_id": region_id, "route_id": route_id, "manifest": None, "compiled": None,
                "route_string_id": None, "route_string_uid": None,
            })
            label["compiled"] = _label_projection(string)
        modules = topology.get("modules") or {}
        if isinstance(modules, dict):
            modules = [{"module_id": key, **value} for key, value in modules.items() if isinstance(value, dict)]
        for module in modules:
            if not isinstance(module, dict) or not isinstance(module.get("module_id"), str):
                continue
            module_id = module["module_id"]
            region_id = _region_of(module)
            if not region_id:
                module_regions = {region for region, mid in objects["module"] if mid == module_id}
                if len(module_regions) == 1:
                    region_id = next(iter(module_regions))
            if not region_id:
                continue
            target = objects["module"].setdefault((region_id, module_id), {
                "region_id": region_id, "module_id": module_id,
                "manifest": None, "compiled": None, "association": None,
            })
            target["compiled"] = deepcopy(module)
        for connection in topology["connection_observations"]:
            if not isinstance(connection, dict):
                continue
            route_id = connection.get("route_id")
            region_id = connection.get("region_id") or _region_of(connection)
            if not region_id and route_id in route_regions and len(route_regions[route_id]) == 1:
                region_id = next(iter(route_regions[route_id]))
            if not (isinstance(route_id, str) and route_id and region_id):
                continue
            target = objects["electrical"].setdefault((region_id, route_id), {
                "region_id": region_id, "route_id": route_id,
                "string_uid": None, "label": {}, "compiled": None, "access_rows": [],
            })
            target["compiled"] = _electrical_projection(connection)
    if issues is not None:
        for issue in issues.get("issues") or []:
            if isinstance(issue, dict) and isinstance(issue.get("issue_id"), str) and issue["issue_id"]:
                objects["issue"][issue["issue_id"]] = deepcopy(issue)
    _refresh_associations(state)
    return state


def _route_objects_by_id(state, route_id):
    return sorted(
        (route for (_, rid), route in state["objects"]["route"].items() if rid == route_id),
        key=lambda item: (item.get("region_id") or "", item.get("route_id") or ""),
    )


def _continuation_object(state, address):
    from_routes = _route_objects_by_id(state, address["from_route_id"])
    to_routes = _route_objects_by_id(state, address["to_route_id"])
    if not from_routes and not to_routes:
        return None
    from_labels = [state["objects"]["label"][(item["region_id"], item["route_id"])]
                   for item in from_routes if (item["region_id"], item["route_id"]) in state["objects"]["label"]]
    to_labels = [state["objects"]["label"][(item["region_id"], item["route_id"])]
                 for item in to_routes if (item["region_id"], item["route_id"]) in state["objects"]["label"]]
    return {"from_routes": from_routes, "to_routes": to_routes,
            "from_labels": from_labels, "to_labels": to_labels}


def _pick(primary, key, secondary=None, secondary_key=None):
    if isinstance(primary, dict) and key in primary:
        return deepcopy(primary[key])
    if isinstance(secondary, dict):
        return deepcopy(secondary.get(secondary_key or key))
    return None


def _project_object(kind, value):
    """Project one semantic object to fields stable across downstream compilation."""
    if not isinstance(value, dict):
        return None
    if kind == "module":
        manifest = value.get("manifest") or {}
        compiled = value.get("compiled") or {}
        association = value.get("association")
        if isinstance(association, dict):
            association = {key: deepcopy(association.get(key)) for key in (
                "region_id", "route_id", "string_uid", "series_index", "membership",
                "route_status", "direction_basis",
            )}
        return _clean({
            "region_id": value.get("region_id"),
            "module_id": value.get("module_id"),
            "module_uid": _pick(manifest, "module_uid", compiled),
            **({"original_code": manifest["original_code"]} if "original_code" in manifest else {}),
            "polygon": _pick(manifest, "polygon", compiled),
            "bbox": _pick(manifest, "bbox", compiled),
            "center": _pick(manifest, "center", compiled),
            "source_ref": _pick(manifest, "source_ref", compiled),
            "association": association,
        })
    if kind == "route":
        manifest = value.get("manifest") or {}
        compiled = value.get("compiled") or {}
        ordered = _pick(manifest, "ordered_module_ids", compiled)
        return _clean({
            "region_id": value.get("region_id"),
            "route_id": value.get("route_id"),
            "string_uid": _route_uid(value),
            "ordered_module_ids": ordered,
            **({"confirmed_segments": manifest["confirmed_segments"]} if "confirmed_segments" in manifest else {}),
            "member_ids": None if ordered is not None else _pick(manifest, "member_ids", compiled),
            "status": _pick(manifest, "status", compiled),
            "direction_basis": _pick(manifest, "direction_basis", compiled),
            "direction_evidence": _pick(manifest, "direction_evidence", compiled),
            "trace_evidence": _pick(manifest, "trace_evidence", compiled),
            "source_ref": _pick(manifest, "source_ref", compiled),
            "continuations": _pick(manifest, "continuations", compiled) or [],
        })
    if kind == "label":
        manifest = value.get("manifest") or {}
        compiled = value.get("compiled") or {}
        return _clean({
            "region_id": value.get("region_id"),
            "route_id": value.get("route_id"),
            "string_id": _pick(manifest, "string_id", compiled),
            "string_uid": value.get("route_string_uid"),
            "group_id": _pick(manifest, "group_id", compiled),
            "label_text": _pick(manifest, "label_text", compiled),
            "status": _pick(manifest, "status", compiled),
            "label_status": _pick(manifest, "label_status", compiled),
            "evidence": _pick(manifest, "evidence", compiled),
            "basis": _pick(manifest, "basis", compiled),
            "match_evidence": (_pick(manifest, "match_evidence", compiled)
                               or _pick(compiled, "label_match_evidence")),
            "source_ref": _pick(manifest, "source_ref", compiled),
        })
    if kind == "access_row":
        fields = ("string_id", "count", "inverter_id", "mppt", "terminal")
        return _clean({
            "region_id": value.get("region_id"),
            "row_id": value.get("row_id"),
            **{field: deepcopy(value.get(field)) for field in fields},
            "original": {field: deepcopy((value.get("original") or {}).get(field))
                         for field in fields if field in (value.get("original") or {})},
            "corrected": deepcopy(value.get("corrected") or {}),
            "basis": value.get("basis"),
            "correction_status": value.get("correction_status"),
            "correction_source_ref": value.get("correction_source_ref"),
            "source_ref": value.get("source_ref"),
        })
    if kind == "electrical":
        label = value.get("label") or {}
        return _clean({
            "region_id": value.get("region_id"),
            "route_id": value.get("route_id"),
            "string_uid": value.get("string_uid"),
            **{field: deepcopy(label.get(field)) for field in _ELECTRICAL_FIELDS
               if field not in ("region_id", "route_id", "string_uid", "string_id", "inverter_claims")},
        })
    if kind == "issue":
        issue_fields = (
            "issue_id", "type", "reason", "status", "description", "question",
            "region_id", "route_id", "string_id", "source_ref", "checked_refs",
            "resolution", "candidate_inverter_ids", "candidate_mppts", "candidate_terminals",
        )
        return _clean({field: deepcopy(value.get(field)) for field in issue_fields if field in value})
    return _clean(value)


def target_digest(state, address):
    """Return the semantic digest of one addressable object, or None when absent."""
    address = _normalize_address(address, allow_digest=True, label="address")
    if address["kind"] == "artifact":
        return state.get("artifact_digests", {}).get(artifact_key(address))
    canonical = _canonical_address(state, address)
    if canonical is None:
        return None
    objects = state["objects"]
    kind = canonical["kind"]
    if kind == "module":
        value = objects["module"].get((canonical["region_id"], canonical["module_id"]))
        return _digest(_project_object(kind, value)) if value is not None else None
    if kind == "route":
        value = objects["route"].get((canonical["region_id"], canonical["route_id"]))
        return _digest(_project_object(kind, value)) if value is not None else None
    if kind == "label":
        value = objects["label"].get((canonical["region_id"], canonical["route_id"]))
        return _digest(_project_object(kind, value)) if value is not None else None
    if kind == "access_row":
        value = objects["access_row"].get((canonical["region_id"], canonical["row_id"]))
        if value is None:
            return None
        return _digest(_project_object(kind, value))
    if kind == "electrical":
        if canonical.get("route_id"):
            value = objects["electrical"].get((canonical["region_id"], canonical["route_id"]))
            return _digest(_project_object(kind, value)) if value is not None else None
        values = [{"route_id": route_id, "digest": _digest(_project_object(kind, value))}
                  for (region_id, route_id), value in sorted(objects["electrical"].items())
                  if region_id == canonical["region_id"]]
        return _digest(values) if values else None
    if kind == "continuation":
        value = _continuation_object(state, canonical)
        return _digest(value) if value is not None else None
    value = objects["issue"].get(canonical["issue_id"])
    return _digest(_project_object(kind, value)) if value is not None else None


def _combined_digest(state, addresses):
    if not addresses:
        return None
    values = []
    index = _uid_index(state)
    for address in addresses:
        canonical = _canonical_address(state, address, index)
        if canonical is None:
            return None
        digest = target_digest(state, canonical)
        if digest is None:
            return None
        values.append({"address": _address_key(canonical), "digest": digest})
    return values[0]["digest"] if len(values) == 1 else _digest(values)


def _change_addresses(change):
    kind = change["type"]
    if kind in ("label", "route"):
        return [{"kind": kind, "region_id": change["region_id"], "route_id": change["route_id"]}]
    if kind == "access_row":
        return [{"kind": kind, "region_id": change["region_id"], "row_id": change["row_id"]}]
    if kind == "electrical":
        return [{"kind": kind, "region_id": change["region_id"], "route_id": change["route_id"]}]
    if kind == "continuation":
        return [{"kind": kind, "from_route_id": change["from_route_id"], "to_route_id": change["to_route_id"]}]
    return [{"kind": "unresolved", "issue_id": change["issue_id"]}]


def _module_key(state, region_id, module_id):
    key = (region_id, module_id)
    if key in state["objects"]["module"]:
        return key
    matches = [item for item in state["objects"]["module"] if item[1] == module_id]
    return matches[0] if len(matches) == 1 else key


def _change_object_keys(changes, state):
    keys = set()
    for change in changes:
        kind = change["type"]
        if kind == "route":
            region_id, route_id = change["region_id"], change["route_id"]
            keys.add(("route", (region_id, route_id)))
            for update in change.get("module_updates") or []:
                keys.add(("module", _module_key(state, region_id, update["module_id"])))
            for module_id in set(change.get("ordered_module_ids") or []) | set(change.get("member_ids") or []):
                keys.add(("module", _module_key(state, region_id, module_id)))
        elif kind == "label":
            key = (change["region_id"], change["route_id"])
            keys.add(("label", key))
        elif kind == "access_row":
            keys.add(("access_row", (change["region_id"], change["row_id"])))
        elif kind == "electrical":
            key = (change["region_id"], change["route_id"])
            keys.add(("electrical", key))
        elif kind == "continuation":
            for region_id, route_id in state["objects"]["route"]:
                if route_id in (change["from_route_id"], change["to_route_id"]):
                    keys.add(("route", (region_id, route_id)))
        elif kind == "unresolved":
            keys.add(("issue", change["issue_id"]))
    return keys


def _change_conflict_keys(change, state):
    """Return the business fields a change can actually overturn."""
    kind = change["type"]
    if kind == "route":
        region_id = change["region_id"]
        keys: set[tuple[Any, ...]] = set()
        if change.get("ordered_module_ids") or change.get("member_ids"):
            keys.add(("route_members", region_id, change["route_id"]))
        for update in change.get("module_updates") or []:
            keys.add(("module_geometry", _module_key(state, region_id, update["module_id"])))
        return keys
    if kind == "label":
        return {("label", change["region_id"], change["route_id"])}
    if kind == "access_row":
        return {("access_row", change["region_id"], change["row_id"])}
    if kind == "electrical":
        return {("electrical", change["region_id"], change["route_id"])}
    if kind == "continuation":
        return {("continuation", change["from_route_id"], change["to_route_id"])}
    return {("unresolved", change["issue_id"])}


def _changes_conflict(old_changes, new_changes, state):
    old_keys = set()
    for change in old_changes:
        old_keys.update(_change_conflict_keys(change, state))
    return any(old_keys & _change_conflict_keys(change, state) for change in new_changes)


def _key_json(key):
    return list(key) if isinstance(key, tuple) else key


def _key_value(key):
    return tuple(key) if isinstance(key, list) else key


def _snapshot_object(state, kind, key):
    value = state["objects"][kind].get(key)
    return deepcopy(value) if value is not None else None


def _snapshot_objects(state, keys):
    return [{"kind": kind, "key": _key_json(key), "value": _snapshot_object(state, kind, key)}
            for kind, key in sorted(keys, key=lambda item: (item[0], str(item[1])))]


def _restore_snapshot(state, kind, key, value):
    if value is None:
        state["objects"][kind].pop(key, None)
    else:
        state["objects"][kind][key] = deepcopy(value)


def _stored_map(changes):
    return {_change_storage_key(entry): entry for entry in changes}


def _change_storage_key(change):
    key = stored_change_key(change)
    if change.get("type") == "route":
        if change.get("module_updates"):
            key = (*key, "module_geometry")
        if change.get("ordered_module_ids") or change.get("member_ids"):
            key = (*key, "route_members")
    return key


def _same_change(left, right):
    return _change_storage_key(left) == _change_storage_key(right) and left == right


def _entry_owned_by_active(entry, history, exclude=None):
    for record in history:
        if record is exclude or record.get("status") != "active":
            continue
        if any(_same_change(item, entry) for item in record.get("applied_changes") or []):
            return True
    return False


def _normalize_change_entries(change, existing, issues, evidence):
    if change.get("type") == "route":
        prior = [entry for entry in existing if entry.get("type") == "route"
                 and entry.get("region_id") == change["region_id"]
                 and entry.get("route_id") == change["route_id"]]
        prior.sort(key=lambda entry: bool(entry.get("ordered_module_ids")))
        updated = update_changes(deepcopy(prior), [change], issues, evidence)
        return [entry for entry in updated if entry.get("type") == "route"
                and entry.get("region_id") == change["region_id"]
                and entry.get("route_id") == change["route_id"]]
    return update_changes([], [change], issues, evidence)


def _apply_with_restore(changes, change, issues, evidence):
    before = _stored_map(changes)
    applied = _normalize_change_entries(change, changes, issues, evidence)
    keys = {_change_storage_key(entry) for entry in applied}
    updated = [entry for entry in changes if _change_storage_key(entry) not in keys]
    updated.extend(deepcopy(applied))
    restore: list[Any] = []
    for entry in applied:
        key = _change_storage_key(entry)
        if any(item["key"] == list(key) for item in restore):
            continue
        restore.append({"key": list(key), "entry": deepcopy(before.get(key))})
    return updated, deepcopy(applied), restore


def _remove_applied(changes, record, history=()):
    applied = {_change_storage_key(entry): entry for entry in record.get("applied_changes") or []}
    restore = {tuple(item["key"]): item.get("entry") for item in record.get("restore") or []}
    result = []
    for entry in changes:
        key = _change_storage_key(entry)
        if key in applied and entry == applied[key] and not _entry_owned_by_active(entry, history, exclude=record):
            replacement = restore.get(key)
            if replacement is not None:
                result.append(deepcopy(replacement))
            continue
        result.append(entry)
    return result


def _applied_present(changes, applied):
    current = _stored_map(changes)
    return all(current.get(_change_storage_key(entry)) == entry for entry in applied)


def _scrub_restores(history, removed):
    removed_applied = {_change_storage_key(entry): entry for entry in removed.get("applied_changes") or []}
    if not removed_applied:
        return
    removed_restore = {tuple(item["key"]): item.get("entry") for item in removed.get("restore") or []}
    for record in history:
        if record is removed:
            continue
        for item in record.get("restore") or []:
            key = tuple(item["key"])
            if key in removed_applied and item.get("entry") == removed_applied[key]:
                item["entry"] = deepcopy(removed_restore.get(key))


def _overlay_route(state, change):
    region_id, route_id = change["region_id"], change["route_id"]
    route = state["objects"]["route"].setdefault((region_id, route_id), {
        "region_id": region_id, "route_id": route_id, "manifest": None, "compiled": None,
    })
    manifest = route.get("manifest")
    if manifest is None:
        manifest = route["manifest"] = {}
    compiled = route.get("compiled")
    for update in change.get("module_updates") or []:
        module = state["objects"]["module"].get((region_id, update["module_id"]))
        if module is None:
            matches = [item for (_, mid), item in state["objects"]["module"].items()
                       if mid == update["module_id"]]
            module = matches[0] if len(matches) == 1 else None
        if module is None:
            module = state["objects"]["module"].setdefault((region_id, update["module_id"]), {
                "region_id": region_id, "module_id": update["module_id"],
                "manifest": {}, "compiled": None, "association": None,
            })
        for field_name in ("manifest", "compiled"):
            data = module.get(field_name)
            if isinstance(data, dict):
                apply_module_update(data, update)
        if module.get("manifest") is None and module.get("compiled") is None:
            module["manifest"] = {}
            apply_module_update(module["manifest"], update)
    ordered = change.get("ordered_module_ids") or []
    members = change.get("member_ids") or []
    if not ordered and not members:
        return
    prior_ordered = manifest.get("ordered_module_ids")
    prior_status = manifest.get("status")
    for target in (manifest, compiled):
        if not isinstance(target, dict):
            continue
        for key in ("row_runs", "member_ids", "ordered_module_ids", "direction_evidence", "confirmed_segments"):
            target.pop(key, None)
        if ordered:
            status = change.get("status")
            if status is None:
                status = (prior_status if prior_status in ("traced", "inferred")
                          and ordered in (prior_ordered, list(reversed(prior_ordered or []))) else "traced")
            target.update(ordered_module_ids=list(ordered), status=status,
                          direction_basis=change.get("direction_basis", "canonical"))
            if change.get("direction_basis") == "verified_polarity":
                target["direction_evidence"] = {"basis": change["basis"], "source_ref": change.get("source_ref")}
            elif change.get("direction_basis") == "inferred_polarity":
                target["direction_evidence"] = {"basis": change["basis"]}
        else:
            target.update(member_ids=list(members), status="membership_only")
            if change.get("confirmed_segments"):
                target["confirmed_segments"] = deepcopy(change["confirmed_segments"])
        target["trace_evidence"] = [change["basis"]]


def _overlay_label(state, change):
    region_id, route_id = change["region_id"], change["route_id"]
    label = state["objects"]["label"].setdefault((region_id, route_id), {
        "region_id": region_id, "route_id": route_id, "manifest": None, "compiled": None,
        "route_string_id": None, "route_string_uid": None,
    })
    manifest = label.get("manifest")
    if manifest is None:
        manifest = label["manifest"] = {}
    route = state["objects"]["route"].get((region_id, route_id)) or {}
    route_data = _route_data(route)
    compiled = label.get("compiled") or {}
    original = manifest.get("string_id") or compiled.get("string_id") or route_data.get("string_id")
    string_id = change["string_id"]
    if original != string_id:
        for key in ("original_string_id", "label_text", "electrical_assignment", "inverter_claims",
                    "count_claims", "expected_count"):
            manifest.pop(key, None)
    group = change.get("group_id") or string_id.rsplit("-", 1)[0]
    reference = {key: value for key, value in (route_data.get("source_ref") or {}).items()
                 if key in ("page", "layout", "source_id", "region_id", "coordinate_frame", "unit_id")}
    reference.update(bbox=change["bbox"], manual=True)
    if change.get("status") == "inferred":
        manifest.update(status="inferred", basis=change["basis"])
        evidence = change["basis"]
    elif manifest.get("status") == "inferred":
        if change.get("basis"):
            manifest["basis"] = change["basis"]
        evidence = manifest.get("evidence") or manifest.get("basis")
    else:
        evidence = change.get("basis", "Source label crop")
    manifest.update(string_id=string_id, group_id=group,
                    label_text=change.get("label_text", manifest.get("label_text") or string_id),
                    source_ref=reference, evidence=evidence)
    if not manifest.get("inverter_claims") and "-" in string_id:
        manifest["inverter_claims"] = [{"inverter_id": group, "source": "manual_label"}]
    if "count" in change:
        manifest.update(expected_count=change["count"], count_claims=[
            {"count": change["count"], "source_ref": reference, "label_text": manifest["label_text"]}])
    for target in (route.get("manifest"), route.get("compiled")):
        if isinstance(target, dict):
            target["string_id"] = string_id


def _overlay_access_row(state, change):
    region_id, row_id = change["region_id"], change["row_id"]
    row = state["objects"]["access_row"].setdefault((region_id, row_id), {
        "region_id": region_id, "row_id": row_id,
    })
    had_original = "original" in row
    original = row.setdefault("original", {})
    raw = {key: value for key, value in row.items()
           if key not in ("original", "corrected", "basis", "correction_status",
                          "correction_source_ref", "candidates", "row_id", "source_id", "region_id")
           and not key.endswith("_ref") and not key.endswith("_refs")}
    for key, value in raw.items():
        original.setdefault(key, value)
    for field in ("string_id", "count", "inverter_id", "mppt", "terminal"):
        if field in row or field in change:
            original.setdefault(field, row.get(field))
    corrected = {}
    for field in ("string_id", "count", "inverter_id", "mppt", "terminal"):
        if field in change and change[field] != original.get(field):
            row[field] = change[field]
            corrected[field] = change[field]
    if corrected:
        row.update(corrected=corrected, basis=change["basis"],
                   correction_status="inferred" if change.get("status") == "inferred" else "confirmed")
        if change.get("source_ref") is not None:
            row["correction_source_ref"] = deepcopy(change["source_ref"])
        else:
            row.pop("correction_source_ref", None)
        row["candidates"] = [item for item in row.get("candidates") or [] if item.get("field") not in corrected]
    else:
        for key in ("corrected", "basis", "correction_status", "correction_source_ref"):
            row.pop(key, None)
        if not had_original:
            row.pop("original", None)


def _overlay_electrical(state, change):
    region_id, route_id = change["region_id"], change["route_id"]
    label = state["objects"]["label"].setdefault((region_id, route_id), {
        "region_id": region_id, "route_id": route_id, "manifest": None, "compiled": None,
        "route_string_id": None, "route_string_uid": None,
    })
    manifest = label.get("manifest")
    if manifest is None:
        manifest = label["manifest"] = {}
    electrical = state["objects"]["electrical"].setdefault((region_id, route_id), {
        "region_id": region_id, "route_id": route_id, "string_uid": None,
        "label": {}, "compiled": None, "access_rows": [],
    })
    compiled = electrical.get("compiled")
    for field, name in (("inverter_id", "inverter"), ("mppt", "mppt"), ("terminal", "terminal")):
        if field not in change:
            continue
        status = change.get("status", "confirmed") if change[field] is not None else "unresolved"
        manifest[field] = change[field]
        manifest[f"{name}_status"] = status
        manifest[f"{name}_basis"] = change["basis"]
        if field == "inverter_id":
            manifest.pop("inverter_claims", None)
        else:
            manifest.setdefault("electrical_assignment", {})[field] = change[field]
        if isinstance(compiled, dict):
            compiled[field] = change[field]
            compiled[f"{name}_status"] = status
            compiled[f"{name}_basis"] = change["basis"]
    if change.get("source_ref"):
        refs = manifest.setdefault("source_refs", [])
        if change["source_ref"] not in refs:
            refs.append(deepcopy(change["source_ref"]))


def _overlay_continuation(state, change):
    from_routes = _route_objects_by_id(state, change["from_route_id"])
    to_routes = _route_objects_by_id(state, change["to_route_id"])
    if not from_routes or not to_routes:
        return
    right = (to_routes[0].get("manifest") or to_routes[0].get("compiled") or {}).get("ordered_module_ids")
    for from_route in from_routes:
        for target in (from_route.get("manifest"), from_route.get("compiled")):
            if not isinstance(target, dict):
                continue
            continuations = [item for item in target.get("continuations") or []
                             if (item.get("from_route_id"), item.get("to_route_id"))
                             != (change["from_route_id"], change["to_route_id"])]
            continuations.append(deepcopy(change))
            target["continuations"] = continuations
            left = target.get("ordered_module_ids")
            if (change.get("from_module_id") and change.get("to_module_id")
                    and isinstance(left, list) and isinstance(right, list)):
                if not (right and left[-len(right):] == right):
                    target["ordered_module_ids"] = left + right


def _overlay_unresolved(state, change):
    issue = state["objects"]["issue"].get(change["issue_id"])
    if issue is None:
        return
    issue.update(status="unresolved", checked_refs=deepcopy(change["checked_refs"]), resolution=change["reason"])
    for field in ("candidate_inverter_ids", "candidate_mppts", "candidate_terminals"):
        if field in change:
            issue[field] = deepcopy(change[field])


def _overlay_into(state, changes):
    for change in changes:
        kind = change["type"]
        if kind == "route":
            _overlay_route(state, change)
        elif kind == "label":
            _overlay_label(state, change)
        elif kind == "access_row":
            _overlay_access_row(state, change)
        elif kind == "electrical":
            _overlay_electrical(state, change)
        elif kind == "continuation":
            _overlay_continuation(state, change)
        elif kind == "unresolved":
            _overlay_unresolved(state, change)
    _refresh_associations(state)
    return state


def _overlay_changes(state, changes):
    return _overlay_into(deepcopy(state), changes)


def _change_matches_target(target, change):
    if target["kind"] == "module":
        if change.get("type") != "route" or change.get("region_id") != target["region_id"]:
            return False
        module_id = target["module_id"]
        listed = set(change.get("ordered_module_ids") or []) | set(change.get("member_ids") or [])
        updated = {item.get("module_id") for item in change.get("module_updates") or []
                   if isinstance(item, dict)}
        return module_id in listed or module_id in updated
    for address in _change_addresses(change):
        if address["kind"] != target["kind"]:
            continue
        if target["kind"] in ("route", "label"):
            if address["region_id"] == target["region_id"] and address["route_id"] == target["route_id"]:
                return True
        elif target["kind"] == "access_row":
            if address["region_id"] == target["region_id"] and address["row_id"] == target["row_id"]:
                return True
        elif target["kind"] == "electrical":
            if address["region_id"] == target["region_id"] and (
                    not target.get("route_id") or address.get("route_id") == target["route_id"]):
                return True
        elif target["kind"] == "continuation":
            if (address["from_route_id"] == target["from_route_id"]
                    and address["to_route_id"] == target["to_route_id"]):
                return True
        elif target["kind"] == "unresolved" and address["issue_id"] == target["issue_id"]:
            return True
    return False


def _validate_target_coverage(targets, normalized_changes):
    for index, target in enumerate(targets):
        if not any(_change_matches_target(target, change) for change in normalized_changes):
            raise ValueError(f"target[{index}] does not address the submitted change: {target}.")
    for index, change in enumerate(normalized_changes):
        if not any(_change_matches_target(target, change) for target in targets):
            raise ValueError(f"change[{index}] is not covered by the submitted target(s).")


def _effective_targets(targets, normalized_changes):
    result = list(targets)
    seen = {_address_key(item) for item in result}

    def add(address):
        key = _address_key(address)
        if key not in seen:
            seen.add(key)
            result.append(address)

    for target in targets:
        if target["kind"] == "module":
            for change in normalized_changes:
                if change.get("type") == "route" and change.get("region_id") == target["region_id"]:
                    listed = set(change.get("ordered_module_ids") or []) | set(change.get("member_ids") or [])
                    updated = {item.get("module_id") for item in change.get("module_updates") or []
                               if isinstance(item, dict)}
                    if target["module_id"] in listed | updated:
                        add({"kind": "route", "region_id": change["region_id"], "route_id": change["route_id"]})
        elif target["kind"] == "electrical" and not target.get("route_id"):
            for change in normalized_changes:
                if change.get("type") == "electrical":
                    add({"kind": "electrical", "region_id": change["region_id"], "route_id": change["route_id"]})
    return result


def _change_expected_entries(change):
    expected = {}
    for item in normalize_changes([change]):
        if item.get("type") == "electrical":
            fields = [name for name in ("inverter_id", "mppt", "terminal") if name in item]
            if not fields:
                raise ValueError("An electrical revision needs at least one device field.")
            for field in fields:
                entry = {name: value for name, value in item.items()
                         if name not in ("inverter_id", "mppt", "terminal") or name == field}
                expected[_change_storage_key(entry)] = entry
        else:
            expected[_change_storage_key(item)] = item
    return expected


def _entry_matches_expected(entry, expected):
    return all(entry.get(field) == value for field, value in expected.items())


def _content(action, target, change, replaces, base_digest, base_ref, depends_on, basis, source_ref):
    result = {
        "action": action, "replaces": replaces, "target": deepcopy(target),
        "base_digest": base_digest, "base_ref": base_ref, "depends_on": deepcopy(depends_on),
        "basis": basis, "source_ref": deepcopy(source_ref),
    }
    if action != "revoke":
        result["change"] = deepcopy(change)
    return result


def _resolve_base(raw):
    explicit = raw.get("base_digest")
    if explicit is not None and (not isinstance(explicit, str) or not explicit):
        raise ValueError("base_digest must be a non-empty string.")
    base = raw.get("base")
    candidate, base_ref = None, None
    if base is not None:
        if isinstance(base, str) and base:
            candidate = base
        elif isinstance(base, dict):
            extra = sorted(set(base) - {"digest", "revision_id"})
            if extra or len(set(base) & {"digest", "revision_id"}) != 1:
                raise ValueError("base must be a string, {digest}, or {revision_id}.")
            if "digest" in base:
                if not isinstance(base["digest"], str) or not base["digest"]:
                    raise ValueError("base.digest must be a non-empty string.")
                candidate = base["digest"]
            else:
                base_ref = base["revision_id"]
                if not isinstance(base_ref, str) or not base_ref:
                    raise ValueError("base.revision_id must be a non-empty string.")
        else:
            raise ValueError("base must be a string, {digest}, or {revision_id}.")
    if explicit is not None and candidate is not None and explicit != candidate:
        raise ValueError("base and base_digest disagree.")
    return explicit or candidate, base_ref


def _prepare_revision(raw, history_by_id, changes, issues, evidence, state):
    if not isinstance(raw, dict):
        raise ValueError("Each revision must be an object.")
    extra = sorted(set(raw) - _REVISION_FIELDS)
    if extra:
        raise ValueError(f"Revision has unsupported fields: {extra}.")
    action = raw.get("action")
    if action not in REVISION_ACTIONS:
        raise ValueError(f"Revision action must be one of {sorted(REVISION_ACTIONS)}.")
    revision_id = raw.get("revision_id")
    if revision_id is not None and (not isinstance(revision_id, str) or not revision_id.strip()):
        raise ValueError("revision_id must be a non-empty string.")
    basis = raw.get("basis")
    if basis is not None and (not isinstance(basis, str) or not basis.strip()):
        raise ValueError("basis must be a non-empty string.")
    source_ref = raw.get("source_ref")
    if source_ref is not None and not isinstance(source_ref, dict):
        raise ValueError("source_ref must be an object.")
    if source_ref is not None and evidence is not None:
        evidence({"type": "electrical", "source_ref": source_ref}, None)
    replaces = raw.get("replaces")
    if replaces is not None and (not isinstance(replaces, str) or not replaces.strip()):
        raise ValueError("replaces must be a non-empty revision_id.")
    explicit_base, base_ref = _resolve_base(raw)
    index = _uid_index(state)
    dependencies = []
    for dependency in _normalize_dependencies(raw.get("depends_on")):
        if "revision_id" in dependency:
            dependencies.append(dependency)
        else:
            canonical = _canonical_address(state, dependency, index)
            if canonical is None:
                raise ValueError(f"depends_on string_uid could not be resolved: {dependency}.")
            dependencies.append(canonical)
    if action == "revoke":
        if "change" in raw:
            raise ValueError("A revoke revision cannot carry change.")
        if not replaces:
            raise ValueError("A revoke revision requires replaces.")
        previous = history_by_id.get(replaces)
        if previous is None:
            raise ValueError(f"Unknown revision to revoke: {replaces!r}.")
        if previous.get("status") in ("superseded", "revoked"):
            raise ValueError(f"Revision {replaces!r} is already {previous.get('status')}.")
        target = deepcopy(previous.get("target"))
        if "target" in raw:
            submitted = [_canonical_address(state, item, index) or item
                         for item in _normalize_targets(raw["target"])]
            previous_targets = previous.get("target") if isinstance(previous.get("target"), list) else [
                previous.get("target")]
            if [_address_key(item) for item in submitted] != [
                    _address_key(_normalize_address(item)) for item in previous_targets]:
                raise ValueError("Revoke target must match the replaced revision target.")
            target = submitted if isinstance(raw["target"], list) else submitted[0]
        content = _content(action, target, None, replaces, explicit_base, base_ref,
                           dependencies, basis, source_ref)
        revision_id = revision_id or "rev-" + fingerprint(content)
        return {
            "revision_id": revision_id, "action": action, "target": target,
            "replaces": replaces, "effective_targets": deepcopy(previous.get("effective_targets") or []),
            "depends_on": dependencies, "base_digest": explicit_base, "base_ref": base_ref,
            "basis": basis, "source_ref": deepcopy(source_ref), "content": content,
        }
    if action == "propose" and replaces:
        raise ValueError("Use action='supersede' to replace an existing revision.")
    if action == "supersede" and not replaces:
        raise ValueError("A supersede revision requires replaces.")
    if "target" not in raw:
        raise ValueError("A proposed revision requires target.")
    if not isinstance(raw.get("change"), dict):
        raise ValueError("A proposed revision requires change as an object.")
    raw_targets = _normalize_targets(raw["target"])
    targets = []
    for target in raw_targets:
        canonical = _canonical_address(state, target, index)
        if canonical is None:
            if target["kind"] == "module":
                raise ValueError(f"Module target could not be resolved: {target}.")
            raise ValueError(f"target string_uid could not be resolved: {target}.")
        targets.append(canonical)
    change = deepcopy(raw["change"])
    _reject_forbidden_change_keys(change)
    if change.get("type") == "route" and isinstance(change.get("module_updates"), list):
        for update in change["module_updates"]:
            if isinstance(update, dict) and "module_uid" in update:
                module_id = _resolve_module(index, change.get("region_id"), update)
                if module_id is None:
                    raise ValueError("Module update does not identify a unique component in this region")
                update.pop("module_uid")
                update["module_id"] = module_id
    change_basis = change.get("basis")
    if change_basis is not None and (not isinstance(change_basis, str) or not change_basis.strip()):
        raise ValueError("change.basis must be a non-empty string.")
    if basis and change_basis and basis != change_basis:
        raise ValueError("basis and change.basis disagree.")
    if not (basis or change_basis or (change.get("type") == "unresolved" and change.get("reason"))):
        raise ValueError("A structured revision requires a non-empty basis.")
    if basis and not change_basis and change.get("type") != "unresolved":
        change["basis"] = basis
    if change.get("type") == "unresolved" and basis and not change.get("reason"):
        change["reason"] = basis
    if source_ref is not None:
        if change.get("source_ref") is not None and change["source_ref"] != source_ref:
            raise ValueError("source_ref and change.source_ref disagree.")
        if change.get("type") != "unresolved":
            change.setdefault("source_ref", deepcopy(source_ref))
    artifact = any(item["kind"] == "artifact" for item in targets)
    if artifact:
        if not isinstance(raw["target"], dict) or not source_ref:
            raise ValueError("An artifact revision needs one target and a viewed original source_ref.")
        if set(change) != {"value", "basis", "source_ref"}:
            raise ValueError("An artifact proposal requires change.value and separate validated upstream inputs.")
        normalized_changes = []
    else:
        normalized_changes = normalize_changes([change])
        update_changes(deepcopy(changes), [change], issues, evidence)
        _validate_target_coverage(targets, normalized_changes)
    for target, raw_target in zip(targets, raw_targets):
        if target["kind"] == "module" and (raw_target.get("route_id") or raw_target.get("string_uid")):
            route_id = _resolve_route_ref(state, raw_target["region_id"], raw_target.get("route_id"),
                                          raw_target.get("string_uid"), index)
            for item in normalized_changes:
                if item.get("type") == "route" and item.get("route_id") != route_id:
                    raise ValueError("module target route does not match the submitted change.")
    effective_targets = _effective_targets(targets, normalized_changes)
    previous = None
    if action == "supersede":
        previous = history_by_id.get(replaces)
        if previous is None:
            raise ValueError(f"Unknown revision to supersede: {replaces!r}.")
        if previous.get("action") == "revoke":
            raise ValueError("A revoke revision cannot be superseded.")
        if previous.get("status") in ("superseded", "revoked"):
            raise ValueError(f"Revision {replaces!r} is already {previous.get('status')}.")
    target_record = targets[0] if isinstance(raw["target"], dict) else targets
    basis_value = basis or change.get("basis") or change.get("reason")
    content = _content(action, target_record, change, replaces, explicit_base, base_ref,
                       dependencies, basis_value, source_ref)
    revision_id = revision_id or "rev-" + fingerprint(content)
    return {
        "revision_id": revision_id, "action": action, "target": target_record,
        "change": change, "normalized_changes": normalized_changes,
        "replaces": replaces, "effective_targets": effective_targets,
        "depends_on": dependencies, "base_digest": explicit_base, "base_ref": base_ref,
        "basis": basis_value, "source_ref": deepcopy(source_ref), "content": content,
        "previous": previous,
    }


def _invalidation(record, reason, **detail):
    change = record.get("change") or {}
    checked = change.get("checked_refs") or []
    reference = record.get("source_ref") or change.get("source_ref") or next(iter(checked), None)
    return {
        "revision_id": record["revision_id"], "action": record["action"],
        "target": deepcopy(record.get("target")), "reason": reason,
        "requires_reanalysis": True,
        "basis": record.get("basis"),
        "source_ref": deepcopy(reference),
        "depends_on": deepcopy(record.get("depends_on") or []),
        **{key: deepcopy(value) for key, value in detail.items() if value is not None},
    }


def _check_binding(prepared, state, history_by_id):
    effective = prepared["effective_targets"]
    explicit = prepared.get("base_digest")
    base_ref = prepared.get("base_ref")
    current = _combined_digest(state, effective)
    if effective[0]["kind"] == "artifact" and effective[0]["role"] == "settings":
        current = state.get("prior_settings", {}).get(artifact_key(effective[0]), current)
    if effective[0]["kind"] == "artifact" and current is None and (base_ref or explicit):
        return _invalidation(prepared, "base_target_missing", expected=explicit, base_revision_id=base_ref)
    if base_ref:
        previous = history_by_id.get(base_ref)
        if previous is None:
            return _invalidation(prepared, "base_missing", base_revision_id=base_ref)
        expected = previous.get("expected_digest")
        if not isinstance(expected, str) or not expected:
            return _invalidation(prepared, "base_unavailable", base_revision_id=base_ref)
        if current is None:
            if state.get("available"):
                return _invalidation(prepared, "base_target_missing", base_revision_id=base_ref, expected=expected)
        elif current != expected:
            return _invalidation(prepared, "base_mismatch", base_revision_id=base_ref,
                                 expected=expected, actual=current)
        if explicit is not None and explicit != expected:
            return _invalidation(prepared, "base_mismatch", expected=explicit, actual=expected)
        base_digest = expected
    elif explicit is not None:
        if current is None:
            if state.get("available"):
                return _invalidation(prepared, "base_target_missing", expected=explicit)
        elif current != explicit:
            return _invalidation(prepared, "base_mismatch", expected=explicit, actual=current)
        base_digest = explicit
    else:
        if current is None and state.get("available") and effective[0]["kind"] != "artifact":
            return _invalidation(prepared, "target_missing")
        base_digest = current
    for dependency in prepared.get("depends_on") or []:
        if "revision_id" in dependency:
            ref = dependency["revision_id"]
            previous = history_by_id.get(ref)
            if previous is None:
                return _invalidation(prepared, "dependency_missing", dependency=dependency)
            if previous.get("status") != "active":
                return _invalidation(prepared, "dependency_invalidated", dependency=dependency,
                                     dependency_status=previous.get("status"))
            continue
        if not state.get("available") and dependency["kind"] != "artifact":
            continue
        actual = target_digest(state, dependency)
        if actual is None:
            return _invalidation(prepared, "dependency_missing", dependency=dependency)
        if dependency.get("digest") is not None and actual != dependency["digest"]:
            return _invalidation(prepared, "dependency_changed", dependency=dependency,
                                 expected=dependency["digest"], actual=actual)
    prepared["base_digest"] = base_digest
    return None


def _active_problem(record, changes, state, history_by_id):
    if not _applied_present(changes, record.get("applied_changes") or []):
        return "overridden", {}
    for dependency in record.get("depends_on") or []:
        if "revision_id" not in dependency:
            continue
        previous = history_by_id.get(dependency["revision_id"])
        if previous is None:
            return "dependency_missing", {"dependency": dependency}
        if previous.get("status") != "active":
            return "dependency_invalidated", {"dependency": dependency,
                                               "dependency_status": previous.get("status")}
    if state.get("available"):
        for item in record.get("dependency_digests") or []:
            dependency = item.get("dependency")
            if not isinstance(dependency, dict):
                continue
            actual = target_digest(state, dependency)
            if actual is None:
                return "dependency_missing", {"dependency": dependency}
            expected = item.get("digest")
            if expected is not None and actual != expected:
                return "dependency_changed", {"dependency": dependency, "actual": actual}
        if record["revision_id"] in state.get("awaiting_rebuild", ()):
            return None, {}
        actual = _combined_digest(state, record.get("effective_targets") or [])
        if actual is None:
            return "target_missing", {"expected": record.get("expected_digest")}
        if record.get("expected_digest") and actual != record["expected_digest"]:
            return "target_changed", {"expected": record.get("expected_digest"), "actual": actual}
    return None, {}


def _dependency_digests(state, dependencies):
    result = []
    for dependency in dependencies:
        if "revision_id" in dependency:
            continue
        address = {key: value for key, value in dependency.items() if key != "digest"}
        result.append({"dependency": deepcopy(address), "digest": target_digest(state, dependency)})
    return result


def _effective_state(official_state, history, changes=()):
    state = deepcopy(official_state)
    snapshots: dict[Any, Any] = {}
    for record in history:
        for field in ("base_objects", "post_objects"):
            for entry in record.get(field) or []:
                key = (entry["kind"], _key_value(entry["key"]))
                snapshots.setdefault(key, []).append(
                    _project_object(entry["kind"], entry.get("value")))
    mismatches = []
    if state.get("available"):
        for record in reversed(history):
            post_entries = record.get("post_objects") or []
            if not post_entries:
                continue
            base = {(entry["kind"], _key_value(entry["key"])): entry.get("value")
                    for entry in record.get("base_objects") or []}
            for entry in post_entries:
                kind, key = entry["kind"], _key_value(entry["key"])
                current = _snapshot_object(state, kind, key)
                post_value = entry.get("value")
                base_value = base.get((kind, key))
                current_projection = _project_object(kind, current)
                post_projection = _project_object(kind, post_value)
                base_projection = _project_object(kind, base_value)
                if current_projection == post_projection:
                    _restore_snapshot(state, kind, key, base_value)
                elif (current_projection != base_projection
                      and not any(current_projection == item for item in snapshots.get((kind, key), []))):
                    if record.get("status") == "active" and record.get("base_digest") is not None:
                        mismatches.append((record, kind, key))
    _overlay_into(state, changes)
    return state, mismatches


def _revalidate_active(official_state, history, changes, history_by_id, invalidations):
    while True:
        state, mismatches = _effective_state(official_state, history, changes)
        bad = {}
        for record, kind, key in mismatches:
            revision_id = record["revision_id"]
            if record.get("status") == "active" and revision_id not in bad:
                bad[revision_id] = ("target_changed", {"object": {"kind": kind, "key": _key_json(key)}})
        for record in history:
            revision_id = record.get("revision_id")
            if record.get("status") != "active" or revision_id in bad:
                continue
            reason, detail = _active_problem(record, changes, state, history_by_id)
            if reason:
                bad[revision_id] = (reason, detail)
        if not bad:
            return changes, state
        for record in history:
            revision_id = record.get("revision_id")
            if record.get("status") != "active" or revision_id not in bad:
                continue
            reason, detail = bad[revision_id]
            invalidation = _invalidation(record, reason, **detail)
            record["status"] = "invalidated"
            record["invalidated"] = invalidation
            invalidations.append(invalidation)
            changes = _remove_applied(changes, record, history)
            _scrub_restores(history, record)


def _history_record(prepared, *, status, changes=None, expected_digest=None,
                    dependency_digests=None, base_objects=None, post_objects=None,
                    invalidated=None):
    record = {
        "revision_id": prepared["revision_id"], "action": prepared["action"], "status": status,
        "target": deepcopy(prepared.get("target")), "replaces": prepared.get("replaces"),
        "effective_targets": deepcopy(prepared.get("effective_targets") or []),
        "depends_on": deepcopy(prepared.get("depends_on") or []),
        "basis": prepared.get("basis"), "source_ref": deepcopy(prepared.get("source_ref")),
        "content": deepcopy(prepared.get("content")),
        "applied_changes": deepcopy(changes or []), "restore": [],
        "base_objects": deepcopy(base_objects or []), "post_objects": deepcopy(post_objects or []),
    }
    if prepared["action"] != "revoke":
        record["change"] = deepcopy(prepared.get("change"))
    if prepared.get("base_digest") is not None:
        record["base_digest"] = prepared["base_digest"]
    if prepared.get("base_ref"):
        record["base_ref"] = prepared["base_ref"]
    if expected_digest is not None:
        record["expected_digest"] = expected_digest
    if dependency_digests is not None:
        record["dependency_digests"] = deepcopy(dependency_digests)
    if invalidated is not None:
        record["invalidated"] = deepcopy(invalidated)
    return record


def _validate_stored_address(address, *, label):
    _normalize_address(address, allow_digest=True, label=label)
    for field in ("string_uid", "from_string_uid", "to_string_uid"):
        if address.get(field):
            raise ValueError(f"Stored {label} must resolve string_uid to route_id.")
    kind = address["kind"]
    if kind == "module" and "route_id" in address:
        raise ValueError(f"Stored {label} module address must not carry route_id.")
    if kind == "module" and "module_uid" in address:
        raise ValueError(f"Stored {label} must resolve module_uid to module_id.")
    if kind in ("label", "route") and not address.get("route_id"):
        raise ValueError(f"Stored {label} requires route_id.")
    if kind == "continuation":
        if not (address.get("from_route_id") and address.get("to_route_id")):
            raise ValueError(f"Stored {label} requires from_route_id and to_route_id.")
        if address.get("region_id"):
            raise ValueError(f"Stored {label} continuation must not carry region_id.")


def _validate_history(history):
    if not isinstance(history, list):
        raise ValueError("Stored revision history must be a list.")
    history_by_id = {}
    for record in history:
        if not isinstance(record, dict):
            raise ValueError("Stored revision history contains an invalid record.")
        extra = sorted(set(record) - _HISTORY_FIELDS)
        if extra:
            raise ValueError(f"Stored revision record has unsupported fields: {extra}.")
        revision_id = record.get("revision_id")
        if not isinstance(revision_id, str) or not revision_id.strip():
            raise ValueError("Stored revision history requires revision_id.")
        if revision_id in history_by_id:
            raise ValueError(f"Stored revision history repeats {revision_id!r}.")
        history_by_id[revision_id] = record
    for record in history:
        revision_id = record["revision_id"]
        action = record.get("action")
        status = record.get("status")
        if action not in REVISION_ACTIONS:
            raise ValueError(f"Stored revision {revision_id!r} has invalid action.")
        if status not in ("active", "applied", "invalidated", "superseded", "revoked"):
            raise ValueError(f"Stored revision {revision_id!r} has invalid status.")
        target = record.get("target")
        if target is None:
            if action != "revoke":
                raise ValueError(f"Stored revision {revision_id!r} requires target.")
            targets = []
        else:
            targets = _normalize_targets(target, label="stored target")
            for item in targets:
                _validate_stored_address(item, label="stored target")
        effective = record.get("effective_targets")
        if not isinstance(effective, list) or not effective:
            raise ValueError(f"Stored revision {revision_id!r} requires effective_targets.")
        for item in effective:
            _validate_stored_address(item, label="stored effective_target")
        dependencies = _normalize_dependencies(record.get("depends_on"))
        for item in dependencies:
            if "kind" in item:
                _validate_stored_address(item, label="stored dependency")
        content = record.get("content")
        if not isinstance(content, dict) or content.get("action") != action:
            raise ValueError(f"Stored revision {revision_id!r} has invalid content.")
        expected_content_fields = {"action", "replaces", "target", "base_digest", "base_ref",
                                   "depends_on", "basis", "source_ref"}
        if action != "revoke":
            expected_content_fields.add("change")
        if set(content) != expected_content_fields:
            raise ValueError(f"Stored revision {revision_id!r} has invalid content fields.")
        if (content.get("replaces") != record.get("replaces") or content.get("basis") != record.get("basis")
                or content.get("source_ref") != record.get("source_ref")
                or content.get("base_ref") != record.get("base_ref")):
            raise ValueError(f"Stored revision {revision_id!r} content does not match its fields.")
        if content.get("base_digest") is not None and content.get("base_digest") != record.get("base_digest"):
            raise ValueError(f"Stored revision {revision_id!r} content base_digest mismatch.")
        if _normalize_dependencies(content.get("depends_on")) != dependencies:
            raise ValueError(f"Stored revision {revision_id!r} content depends_on mismatch.")
        content_target = content.get("target")
        if target is None:
            if content_target is not None:
                raise ValueError(f"Stored revision {revision_id!r} content target mismatch.")
        else:
            normalized_content_target = _normalize_targets(content_target, label="stored content target")
            if normalized_content_target != targets:
                raise ValueError(f"Stored revision {revision_id!r} content target mismatch.")
        change = record.get("change")
        artifact = isinstance(target, dict) and target.get("kind") == "artifact"
        if action == "revoke":
            if change is not None:
                raise ValueError(f"Stored revoke {revision_id!r} must not carry change.")
            if content.get("change") is not None:
                raise ValueError(f"Stored revoke {revision_id!r} content must not carry change.")
            expected_by_key: dict[Any, Any] = {}
        else:
            if not isinstance(change, dict) or content.get("change") != change:
                raise ValueError(f"Stored revision {revision_id!r} has invalid change.")
            if artifact:
                if (effective != [target] or set(change) != {"value", "basis", "source_ref"}
                        or not record.get("source_ref") or record["source_ref"] != change["source_ref"]
                        or not record.get("basis") or record["basis"] != change["basis"]
                        or (status == "active" and record.get("expected_digest") != fingerprint(change["value"]))):
                    raise ValueError(f"Stored artifact proposal {revision_id!r} is inconsistent.")
                expected_by_key = {}
            else:
                expected_by_key = _change_expected_entries(change)
        applied = record.get("applied_changes")
        if not isinstance(applied, list):
            raise ValueError(f"Stored revision {revision_id!r} has invalid applied_changes.")
        seen_applied = set()
        for entry in applied:
            if not isinstance(entry, dict):
                raise ValueError(f"Stored revision {revision_id!r} has invalid applied_changes.")
            key = _change_storage_key(entry)
            expected = expected_by_key.get(key)
            if expected is None or not _entry_matches_expected(entry, expected):
                raise ValueError(f"Stored revision {revision_id!r} applied_changes does not match change.")
            if key in seen_applied:
                raise ValueError(f"Stored revision {revision_id!r} repeats an applied change.")
            seen_applied.add(key)
        restore = record.get("restore")
        if not isinstance(restore, list):
            raise ValueError(f"Stored revision {revision_id!r} has invalid restore.")
        restore_keys = set()
        for item in restore:
            if not isinstance(item, dict) or not isinstance(item.get("key"), list) or not item["key"]:
                raise ValueError(f"Stored revision {revision_id!r} has invalid restore.")
            key = tuple(item["key"])
            if key not in expected_by_key:
                raise ValueError(f"Stored revision {revision_id!r} restore does not match change.")
            entry = item.get("entry")
            if entry is not None and (not isinstance(entry, dict) or _change_storage_key(entry) != key):
                raise ValueError(f"Stored revision {revision_id!r} restore entry does not match its key.")
            restore_keys.add(key)
        if restore_keys != seen_applied:
            raise ValueError(f"Stored revision {revision_id!r} restore does not match applied_changes.")
        if action != "revoke" and not artifact and not applied and status == "active":
            if record.get("base_digest") != record.get("expected_digest"):
                raise ValueError(f"Active revision {revision_id!r} changed its target without applied_changes.")
        if status == "active":
            if action == "revoke":
                raise ValueError(f"Stored revoke {revision_id!r} cannot be active.")
            if not isinstance(record.get("expected_digest"), str) or not record["expected_digest"]:
                raise ValueError(f"Active revision {revision_id!r} requires expected_digest.")
        if status == "invalidated":
            invalidated = record.get("invalidated")
            if (not isinstance(invalidated, dict) or invalidated.get("revision_id") != revision_id
                    or not invalidated.get("reason")):
                raise ValueError(f"Invalidated revision {revision_id!r} requires invalidation detail.")
        if action == "revoke":
            old = history_by_id.get(record.get("replaces"))
            if old is None:
                raise ValueError(f"Stored revoke {revision_id!r} references an unknown revision.")
            old_effective = old.get("effective_targets") or []
            if [_address_key(item) for item in effective] != [_address_key(item) for item in old_effective]:
                raise ValueError(f"Stored revoke {revision_id!r} effective_targets do not match replaced revision.")
        if record.get("base_objects") is not None and not isinstance(record["base_objects"], list):
            raise ValueError(f"Stored revision {revision_id!r} has invalid base_objects.")
        if record.get("post_objects") is not None and not isinstance(record["post_objects"], list):
            raise ValueError(f"Stored revision {revision_id!r} has invalid post_objects.")
        if status == "active":
            bound = [{k: v for k, v in item.items() if k != "digest"}
                     for item in dependencies if "revision_id" not in item]
            bindings = record.get("dependency_digests", [])
            if not isinstance(bindings, list) or [
                    item.get("dependency") for item in bindings if isinstance(item, dict)] != bound:
                raise ValueError(f"Stored revision {revision_id!r} has inconsistent dependency bindings.")
        if record.get("dependency_digests") is not None:
            if not isinstance(record["dependency_digests"], list):
                raise ValueError(f"Stored revision {revision_id!r} has invalid dependency_digests.")
            for item in record["dependency_digests"]:
                if not isinstance(item, dict) or not isinstance(item.get("dependency"), dict):
                    raise ValueError(f"Stored revision {revision_id!r} has invalid dependency_digests.")
                _validate_stored_address(item["dependency"], label="stored dependency_digest")
                if item["dependency"]["kind"] == "artifact" and not item.get("digest"):
                    raise ValueError(f"Stored revision {revision_id!r} has an unbound artifact dependency.")
    for record in history:
        revision_id, action, status = record["revision_id"], record["action"], record["status"]
        if action == "propose" and record.get("replaces") is not None:
            raise ValueError(f"Stored propose {revision_id!r} must not set replaces.")
        if action in ("supersede", "revoke") and not record.get("replaces"):
            raise ValueError(f"Stored {action} {revision_id!r} requires replaces.")
        if action in ("supersede", "revoke") and record.get("replaces") not in history_by_id:
            raise ValueError(f"Stored {action} {revision_id!r} references an unknown revision.")
        if status == "superseded":
            replacement = history_by_id.get(record.get("superseded_by"))
            if (replacement is None or replacement.get("action") != "supersede"
                    or replacement.get("replaces") != revision_id):
                raise ValueError(f"Superseded revision {revision_id!r} has no matching replacement.")
        if status == "revoked":
            replacement = history_by_id.get(record.get("revoked_by"))
            if (replacement is None or replacement.get("action") != "revoke"
                    or replacement.get("replaces") != revision_id or replacement.get("status") != "applied"):
                raise ValueError(f"Revoked revision {revision_id!r} has no matching revocation.")
        if action in ("supersede", "revoke") and status in ("active", "applied"):
            previous = history_by_id[record["replaces"]]
            if action == "supersede":
                if previous.get("status") != "superseded" or previous.get("superseded_by") != revision_id:
                    raise ValueError(f"Supersede {revision_id!r} does not match the replaced revision.")
            elif previous.get("status") != "revoked" or previous.get("revoked_by") != revision_id:
                raise ValueError(f"Revoke {revision_id!r} does not match the replaced revision.")
        seen = set()
        current = record
        while current and current.get("replaces"):
            ref = current["replaces"]
            if ref in seen or ref == current.get("revision_id"):
                raise ValueError("Stored revision history contains a replaces cycle.")
            seen.add(ref)
            current = history_by_id.get(ref)
    return history_by_id


def _invalidate_overlaps(official_state, history, changes, new_changes, state, *, keep_id=None):
    """Invalidate active judgments whose business objects are being overturned."""
    changed = False
    for record in history:
        if record.get("status") != "active" or record.get("revision_id") == keep_id:
            continue
        if not _changes_conflict(record.get("applied_changes") or [], new_changes, state):
            continue
        record["status"] = "invalidated"
        record["invalidated"] = _invalidation(record, "overridden")
        changes = _remove_applied(changes, record, history)
        _scrub_restores(history, record)
        changed = True
    if changed:
        state, _ = _effective_state(official_state, history, changes)
    return changes, state


def merge_changes(previous, incoming, issues, evidence=None):
    """Validate stored corrections and overlay legacy changes without collapsing route subfields."""
    if previous is None:
        previous = []
    if not isinstance(previous, list):
        raise ValueError("Stored corrections must be a list.")
    if incoming is None:
        incoming = []
    if not isinstance(incoming, list):
        raise ValueError("Corrections must be a list.")
    changes = []
    for entry in previous:
        if not isinstance(entry, dict):
            raise ValueError("Stored corrections must contain objects.")
        changes.extend(update_changes([], [entry], issues, evidence))
    if incoming:
        # Validate the caller's batch atomically with its original indices before
        # merging individual fields into the preserved flat correction list.
        update_changes([], incoming, issues, evidence)
    for raw in incoming:
        if not isinstance(raw, dict):
            raise ValueError("Each correction must be an object.")
        validated = update_changes([], [raw], issues, evidence)
        if raw.get("remove"):
            kind = raw.get("type")
            if kind in ("route", "electrical"):
                changes = [entry for entry in changes
                           if not (entry.get("type") == kind
                                   and entry.get("region_id") == raw.get("region_id")
                                   and entry.get("route_id") == raw.get("route_id"))]
            else:
                key = _change_storage_key(raw)
                changes = [entry for entry in changes if _change_storage_key(entry) != key]
            continue
        if raw.get("type") == "route":
            prior = [entry for entry in changes if entry.get("type") == "route"
                     and entry.get("region_id") == raw.get("region_id")
                     and entry.get("route_id") == raw.get("route_id")]
            prior.sort(key=lambda entry: bool(entry.get("ordered_module_ids")))
            validated = update_changes(prior, [raw], issues, evidence)
            validated = [entry for entry in validated if entry.get("type") == "route"
                         and entry.get("region_id") == raw.get("region_id")
                         and entry.get("route_id") == raw.get("route_id")]
        keys = {_change_storage_key(entry) for entry in validated}
        changes = [entry for entry in changes if _change_storage_key(entry) not in keys]
        changes.extend(deepcopy(validated))
    return changes


def apply_revisions(previous_history, previous_changes, incoming, issues, *, evidence=None, state=None):
    """Apply structured revisions and return effective changes, history and invalidations."""
    history = deepcopy(previous_history or [])
    if not isinstance(previous_history, (list, type(None))):
        raise ValueError("previous_history must be a list.")
    changes = deepcopy(previous_changes or [])
    if not isinstance(previous_changes, (list, type(None))):
        raise ValueError("previous_changes must be a list.")
    if incoming is None:
        incoming = []
    if not isinstance(incoming, list):
        raise ValueError("incoming revisions must be a list.")
    official_state = deepcopy(state) if state is not None else semantic_state()
    history_by_id = _validate_history(history)
    for record in reversed(history):
        if record.get("status") != "active":
            changes = _remove_applied(changes, record, history)
    for record in history:
        if record.get("status") != "active":
            _scrub_restores(history, record)
    invalidations: list[Any] = []
    changes, state_now = _revalidate_active(official_state, history, changes, history_by_id, invalidations)
    for raw in incoming:
        prepared = _prepare_revision(raw, history_by_id, changes, issues, evidence, state_now)
        revision_id = prepared["revision_id"]
        existing = history_by_id.get(revision_id)
        if existing is not None:
            if existing.get("content") == prepared.get("content"):
                continue
            raise ValueError(f"Duplicate revision_id with different content: {revision_id!r}.")
        if prepared["action"] == "revoke":
            old = history_by_id[prepared["replaces"]]
            changes = _remove_applied(changes, old, history)
            _scrub_restores(history, old)
            old["status"] = "revoked"
            old["revoked_by"] = revision_id
            record = _history_record(prepared, status="applied")
            history.append(record)
            history_by_id[revision_id] = record
            changes, state_now = _revalidate_active(
                official_state, history, changes, history_by_id, invalidations)
            continue
        failed = _check_binding(prepared, state_now, history_by_id)
        if failed is not None:
            record = _history_record(prepared, status="invalidated", invalidated=failed)
            history.append(record)
            history_by_id[revision_id] = record
            invalidations.append(failed)
            continue
        keep_id = prepared.get("replaces") if prepared["action"] == "supersede" else None
        changes, state_now = _invalidate_overlaps(
            official_state, history, changes, prepared["normalized_changes"], state_now,
            keep_id=keep_id,
        )
        working = state_now
        old = None
        if prepared["action"] == "supersede":
            old = history_by_id[prepared["replaces"]]
            trial_history = deepcopy(history)
            trial_old = next(item for item in trial_history if item["revision_id"] == old["revision_id"])
            trial_old["status"] = "superseded"
            trial_old["superseded_by"] = revision_id
            trial_changes = _remove_applied(changes, old, history)
            working, _ = _effective_state(official_state, trial_history, trial_changes)
        keys = _change_object_keys(prepared["normalized_changes"], working)
        base_objects = _snapshot_objects(working, keys)
        post_state = _overlay_changes(working, prepared["normalized_changes"])
        artifact = prepared["effective_targets"][0]["kind"] == "artifact"
        if artifact:
            # The proposed value is a postcondition. Only the normal producer can satisfy it.
            expected_digest = fingerprint(prepared["change"]["value"])
            official_state.setdefault("awaiting_rebuild", set()).add(revision_id)
        else:
            expected_digest = _combined_digest(post_state, prepared["effective_targets"])
        if expected_digest is None:
            failed = _invalidation(prepared, "target_missing")
            record = _history_record(prepared, status="invalidated", invalidated=failed)
            history.append(record)
            history_by_id[revision_id] = record
            invalidations.append(failed)
            continue
        if old is not None:
            changes = _remove_applied(changes, old, history)
            _scrub_restores(history, old)
            old["status"] = "superseded"
            old["superseded_by"] = revision_id
        if artifact:
            updated, applied, restore = changes, [], []
        else:
            updated, applied, restore = _apply_with_restore(changes, prepared["change"], issues, evidence)
        post_objects = _snapshot_objects(post_state, keys)
        dependency_digests = _dependency_digests(post_state, prepared["depends_on"])
        record = _history_record(
            prepared, status="active", changes=applied, expected_digest=expected_digest,
            dependency_digests=dependency_digests, base_objects=base_objects, post_objects=post_objects,
        )
        record["restore"] = restore
        changes = updated
        history.append(record)
        history_by_id[revision_id] = record
        changes, state_now = _revalidate_active(
            official_state, history, changes, history_by_id, invalidations)
    _validate_history(history)
    invalidations = [deepcopy(record["invalidated"]) for record in history
                     if record.get("status") == "invalidated"]
    return {
        "changes": changes,
        "history": history,
        "invalidations": invalidations,
        "active": [record for record in history if record.get("status") == "active"],
    }
