"""Versioned electrical association. Drawing and device snapshots remain independent."""
from collections import defaultdict
from copy import deepcopy
from typing import Any

from .access_order import connection_orders
from .association_drawing import drawing_rows
from .association_identity import group_string_candidates, inverter_choices, resolve_scopes
from .association_scopes import inverter_scopes, model_scopes, string_scopes
from .association_strings import attach_members, device_path, pair_strings
from .device_snapshot import DeviceSnapshot, ranked_strings
from .drawing import uid
from .issues import MODULE_COUNT_CONFLICTS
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


def _resolve(snapshot, devices, bindings, observations, *, discover):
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
    partitions = observations.get("route_partitions", [])
    if discover or partitions:
        parents_scope = list(inverter_scopes(inverters, devices.inverters, drawing, active, choices, fixed))
        if discover and parents_scope:
            observations["inverter_scopes"] = parents_scope
    resolve_scopes("inverter", choices, fixed, observations.get("inverter_scopes", []),
                   {device["id"] for device in devices.inverters}, groups, conflicts)
    if partitions:
        eligible = {s["drawing_uids"][0]: s["device_ids"][0] for s in parents_scope if len(s["drawing_uids"]) == 1}
        for partition in partitions:
            for key in partition["frames"]:
                if key in access or key not in eligible or fixed.get(key) != eligible[key]:
                    raise ValueError("Route partition does not match the active inverter inventory")
    inferred_profiles = {}
    if models := observations.get("inverter_models"):
        scopes_by_model = list(model_scopes(snapshot, devices.inverters, drawing, active, models, fixed, groups))
        resolve_scopes("inverter", choices, fixed, scopes_by_model, active.keys(), groups, conflicts)
        inferred_profiles = {key: scope["basis"] for scope in scopes_by_model for key in scope["drawing_uids"]}
    if discover and (tracks := list(string_scopes(snapshot.topology, drawing, active, fixed))):
        observations["string_scopes"] = tracks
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
        if key in inferred_profiles and (selected or len(choices[key]) > 1):
            parents[key]["basis"] = inferred_profiles[key]
        for target in sorted(choices[key]):
            if target not in active:
                continue
            pairs = pair_strings(rows, active[target], key in access, target, selected == target,
                                 scopes[key], groups, conflicts)
            for sid, path in pairs:
                paths[sid].append(path)
    confirmed_devices = {
        path["device_string_id"] for candidates in paths.values()
        for path in candidates if path["status"] == "confirmed"
    }
    candidate_paths = {}
    candidate_choices = {}
    candidate_evidence = {}
    for sid, row in drawing.get(None, {}).items():
        candidates = {}
        specs = sorted(
            row.get("_candidate_targets", ()),
            key=lambda item: (item["drawing_inverter_uid"], item["drawing_mppt_no"] or 0,
                              item["drawing_string_no"] or 0),
        )
        for spec in specs:
            drawing_inverter = spec["drawing_inverter_uid"]
            targets = ([fixed[drawing_inverter]] if drawing_inverter in fixed
                       else sorted(choices.get(drawing_inverter, ())))
            mppt_no = spec["drawing_mppt_no"]
            local = spec["drawing_string_no"] if drawing_inverter not in access else None
            method = "drawing_string_no" if local is not None else "inferred"
            for target in targets:
                if target not in active:
                    continue
                options = active[target]
                if mppt_no is not None:
                    options = [device for device in options if device["mpptNo"] == mppt_no]
                if local is not None:
                    options = [device for device in options if device["active_rank"] == local]
                for device in options:
                    if device["id"] in confirmed_devices:
                        continue
                    candidates[device["id"]] = device_path(
                        device, drawing_inverter_uid=drawing_inverter, device_inverter_id=target,
                        drawing_count=len(drawing.get(drawing_inverter, ())), active_count=len(active[target]),
                        method=method, confirmed=False, drawing_mppt_no=mppt_no,
                    )
        if candidates:
            candidate_choices[sid] = set(candidates)
            candidate_paths[sid] = candidates
            candidate_evidence[sid] = row["evidence_refs"]
    group_string_candidates(candidate_choices, candidate_evidence, groups)
    for sid, candidates in candidate_paths.items():
        paths[sid] = sorted(
            (path for target, path in candidates.items() if target in candidate_choices[sid]),
            key=lambda path: (path["device_inverter_id"], path["device_mppt_no"] or 0,
                              path["device_string_id"]),
        )
    disputed_counts = {
        issue["target_uid"] for issue in snapshot.issues["issues"]
        if issue["type"] in MODULE_COUNT_CONFLICTS and issue.get("target_uid")
    }
    strings = {}
    for rows in drawing.values():
        for sid, row in rows.items():
            options = paths[sid]
            public = {key: value for key, value in row.items() if key != "_candidate_targets"}
            result = dict(public, device_string_id=None, module_uids=None, candidates=options,
                          status=_status(None, options))
            if len(options) == 1 and options[0]["status"] == "confirmed":
                result.update(options[0], candidates=[])
                attach_members(result, series[sid], bindings, count_disputed=sid in disputed_counts)
            elif options:
                for field in ("device_inverter_id", "device_mppt_id", "device_mppt_no"):
                    values = {path[field] for path in options}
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
    parents, strings, groups, issues = _resolve(snapshot, devices, bindings, evidence, discover=observations is None)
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


