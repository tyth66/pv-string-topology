"""Reconcile model observations with compiled electrical relations."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping
from math import isfinite
from typing import Any, Literal, get_args

from shapely import box as shape_box, union_all

from .artifacts import fingerprint
from .evidence import validate_status_evidence
from .registration import registration_metrics


SeriesField = Literal["membership", "order"]
ConnectionField = Literal["inverter", "mppt", "terminal"]
ParentField = Literal["target"]
RelationField = Literal[SeriesField, ConnectionField, ParentField, "connection_order"]
CONNECTION_ORDER_FIELD = "connection_order"
RELATION_FIELDS = {
    "series": get_args(SeriesField),
    "string_connections": get_args(ConnectionField),
    "terminal_mppts": get_args(ParentField),
    "mppt_inverters": get_args(ParentField),
}


class RelationConfirmationError(ValueError):
    """The model decisions do not cover or match the selected electrical relations."""


def _relation_rows(topology):
    relations = topology.get("relations") or {}
    rows = {}
    for name, fields in RELATION_FIELDS.items():
        for row in relations.get(name) or []:
            identifier = row.get("uid")
            for field in fields:
                if field in row:
                    rows[(identifier, field)] = (name, row)
            if name == "string_connections" and row.get(CONNECTION_ORDER_FIELD) is not None:
                rows[(identifier, CONNECTION_ORDER_FIELD)] = (name, row)
    return rows


def _relation_assessments(topology):
    return {key: row[key[1]] for key, (_name, row) in _relation_rows(topology).items()}


def required_relation_decisions(topology):
    return list(_relation_rows(topology))


def _relation_value_from(name, row, field):
    if name == "series":
        if field == "membership":
            return list(row.get("module_uids") or [])
        ordered = row.get("ordered_module_uids")
        return list(ordered) if ordered is not None else None
    if field == CONNECTION_ORDER_FIELD:
        order = row.get(field)
        return order.get("value") if isinstance(order, Mapping) else None
    assessment = row.get(field)
    if not isinstance(assessment, Mapping) or assessment.get("status") == "unresolved":
        return None
    return assessment.get("target_uid")


def _same_json_value(left, right):
    try:
        return fingerprint(left) == fingerprint(right)
    except (TypeError, ValueError):
        return False


def relation_value(topology, target_object, field):
    key = (target_object, field)
    row = _relation_rows(topology).get(key)
    if row is None:
        raise RelationConfirmationError(f"Unknown topology relation: {target_object}.{field}")
    return _relation_value_from(row[0], row[1], field)


def _dependency_fields(name, field):
    if name == "series" and field == "order":
        return ("membership",)
    if name == "string_connections":
        if field == "mppt":
            return ("inverter",)
        if field == "terminal":
            return ("inverter", "mppt")
        if field == CONNECTION_ORDER_FIELD:
            return ("inverter", "mppt", "terminal")
    return ()


def _bbox(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    if any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in value):
        return None
    bbox = tuple(float(item) for item in value)
    if not all(isfinite(item) for item in bbox) or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
        return None
    return bbox


def _surface_units(ledger, topology):
    result = {}
    for unit in (ledger or {}).get("units") or []:
        if not isinstance(unit, Mapping):
            continue
        ref = unit.get("source_ref") or {}
        key = (ref.get("source_id") or "main", ref.get("page"), ref.get("layout"))
        if isinstance(unit.get("unit_id"), str):
            result[key] = unit["unit_id"]
    for region in (topology.get("source") or {}).get("regions") or []:
        if not isinstance(region, Mapping):
            continue
        key = (region.get("source_id") or "main", region.get("page"), region.get("layout"))
        if isinstance(region.get("unit_id"), str):
            result.setdefault(key, region["unit_id"])
    return result


def _resolve_locator(reference, topology, surfaces, units_by_id, regions_by_id):
    if not isinstance(reference, Mapping):
        return None
    bbox = _bbox(reference.get("bbox"))
    if bbox is None:
        return None
    region = regions_by_id.get(reference.get("region_id")) or {}
    source_id = reference.get("source_id") or region.get("source_id") or "main"
    page = reference.get("page") if reference.get("page") is not None else region.get("page")
    layout = reference.get("layout") if reference.get("layout") is not None else region.get("layout")
    unit_id = reference.get("unit_id") or region.get("unit_id")
    if unit_id is None and (page is not None or layout is not None):
        unit_id = surfaces.get((source_id, page, layout))
    if unit_id is None:
        return None
    if page is None and layout is None:
        source = (units_by_id.get(unit_id) or {}).get("source_ref") or {}
        source_id = source.get("source_id") or source_id
        page = source.get("page")
        layout = source.get("layout")
    coordinate_frame = reference.get("coordinate_frame") or (
        "pdf_display_pt" if page is not None else "drawing_xy"
    )
    locator = {
        "source_id": source_id,
        "unit_id": unit_id,
        "coordinate_frame": coordinate_frame,
        "bbox": list(bbox),
    }
    if page is not None:
        locator["page"] = page
    if layout is not None:
        locator["layout"] = layout
    return locator


def _surface(locator):
    return (
        locator.get("source_id") or "main",
        locator.get("unit_id"),
        locator.get("page"),
        locator.get("layout"),
        locator.get("coordinate_frame"),
    )


def _contains(outer, inner):
    return (outer[0] <= inner[0] + 1e-6 and outer[1] <= inner[1] + 1e-6
            and outer[2] >= inner[2] - 1e-6 and outer[3] >= inner[3] - 1e-6)


def _normalize_locators(references, topology, surfaces, units_by_id, regions_by_id):
    unique = []
    seen = set()
    for reference in references:
        locator = _resolve_locator(reference, topology, surfaces, units_by_id, regions_by_id)
        if locator is None:
            continue
        identity = fingerprint(locator)
        if identity in seen:
            continue
        seen.add(identity)
        unique.append(locator)
    kept = []
    for index, locator in enumerate(unique):
        if any(
            index != other_index
            and _surface(other) == _surface(locator)
            and _contains(_bbox(other["bbox"]), _bbox(locator["bbox"]))
            for other_index, other in enumerate(unique)
        ):
            continue
        kept.append(locator)
    return kept


def _append_refs(target, value):
    if isinstance(value, Mapping):
        if value.get("bbox") is not None:
            target.append(value)
    elif isinstance(value, list):
        for item in value:
            _append_refs(target, item)


def _relation_context(topology, ledger=None):
    rows = _relation_rows(topology)
    surfaces = _surface_units(ledger, topology)
    units_by_id = {
        row["unit_id"]: row for row in (ledger or {}).get("units") or []
        if isinstance(row, Mapping) and isinstance(row.get("unit_id"), str)
    }
    regions_by_id: dict[str, Mapping[str, Any]] = {}
    for source in ((ledger or {}).get("regions") or [], (topology.get("source") or {}).get("regions") or []):
        for row in source:
            if isinstance(row, Mapping) and isinstance(row.get("region_id"), str):
                regions_by_id.setdefault(row["region_id"], row)
    strings = {}
    for row in topology.get("strings") or []:
        identifier = row.get("string_uid") or row.get("uid")
        if identifier is not None:
            strings[identifier] = row
    connections = defaultdict(list)
    for row in topology.get("connection_observations") or []:
        if isinstance(row, Mapping) and row.get("string_uid") is not None:
            connections[row["string_uid"]].append(row)
    devices = {}
    drawing_device_codes = set()
    device_groups = topology.get("devices") or {}
    if not device_groups:
        device_groups = {name: topology.get(name) or [] for name in ("inverters", "mppts", "terminals")}
    for group in device_groups.values():
        for row in group or []:
            if isinstance(row, Mapping) and isinstance(row.get("uid"), str):
                devices[row["uid"]] = row
                if row.get("original_code") is not None:
                    drawing_device_codes.add(str(row["original_code"]))
    source = topology.get("source") or {}
    groups = defaultdict(list)
    for row in source.get("inverter_groups") or []:
        if isinstance(row, Mapping):
            for code in (row.get("inverter_id"), row.get("group_id")):
                if code is not None:
                    groups[str(code)].append(row)
    systems = defaultdict(list)
    tracks = defaultdict(list)
    for row in topology.get("system_inverters") or []:
        if not isinstance(row, Mapping) or row.get("inverter_id") is None:
            continue
        code = str(row["inverter_id"])
        systems[code].append(row)
        for track in row.get("tracks") or []:
            if isinstance(track, Mapping) and track.get("code") is not None:
                tracks[(code, str(track["code"]))].append((row, track))
    mppt_inventory = defaultdict(list)
    for row in source.get("mppt_inventory") or []:
        if isinstance(row, Mapping) and row.get("inverter_id") is not None and row.get("mppt") is not None:
            mppt_inventory[(str(row["inverter_id"]), str(row["mppt"]))].append(row)
    terminal_inventory = defaultdict(list)
    for row in source.get("terminal_inventory") or []:
        if (isinstance(row, Mapping) and row.get("inverter_id") is not None
                and row.get("mppt") is not None and row.get("terminal") is not None):
            terminal_inventory[(str(row["inverter_id"]), str(row["mppt"]), str(row["terminal"]))].append(row)
    obs_by_inverter = defaultdict(list)
    obs_by_mppt = defaultdict(list)
    obs_by_terminal = defaultdict(list)
    for rows_for_string in connections.values():
        for row in rows_for_string:
            inverter, mppt, terminal = row.get("inverter_id"), row.get("mppt"), row.get("terminal")
            if inverter is not None:
                obs_by_inverter[str(inverter)].append(row)
            if inverter is not None and mppt is not None:
                obs_by_mppt[(str(inverter), str(mppt))].append(row)
            if inverter is not None and mppt is not None and terminal is not None:
                obs_by_terminal[(str(inverter), str(mppt), str(terminal))].append(row)
    return {
        "topology": topology,
        "ledger": ledger,
        "rows": rows,
        "surfaces": surfaces,
        "units_by_id": units_by_id,
        "regions_by_id": regions_by_id,
        "strings": strings,
        "connections": connections,
        "devices": devices,
        "drawing_device_codes": drawing_device_codes,
        "groups": groups,
        "systems": systems,
        "tracks": tracks,
        "mppt_inventory": mppt_inventory,
        "terminal_inventory": terminal_inventory,
        "obs_by_inverter": obs_by_inverter,
        "obs_by_mppt": obs_by_mppt,
        "obs_by_terminal": obs_by_terminal,
        "access_tables": [row for row in source.get("access_tables") or [] if isinstance(row, Mapping)],
        "locator_cache": {},
        "binding_cache": {},
    }


def _device_code(context, identifier):
    row = context["devices"].get(identifier) or {}
    code = row.get("original_code") or row.get("code")
    return str(code) if code is not None else None


def _target_code(row, observation, level):
    assessment = row.get(level) if isinstance(row.get(level), Mapping) else {}
    code = assessment.get("observed_code")
    if code is None:
        code = observation.get("inverter_id" if level == "inverter" else level)
    return str(code) if code is not None else None


def _obs_refs(rows, field):
    refs: list[Mapping[str, Any]] = []
    for row in rows:
        _append_refs(refs, row.get(field))
    return refs


def _inverter_refs(context, inverter_code, observation=None):
    refs: list[Mapping[str, Any]] = []
    if observation is not None:
        _append_refs(refs, observation.get("inverter_source_ref"))
    if refs:
        return refs
    if inverter_code is not None:
        for row in context["groups"].get(inverter_code, []):
            _append_refs(refs, row.get("source_ref"))
            _append_refs(refs, row.get("source_refs"))
        if refs:
            return refs
        for row in context["systems"].get(inverter_code, []):
            _append_refs(refs, row.get("source_refs"))
            _append_refs(refs, row.get("source_ref"))
        if refs:
            return refs
        return _obs_refs(context["obs_by_inverter"].get(inverter_code, []), "inverter_source_ref")
    return refs


def _mppt_refs(context, inverter_code, mppt_code):
    refs: list[Mapping[str, Any]] = []
    if inverter_code is not None and mppt_code is not None:
        refs.extend(_obs_refs(context["obs_by_mppt"].get((inverter_code, mppt_code), []), "mppt_source_ref"))
        if refs:
            return refs
        for row in context["mppt_inventory"].get((inverter_code, mppt_code), []):
            _append_refs(refs, row.get("source_ref"))
        if refs:
            return refs
        for _system, track in context["tracks"].get((inverter_code, mppt_code), []):
            _append_refs(refs, track.get("source_ref"))
            _append_refs(refs, track.get("system_ref"))
        if refs:
            return refs
    if inverter_code is not None and inverter_code in context["drawing_device_codes"]:
        return refs
    if mppt_code is not None:
        for (_inverter, mppt), rows in context["obs_by_mppt"].items():
            if mppt == mppt_code:
                refs.extend(_obs_refs(rows, "mppt_source_ref"))
        for (_inverter, mppt), rows in context["mppt_inventory"].items():
            if mppt == mppt_code:
                for row in rows:
                    _append_refs(refs, row.get("source_ref"))
        for (_inverter, mppt), rows in context["tracks"].items():
            if mppt == mppt_code:
                for _system, track in rows:
                    _append_refs(refs, track.get("source_ref"))
                    _append_refs(refs, track.get("system_ref"))
    return refs


def _terminal_refs(context, inverter_code, mppt_code, terminal_code):
    refs: list[Mapping[str, Any]] = []
    if inverter_code is not None and mppt_code is not None and terminal_code is not None:
        refs.extend(_obs_refs(
            context["obs_by_terminal"].get((inverter_code, mppt_code, terminal_code), []),
            "terminal_source_ref",
        ))
        if refs:
            return refs
        for row in context["terminal_inventory"].get((inverter_code, mppt_code, terminal_code), []):
            _append_refs(refs, row.get("source_ref"))
            _append_refs(refs, row.get("usage_source_ref"))
        return refs
    if terminal_code is not None:
        for (_inverter, _mppt, terminal), rows in context["terminal_inventory"].items():
            if terminal == terminal_code:
                for row in rows:
                    _append_refs(refs, row.get("source_ref"))
                    _append_refs(refs, row.get("usage_source_ref"))
    return refs


def _string_anchor(context, row):
    refs: list[Mapping[str, Any]] = []
    for observation in context["connections"].get(row.get("string_uid"), []):
        _append_refs(refs, observation.get("source_ref"))
    if not refs:
        _append_refs(refs, (context["strings"].get(row.get("string_uid")) or {}).get("source_ref"))
    return refs


def _order_refs(context, row, observation, inverter_code):
    refs: list[Mapping[str, Any]] = []
    order = row.get(CONNECTION_ORDER_FIELD)
    if isinstance(order, Mapping):
        _append_refs(refs, order.get("source_ref"))
        _append_refs(refs, order.get("source_refs"))
    diagram_rows = []
    for system in context["systems"].get(inverter_code, []):
        for item in system.get("diagram_rows") or []:
            if isinstance(item, Mapping):
                diagram_rows.append(item)
                _append_refs(refs, item.get("source_ref"))
                _append_refs(refs, item.get("source_refs"))
    has_block = isinstance(observation, Mapping) and bool(observation.get("inverter_source_ref"))
    if not has_block and not diagram_rows:
        tables = context["access_tables"]
        matching = [
            table for table in tables
            if inverter_code is not None and str(table.get("inverter_id") or table.get("group_id")) == inverter_code
        ]
        if not matching and len(tables) == 1:
            matching = tables
        for table in matching:
            _append_refs(refs, table.get("source_ref"))
        if not refs:
            for system in context["systems"].get(inverter_code, []):
                _append_refs(refs, system.get("source_refs"))
    return refs


def _required_locators(context, key):
    cached = context["locator_cache"].get(key)
    if cached is not None:
        return cached
    name, row = context["rows"][key]
    field = key[1]
    assessment = row.get(field) if isinstance(row.get(field), Mapping) else {}
    refs: list[Mapping[str, Any]] = []
    _append_refs(refs, row.get("source_ref"))
    _append_refs(refs, row.get("source_refs"))
    _append_refs(refs, assessment.get("source_ref"))
    _append_refs(refs, assessment.get("source_refs"))
    if name == "series":
        string = context["strings"].get(row.get("string_uid")) or {}
        _append_refs(refs, string.get("source_ref"))
        _append_refs(refs, string.get("source_refs"))
    elif name == "string_connections":
        observation_rows = context["connections"].get(row.get("string_uid")) or []
        observation = observation_rows[0] if observation_rows else {}
        inv_code = _target_code(row, observation, "inverter")
        mppt_code = _target_code(row, observation, "mppt")
        terminal_code = _target_code(row, observation, "terminal")
        refs.extend(_string_anchor(context, row))
        if field == "inverter":
            refs.extend(_inverter_refs(context, inv_code, observation))
        elif field == "mppt":
            refs.extend(_inverter_refs(context, inv_code, observation))
            refs.extend(_mppt_refs(context, inv_code, mppt_code))
        elif field == "terminal":
            refs.extend(_inverter_refs(context, inv_code, observation))
            refs.extend(_mppt_refs(context, inv_code, mppt_code))
            refs.extend(_terminal_refs(context, inv_code, mppt_code, terminal_code))
        elif field == CONNECTION_ORDER_FIELD:
            refs.extend(_inverter_refs(context, inv_code, observation))
            if mppt_code is not None:
                refs.extend(_mppt_refs(context, inv_code, mppt_code))
            if terminal_code is not None:
                refs.extend(_terminal_refs(context, inv_code, mppt_code, terminal_code))
            refs.extend(_order_refs(context, row, observation, inv_code))
    elif name == "mppt_inverters":
        child_code = _device_code(context, row.get("source_uid"))
        target = assessment.get("target_uid") if assessment.get("status") != "unresolved" else None
        parent_code = _device_code(context, target)
        refs.extend(_mppt_refs(context, parent_code, child_code))
        refs.extend(_inverter_refs(context, parent_code))
    elif name == "terminal_mppts":
        child_code = _device_code(context, row.get("source_uid"))
        parent_uid = assessment.get("target_uid") if assessment.get("status") != "unresolved" else None
        parent_code = _device_code(context, parent_uid)
        parent_relation = next(
            (item for item in context["rows"].values()
             if item[0] == "mppt_inverters" and item[1].get("source_uid") == parent_uid),
            None,
        )
        inverter_uid = (parent_relation[1].get("target") or {}).get("target_uid") if parent_relation else None
        inverter_code = _device_code(context, inverter_uid)
        refs.extend(_terminal_refs(context, inverter_code, parent_code, child_code))
        refs.extend(_mppt_refs(context, inverter_code, parent_code))
        refs.extend(_inverter_refs(context, inverter_code))
        if parent_uid is None:
            refs.extend(_terminal_refs(context, None, None, child_code))
    locators = _normalize_locators(
        refs,
        context["topology"],
        context["surfaces"],
        context["units_by_id"],
        context["regions_by_id"],
    )
    context["locator_cache"][key] = locators
    return locators


def series_path_proof(row):
    """Require a single original trace supporting the member set and every consecutive edge."""
    if any(row.get(k) != "supported" for k in ("reverse_status", "membership_reverse_status", "label_binding_status")):
        return None
    for field in ("membership", "order"):
        item = row[field]
        if item["status"] != "confirmed" or item.get("method") != "computed" or not item.get("evidence_uids"):
            return None
    path = row.get("ordered_module_uids") or []
    edges = row.get("edge_observations") or []
    if (len(path) < 2 or len(set(path)) != len(path) or sorted(path) != sorted(row["module_uids"])
            or len(edges) != len(path)-1 or row.get("unresolved_edges") or row.get("confirmed_segments")):
        return None
    common = set(row["membership"]["evidence_uids"])
    for a, b, edge in zip(path[:-1], path[1:], edges, strict=True):
        if edge["module_uids"] != [a, b]:
            return None
        common.intersection_update(edge["evidence_uids"])
    if not common or not all(common):
        return None
    return dict(rule="continuous_path_v1", trace_uids=sorted(common), path_digest=fingerprint(path))


def _binding(context, key):
    cached = context["binding_cache"].get(key)
    if cached is not None:
        return cached
    name, row = context["rows"][key]
    field = key[1]
    assessment = row.get(field) if isinstance(row.get(field), Mapping) else {}
    dependencies = []
    for dependency in _dependency_fields(name, field):
        target = row.get(dependency)
        if isinstance(target, Mapping):
            dependencies.append({
                "field": dependency,
                "status": target.get("status"),
                "value": _relation_value_from(name, row, dependency),
            })
    binding = {
        "status": assessment.get("status"),
        "value": _relation_value_from(name, row, field),
        "dependencies": dependencies,
        "evidence_digest": fingerprint({
            "source_refs": _required_locators(context, key),
            "evidence_uids": sorted(set(assessment.get("evidence_uids") or [])),
        }),
    }
    if name == "series" and (proof := series_path_proof(row)):
        binding["path_proof"] = proof
    context["binding_cache"][key] = binding
    return binding


def relation_confirmation_binding(topology, target_object, field, *, ledger=None):
    """Return the server-derived value, dependency and evidence binding for one relation."""
    context = _relation_context(topology, ledger)
    key = (target_object, field)
    if key not in context["rows"]:
        raise RelationConfirmationError(f"Unknown topology relation: {target_object}.{field}")
    return _binding(context, key)


def relation_confirmation_requirements(topology, ledger=None, *, unit_ids=None):
    """List relations, exact values and original drawing areas required for confirmation."""
    context = _relation_context(topology, ledger)
    selected_units = set(unit_ids) if unit_ids is not None else None
    requirements = []
    for key in context["rows"]:
        locators = _required_locators(context, key)
        involved = sorted({locator["unit_id"] for locator in locators})
        if selected_units is not None and involved and not selected_units.intersection(involved):
            continue
        binding = _binding(context, key)
        requirements.append({
            "target_object": key[0],
            "field": key[1],
            "status": binding["status"],
            "value": binding["value"],
            "dependencies": binding["dependencies"],
            "source_refs": locators,
            "unit_ids": involved,
        })
    return requirements


def validate_evidence_class(decision):
    validate_status_evidence(
        decision["status"],
        decision["evidence_class"],
        label="confirmation",
    )


def _check_relation_decision(context, decision):
    validate_evidence_class(decision)
    key = (decision["target_object"], decision["field"])
    if key not in context["rows"]:
        raise RelationConfirmationError(f"Unknown topology relation: {key[0]}.{key[1]}")
    name, row = context["rows"][key]
    binding = _binding(context, key)
    if "binding" in decision:
        stored = decision["binding"]
        fields: tuple[str, ...] = ("status", "value", "dependencies", "evidence_digest")
        if isinstance(stored, Mapping) and "path_proof" in stored:
            fields = (*fields, "path_proof")
        matches = isinstance(stored, Mapping) and set(stored) == set(fields)
        matches = matches and set(fields) <= binding.keys()
        if matches:
            matches = all(_same_json_value(stored[field], binding[field]) for field in fields)
            if context["ledger"] is None:
                matches = matches or all(
                    _same_json_value(stored[field], binding[field])
                    for field in fields if field != "evidence_digest"
                )
        if not matches:
            raise RelationConfirmationError(
                f"Topology changed after confirmation for {key[0]}.{key[1]}. "
                "Review the selected relations again."
            )
    actual = row.get(key[1])
    actual_status = actual.get("status") if isinstance(actual, Mapping) else None
    observed = decision["status"]
    if (observed == "unresolved") != (actual_status == "unresolved"):
        raise RelationConfirmationError(
            f"Recheck {key[0]}.{key[1]} against the drawing: model={observed}, topology={actual_status}. "
            "Correct the extraction or review the field again before confirming."
        )
    if "value" in decision and not _same_json_value(decision["value"], binding["value"]):
        raise RelationConfirmationError(
            f"Confirmation value for {key[0]}.{key[1]} does not match current topology."
        )
    return name, row, binding


def validate_relation_statuses(decisions, topology, ledger=None):
    context = _relation_context(topology, ledger)
    for decision in decisions:
        _check_relation_decision(context, decision)


def _decisions_by_batch(document):
    result = {}
    for batch in document.get("batches") or []:
        for decision in batch.get("decisions") or []:
            result[(decision["target_object"], decision["field"])] = (decision, batch)
    return result


def unique_decisions(document):
    decisions: dict[Any, Any] = {}
    for batch in document.get("batches") or []:
        for decision in batch.get("decisions") or []:
            key = (decision["target_object"], decision["field"])
            previous = decisions.get(key)
            if previous is not None:
                detail = "repeated" if previous == decision else "conflicting"
                raise RelationConfirmationError(
                    f"model confirmation has {detail} decisions for {key[0]}.{key[1]}"
                )
            decisions[key] = decision
    return decisions


def _recorded_nonoverlay_view(ledger, reference):
    if not isinstance(reference, Mapping):
        return False
    unit_id = reference.get("unit_id")
    if not isinstance(unit_id, str) or not any(
        isinstance(unit, Mapping) and unit.get("unit_id") == unit_id
        for unit in ledger.get("units") or []
    ):
        return False
    bbox = _bbox(reference.get("bbox"))
    if bbox is None or reference.get("coordinate_frame") is None:
        return False
    for view in ledger.get("views") or []:
        if not isinstance(view, Mapping) or view.get("overlay") is not False or view.get("overview"):
            continue
        source = view.get("source_ref") or {}
        if view.get("unit_id") != unit_id and source.get("unit_id") != unit_id:
            continue
        if (source.get("source_id") or "main") != (reference.get("source_id") or "main"):
            continue
        if any(reference.get(field) != source.get(field)
               for field in ("unit_id", "page", "layout", "coordinate_frame")
               if reference.get(field) is not None):
            continue
        if _bbox(source.get("bbox")) == bbox:
            return True
    return False


def _same_surface(left, right):
    if (left.get("source_id") or "main") != (right.get("source_id") or "main"):
        return False
    if left.get("unit_id") != right.get("unit_id") or left.get("coordinate_frame") != right.get("coordinate_frame"):
        return False
    for field in ("page", "layout"):
        if right.get(field) is not None and left.get(field) != right.get(field):
            return False
    return True


def _covered(references, required):
    areas = []
    required_bbox = _bbox(required.get("bbox"))
    for reference in references:
        bbox = _bbox(reference.get("bbox"))
        if bbox is not None and _same_surface(reference, required):
            areas.append(shape_box(*bbox))
    return bool(areas) and union_all(areas).buffer(1e-6).covers(shape_box(*required_bbox))


def missing_original_views(requirements, references):
    """Return distinct view_unit requests for required areas not covered by the original views."""
    locators = {
        _view_identity(ref): ref
        for row in requirements if row["needs_confirmation"]
        for ref in row["source_refs"]
    }
    requests = []
    for ref in locators.values():
        if _covered(references, ref):
            continue
        bbox, scale = ref["bbox"], 1
        x, y, r, b = bbox
        if ref["coordinate_frame"] == "pdf_display_pt" and max(r - x, b - y) < 96:
            # Leave neighboring labels and wiring visible around small PDF text.
            bbox, scale = [x - 48, y - 48, r + 48, b + 48], 6
        requests.append({"unit_id": ref["unit_id"], "bbox": bbox, "scale": scale})
    return requests


def _view_identity(reference):
    return (
        reference.get("source_id") or "main",
        reference.get("unit_id"),
        reference.get("page"),
        reference.get("layout"),
        reference.get("coordinate_frame"),
        _bbox(reference.get("bbox")),
    )


def _validate_decision_evidence(context, decision, batch):
    ledger = context["ledger"]
    if ledger is None:
        return
    required = _required_locators(context, (decision["target_object"], decision["field"]))
    if "source_refs" in decision:
        references = decision["source_refs"]
        if not isinstance(references, list) or not references:
            raise RelationConfirmationError(
                f"decision source_refs for {decision['target_object']}.{decision['field']} must be non-empty"
            )
        batch_views = {_view_identity(item) for item in batch.get("source_refs") or [] if isinstance(item, Mapping)}
        batch_units = set(batch.get("unit_ids") or [])
        for reference in references:
            if not isinstance(reference, Mapping) or reference.get("unit_id") not in batch_units:
                raise RelationConfirmationError("confirmation source_ref must identify a unit in the batch")
            if not _recorded_nonoverlay_view(ledger, reference):
                raise RelationConfirmationError(
                    f"confirmation source_ref for unit {reference.get('unit_id')} must match a recorded non-overlay original view"
                )
            if _view_identity(reference) not in batch_views:
                raise RelationConfirmationError(
                    f"decision source_refs for {decision['target_object']}.{decision['field']} must be listed in batch source_refs"
                )
        references = [dict(reference) for reference in references]
    else:
        references = [dict(reference) for reference in batch.get("source_refs") or [] if isinstance(reference, Mapping)]
    for locator in required:
        if not _covered(references, locator):
            raise RelationConfirmationError(
                f"confirmation evidence for {decision['target_object']}.{decision['field']} "
                f"does not cover original drawing location {locator}"
            )


def validate_relation_coverage(document, topology, ledger=None):
    context = _relation_context(topology, ledger)
    required = set(context["rows"])
    decisions_by_batch = _decisions_by_batch(document)
    decisions = unique_decisions(document)
    missing = sorted(required - decisions.keys())
    if missing:
        raise RelationConfirmationError(f"model confirmation is missing topology relations: {missing[:20]}")
    unknown = sorted(decisions.keys() - required)
    if unknown:
        raise RelationConfirmationError(f"model confirmation contains stale topology relations: {unknown[:20]}")
    for key in required:
        decision, batch = decisions_by_batch[key]
        _check_relation_decision(context, decision)
        _validate_decision_evidence(context, decision, batch)
    status_counts = Counter(decisions[key]["status"] for key in required)
    return {
        "required_relation_count": len(required),
        "confirmed_relation_count": status_counts["confirmed"],
        "inferred_relation_count": status_counts["inferred"],
        "unresolved_relation_count": status_counts["unresolved"],
    }


def validate_relation_decisions(decisions, topology, *, ledger=None, batch=None):
    """Validate a partial decision list against the current topology and original evidence."""
    context = _relation_context(topology, ledger)
    decisions_by_key = unique_decisions({"batches": [{"decisions": list(decisions)}]})
    for decision in decisions_by_key.values():
        _check_relation_decision(context, decision)
        if batch is not None:
            _validate_decision_evidence(context, decision, batch)
    return {
        "validated_relation_count": len(decisions_by_key),
        "status_counts": dict(Counter(decision["status"] for decision in decisions_by_key.values())),
    }


def bind_relation_decisions(decisions, topology, *, ledger=None, batch=None):
    """Attach server-derived value, dependency and evidence bindings to incoming decisions."""
    context = _relation_context(topology, ledger)
    bound = []
    for decision in decisions:
        _check_relation_decision(context, decision)
        key = (decision["target_object"], decision["field"])
        item = {**decision, "binding": dict(_binding(context, key))}
        if batch is not None:
            _validate_decision_evidence(context, item, batch)
        bound.append(item)
    return bound


def prune_stale_relation_decisions(document, topology, *, ledger=None):
    """Drop only decisions whose value, dependency or original evidence no longer matches."""
    context = _relation_context(topology, ledger)
    digest = fingerprint(topology.get("relations") or {})
    batches = []
    for batch in document.get("batches") or []:
        retained = []
        legacy_current = batch.get("relations_digest", digest) == digest
        for decision in batch.get("decisions") or []:
            if "binding" not in decision and not legacy_current:
                continue
            try:
                _check_relation_decision(context, decision)
            except RelationConfirmationError:
                continue
            retained.append(decision)
        if retained:
            batches.append({**batch, "decisions": retained})
    return {
        **(document or {}),
        "batches": batches,
        "digest": confirmation_digest(batches),
    }


def confirmation_digest(batches):
    return fingerprint({"schema_version": 1, "batches": batches})


def station_evidence_report(topology, evidence):
    counts = Counter(registration_metrics(topology["cross_file_registrations"]))
    for proof in evidence.get("source_reviews", []):
        counts.update(proof["relation_statuses"])
    for record in evidence.get("model_confirmation", {}).get("booklets", []):
        for batch in record["batches"]:
            counts.update(row["evidence_class"] for row in batch["decisions"])
    return {
        "direct_evidence_count": counts["direct"],
        "inferred_evidence_count": counts["inferred"],
        "unresolved_relation_count": counts["unresolved"],
        "evidence_summary": dict(counts),
    }


def validate_confirmation_evidence(topology, evidence, report):
    record = evidence.get("model_confirmation")
    if not record:
        return
    if "batches" in record:
        if record["digest"] != confirmation_digest(record["batches"]):
            raise ValueError("confirmation document digest mismatch")
        validate_relation_coverage(record, topology)
        return
    # Older 2.0 station bundles rewrote booklet-local identifiers in place.
    if "relation_uids" not in record:
        return
    if "station_confirmation" in evidence:
        review = evidence["station_confirmation"]["document"]
        if review["digest"] != confirmation_digest(review["batches"]):
            raise ValueError("station confirmation document digest mismatch")
    fields = _relation_assessments(topology)
    for document in record["booklets"]:
        if not document["batches"] and "digest" not in document:
            continue
        if document["digest"] != confirmation_digest(document["batches"]):
            raise ValueError("booklet confirmation document digest mismatch")
        targets = record["relation_uids"][document["booklet_id"]]
        for batch in document["batches"]:
            for decision in batch["decisions"]:
                validate_evidence_class(decision)
                target = targets.get(decision["target_object"])
                if (target, decision["field"]) not in fields:
                    raise ValueError("Missing station relation for booklet confirmation")
    if any(report[key] != value for key, value in station_evidence_report(topology, evidence).items()):
        raise ValueError("Station evidence summary differs from confirmation records")
