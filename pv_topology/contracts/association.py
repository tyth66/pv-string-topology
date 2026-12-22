"""Versioned electrical association. Drawing and device snapshots remain independent."""
from collections import defaultdict
from copy import deepcopy
from typing import Any

from .association_drawing import drawing_rows
from .association_identity import inverter_choices, resolve_scopes
from .association_strings import attach_members, pair_strings
from .device_snapshot import DeviceSnapshot, ranked_strings
from .drawing import uid
from .snapshot import StationSnapshot


def _status(target, candidates):
    if target:
        return "confirmed"
    return "candidate" if candidates else "unmatched"


def _scope_index(observations, drawing, fixed):
    owners = {sid: inv for inv, rows in drawing.items() for sid in rows}
    index = defaultdict(list)
    for scope in observations.get("string_scopes", []):
        parents = {owners.get(sid) for sid in scope["drawing_uids"]}
        if len(parents) != 1 or not parents <= fixed.keys():
            raise ValueError("String scope requires a single confirmed inverter")
        index[parents.pop()].append(scope)
    return index


def _resolve(snapshot, devices, bindings, observations):
    drawing, access, series = drawing_rows(snapshot, observations)
    inverters = snapshot.topology["inverters"]
    choices, fixed = inverter_choices(inverters, devices.inverters)
    direct = set(fixed)
    conflicts: list[dict] = []
    groups: list[dict] = []
    active = {}
    for device in devices.inverters:
        try:
            active[device["id"]] = ranked_strings(device)
        except ValueError as error:
            conflicts.append(dict(kind="inverter", device_id=device["id"], reason=str(error)))
    resolve_scopes("inverter", choices, fixed, observations.get("inverter_scopes", []),
                   {device["id"] for device in devices.inverters}, groups, conflicts)
    scopes = _scope_index(observations, drawing, fixed)
    parents = {}
    paths = defaultdict(list)
    for inv in inverters:
        key = inv["uid"]
        selected = fixed.get(key)
        rows = drawing[key]
        parents[key] = dict(
            drawing_inverter_uid=key, device_inverter_id=selected, candidates=sorted(choices[key]),
            status=_status(selected, choices[key]), method="direct" if key in direct else "inferred" if selected else None,
            evidence_refs=inv["evidence_uids"], drawing_count=len(rows),
        )
        for target in sorted(choices[key]):
            if target not in active:
                continue
            pairs = pair_strings(rows, active[target], key in access, target, selected == target,
                                 scopes[key], groups, conflicts)
            for sid, path in pairs:
                paths[sid].append(path)
    strings = {}
    for rows in drawing.values():
        for sid, row in rows.items():
            candidates = paths[sid]
            result = dict(row, device_string_id=None, module_uids=None, candidates=candidates,
                          status=_status(None, candidates))
            if len(candidates) == 1 and candidates[0]["status"] == "confirmed":
                result.update(candidates[0], candidates=[])
                attach_members(result, series[sid], bindings)
            elif candidates:
                for field in ("device_inverter_id", "device_mppt_id", "device_mppt_no"):
                    values = {path[field] for path in candidates}
                    if len(values) == 1 and row["drawing_inverter_uid"] in fixed:
                        result[field] = values.pop()
            strings[sid] = result
    for group in groups:
        table = strings if group["kind"] == "string" else parents
        for key in group["drawing_uids"]:
            table[key]["group_id"] = group["id"]
        if group["kind"] == "string":
            group["members_by_drawing_uid"] = {
                key: series[key]["module_uids"] if strings[key]["membership_status"] == "confirmed" else None
                for key in group["drawing_uids"]
            }
    return parents, strings, groups, conflicts


def _coverage(devices, inverters, strings, issues):
    active = {s["id"] for inv in devices.inverters for mppt in inv["mppts"]
              for s in mppt["strings"] if s["isMain"]}
    confirmed = {s["device_string_id"] for s in strings.values() if s["status"] == "confirmed"}
    uncertain = {p["device_string_id"] for s in strings.values() for p in s["candidates"]}
    if not (confirmed | uncertain) <= active or confirmed & uncertain:
        raise ValueError("Invalid active string coverage")
    if len(confirmed) != sum(s["status"] == "confirmed" for s in strings.values()):
        raise ValueError("Device string assigned twice")
    attached = [mid for s in strings.values() for mid in (s["module_uids"] or [])]
    if len(attached) != len(set(attached)):
        raise ValueError("Module assigned twice")
    remaining = {inv["id"] for inv in devices.inverters} - {
        inv["device_inverter_id"] for inv in inverters.values() if inv["status"] == "confirmed"
    }
    for kind, table in (("inverter", inverters), ("string", strings)):
        for key, row in table.items():
            if row["status"] != "confirmed":
                issues.append(dict(kind=kind, drawing_uid=key, reason=row["status"]))
            elif kind == "string" and row["count_basis"] in {"membership_unresolved", "conflict"}:
                issues.append(dict(kind=kind, drawing_uid=key, reason=row["count_basis"]))
    return dict(
        drawing_strings=len(strings), active_strings=len(active), confirmed_strings=len(confirmed),
        attached_modules=len(attached), unresolved_device_inverters=sorted(remaining),
        unmatched_device_strings=sorted(active - confirmed - uncertain), candidate_device_strings=sorted(uncertain),
    )