def _validate_paths(mapping, snapshot, devices):
    """Check device paths against raw enabled ports independently of the matching algorithm."""
    if mapping["plant_id"] != devices.plant_id or mapping["device_version"] != devices.version:
        raise ValueError("Mapping does not belong to this device snapshot")
    active = {}
    for inv in devices.inverters:
        enabled = [(s, mppt) for mppt in inv["mppts"] for s in mppt["strings"] if s["isMain"]]
        per_track: dict[str, int] = {}
        for rank, (string, mppt) in enumerate(sorted(enabled, key=lambda pair: pair[0]["stringNo"]), 1):
            local = per_track[mppt["id"]] = per_track.get(mppt["id"], 0) + 1
            active[string["id"]] = (inv["id"], mppt["id"], mppt["mpptNo"], string["stringNo"], rank, local)

    series = {r["string_uid"]: r for r in snapshot.topology["relations"]["series"]}
    orders = connection_orders(snapshot)
    for observation in mapping["observations"].get("orders", []):
        if orders.setdefault(observation["string_uid"], observation["number"]) != observation["number"]:
            raise ValueError("Conflicting original connection positions")
    evidence = {item["uid"] for item in snapshot.evidence["evidence"]}
    disputed = {i["target_uid"] for i in snapshot.issues["issues"] if i["type"] in MODULE_COUNT_CONFLICTS}
    used: set[str] = set()
    attached: set[str] = set()
    pending: set[str] = set()
    if mapping["strings"].keys() != series.keys():
        raise ValueError("Incomplete drawing string inventory")
    for sid, row in mapping["strings"].items():
        confirmed = row["status"] == "confirmed"
        for path in ([row] if confirmed else row["candidates"]):
            target = path["device_string_id"]
            actual = (path["device_inverter_id"], path["device_mppt_id"], path["device_mppt_no"],
                      path["stringNo"], path["active_rank"], path["mppt_active_rank"])
            if active.get(target) != actual:
                raise ValueError("Invalid parent, rank or disabled device string")
            if not confirmed:
                pending.add(target)
        if not confirmed:
            if row["module_uids"] or row["device_string_id"] is not None:
                raise ValueError("Unconfirmed paths cannot bind components")
            continue
        parent = mapping["inverters"].get(row["drawing_inverter_uid"])
        if (not parent or parent["status"] != "confirmed" or parent["device_inverter_id"] != row["device_inverter_id"]
                or row["device_string_id"] in used or row["candidates"]):
            raise ValueError("Duplicate or unconfirmed device path")
        used.add(row["device_string_id"])
        if not row["evidence_refs"] or not set(row["evidence_refs"]) <= evidence:
            raise ValueError("Confirmed path lacks original drawing evidence")
        if row["connection_order"] != orders.get(sid):
            raise ValueError("Connection order differs from the drawing evidence")
        method = row["method"]
        if method in ("connection_order", "drawing_string_no") and row[method] != row["active_rank"]:
            raise ValueError("Drawing and active string ranks disagree")
        if method == "mppt_connection_order" and (
                row["drawing_mppt_no"] != row["device_mppt_no"]
                or row[method] != row["mppt_active_rank"]):
            raise ValueError("Drawing and device MPPT ranks disagree")
        members = row["module_uids"] or []
        source = series[sid]
        expected = source["module_uids"] if source["membership"]["status"] == "confirmed" else []
        if members != expected or attached.intersection(members) or len(set(members)) != len(members):
            raise ValueError("Invalid or duplicate component membership")
        bindings = mapping["component_ids"]
        if row.get("component_ids_by_module_uid", {}) != {m: bindings[m] for m in members if m in bindings}:
            raise ValueError("Component identity differs from the registered drawing binding")
        attached.update(members)
        if (sid in disputed or row["count_basis"] in {"conflict", "membership_unresolved"}):
            if row["effective_component_count"] is not None or row["count_basis"] not in {"conflict", "membership_unresolved"}:
                raise ValueError("Disputed component count cannot be adopted")
        elif row["effective_component_count"] != len(members):
            raise ValueError("Effective count differs from the confirmed members")
    if used & pending:
        raise ValueError("Confirmed device string remains a candidate")


def validate_mapping(mapping, snapshot, devices):
    _validate_paths(mapping, snapshot, devices)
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


def project_space(mapping, snapshot):
    """Illustrate only the electrical connections supported by confirmed membership."""
    from .station_space import build_station_space

    _check_version(mapping, snapshot)
    view = build_station_space(snapshot)
    view.update(mapping_id=mapping["mapping_id"], plant_id=mapping["plant_id"],
                drawing_version=mapping["drawing_version"], device_version=mapping["device_version"])
    by_module = {
        mid: mapping["strings"][row["string_uid"]]
        for row in snapshot.topology["relations"]["series"] if row["membership"]["status"] == "confirmed"
        for mid in row["module_uids"]
    }
    for mid, module in view["modules"].items():
        row = by_module.get(mid)
        module.update(
            component_id=mapping["component_ids"].get(mid),
            drawing_string_uid=row["drawing_string_uid"] if row else None,
            association_status=row["status"] if row else "unmatched",
            device_string_id=row["device_string_id"] if row else None,
        )
    return view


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