def associate(snapshot: StationSnapshot, devices: DeviceSnapshot, *, drawing_version: str,
              component_ids: dict[str, str] | None = None, observations: dict | None = None) -> dict:
    if not drawing_version or snapshot.report["status"] not in {"completed", "completed_with_unresolved"}:
        raise ValueError("A published drawing version is required")
    bindings = dict(component_ids or {})
    modules = {row["uid"] for row in snapshot.topology["modules"]}
    if not bindings.keys() <= modules:
        raise ValueError("Invalid component bindings for drawing")
    evidence = deepcopy(observations or {})
    parents, strings, groups, issues = _resolve(snapshot, devices, bindings, evidence)
    summary = _coverage(devices, parents, strings, issues)
    unresolved = (issues or summary["unresolved_device_inverters"] or summary["unmatched_device_strings"]
                  or summary["attached_modules"] < len(modules) or (component_ids is not None and bindings.keys() != modules))
    mapping: dict[str, Any] = dict(
        policy_version=1, drawing_version=drawing_version, drawing_digest=uid("drawing", snapshot.bodies()),
        plant_id=devices.plant_id, device_version=devices.version, component_ids=bindings,
        binding_version=uid("bindings", bindings) if component_ids is not None else None,
        observations=evidence, inverters=parents, strings=strings, groups=groups, issues=issues, summary=summary,
        status="completed_with_unresolved" if unresolved else "completed",
    )
    mapping["mapping_id"] = uid("mapping", mapping)
    return mapping


def validate_mapping(mapping, snapshot, devices):
    expected = associate(snapshot, devices, drawing_version=mapping["drawing_version"],
                         component_ids=mapping["component_ids"] if mapping["binding_version"] else None,
                         observations=mapping["observations"])
    if expected != mapping:
        raise ValueError("Mapping does not match the drawing, device snapshot or evidence")


def _check_version(mapping, snapshot):
    body = {k: v for k, v in mapping.items() if k != "mapping_id"}
    if mapping["mapping_id"] != uid("mapping", body) or mapping["drawing_digest"] != uid("drawing", snapshot.bodies()):
        raise ValueError("Mapping or drawing version mismatch")


def project(mapping, snapshot, devices):
    validate_mapping(mapping, snapshot, devices)
    tree = deepcopy(devices.raw["result"]["data"]["electrical_structure"])
    confirmed = {}
    candidates = defaultdict(list)
    for sid, row in mapping["strings"].items():
        if row["status"] == "confirmed":
            confirmed[row["device_string_id"]] = row
        for path in row["candidates"]:
            candidates[path["device_string_id"]].append(dict(path, drawing_string_uid=sid))
    groups = {target: group for group in mapping["groups"] for target in group["candidates_by_device"]}
    parents = {inv["device_inverter_id"]: inv for inv in mapping["inverters"].values() if inv["status"] == "confirmed"}
    for inv in tree["inverters"]:
        iid = inv["id"]
        possible = sorted(key for key, row in mapping["inverters"].items() if iid in row["candidates"])
        inv["association"] = deepcopy(parents.get(iid) or dict(status=_status(None, possible), candidates=possible))
        if iid in groups:
            inv["association"]["group_id"] = groups[iid]["id"]
        for mppt in inv["mppts"]:
            local = {}
            for string in mppt["strings"]:
                target = string["id"]
                if target in confirmed:
                    string["association"] = deepcopy(confirmed[target])
                    continue
                status = _status(None, candidates[target]) if string["isMain"] else "idle"
                view = dict(status=status, candidates=candidates[target], module_uids=None)
                if target in groups:
                    group = groups[target]
                    local[group["id"]] = group
                    view["group_id"] = group["id"]
                string["association"] = view
            if local:
                mppt["equivalence_groups"] = deepcopy(list(local.values()))
    return tree


def lookup_module(mapping, snapshot, module_uid):
    _check_version(mapping, snapshot)
    if module_uid not in {module["uid"] for module in snapshot.topology["modules"]}:
        raise KeyError(module_uid)
    matches = [mapping["strings"][row["string_uid"]] for row in snapshot.topology["relations"]["series"]
               if module_uid in row["module_uids"] and row["membership"]["status"] == "confirmed"]
    result = deepcopy(matches[0]) if matches else dict(status="unmatched", candidates=[])
    result.update(module_uid=module_uid, component_id=mapping["component_ids"].get(module_uid),
                  mapping_id=mapping["mapping_id"])
    return result
