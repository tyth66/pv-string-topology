"""Versioned electrical association. Drawing and device snapshots remain independent."""
from collections import defaultdict
from copy import deepcopy
from typing import Any

from .access_order import connection_orders
from .association_drawing import drawing_rows, verified_connection_orders
from .association_identity import group_string_candidates, inverter_choices, resolve_scopes
from .association_scopes import inverter_scopes, model_scopes, string_scopes
from .association_strings import (
    attach_members, device_path, membership_outcome, membership_state, pair_strings,
)
from .device_snapshot import DeviceSnapshot, ranked_strings
from .drawing import uid
from .issues import MODULE_COUNT_CONFLICTS
from .snapshot import StationSnapshot


ASSOCIATION_POLICY_VERSION = 3
_SUPPORTED_POLICIES = {1, 2, ASSOCIATION_POLICY_VERSION}


def _require_current_policy(snapshot, policy_version):
    if policy_version != 1:
        return
    for proof in snapshot.evidence.get("source_reviews", []):
        prefix, _, number = str(proof.get("rules") or "").rpartition("-")
        if prefix == "drawing-facts/station" and number.isdigit() and int(number) >= 4:
            raise ValueError(f"Legacy association policy cannot be used for {proof['rules']}")


def _status(target, candidates):
    if target:
        return "confirmed"
    return "candidate" if candidates else "unmatched"


def _disputed_counts(snapshot):
    return {
        issue["target_uid"] for issue in snapshot.issues["issues"]
        if issue["type"] in MODULE_COUNT_CONFLICTS and issue.get("target_uid")
    }


def _scope_index(observations, drawing, fixed):
    owners = {sid: inv for inv, rows in drawing.items() for sid in rows}
    index = defaultdict(list)
    for scope in observations.get("string_scopes", []):
        parents = {owners.get(sid) for sid in scope["drawing_uids"]}
        if len(parents) != 1 or not parents <= fixed.keys():
            raise ValueError("String scope requires a single confirmed inverter")
        index[parents.pop()].append(scope)
    return index


def _resolve(snapshot, devices, bindings, observations, *, discover, policy_version):
    legacy = policy_version == 1
    drawing, access, series = drawing_rows(snapshot, observations, enforce_source_checks=not legacy)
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
    parents_scope = []
    if legacy:
        if discover or partitions:
            parents_scope = list(inverter_scopes(
                inverters, devices.inverters, drawing, active, choices, fixed,
            ))
            if discover and parents_scope:
                observations["inverter_scopes"] = parents_scope
    else:
        parents_scope = list(inverter_scopes(
            inverters, devices.inverters, drawing, active, choices, fixed,
            topology=snapshot.topology, serial_suffix=policy_version >= 3,
        ))
        checked = any("source_checks" in edge
                      for edge in snapshot.topology["relations"]["string_connections"])
        if checked and "inverter_scopes" in observations:
            backed = {
                (frozenset(scope["drawing_uids"]), frozenset(scope["device_ids"]))
                for scope in parents_scope
            }
            if any((frozenset(scope["drawing_uids"]), frozenset(scope["device_ids"])) not in backed
                   for scope in observations["inverter_scopes"]):
                raise ValueError("Inverter scope lacks verified ownership")
        if (discover or "inverter_scopes" not in observations) and parents_scope:
            observations["inverter_scopes"] = parents_scope
    resolve_scopes("inverter", choices, fixed, observations.get("inverter_scopes", []),
                   {device["id"] for device in devices.inverters}, groups, conflicts,
                   preserve_fixed=not legacy)
    if partitions:
        eligible = {s["drawing_uids"][0]: s["device_ids"][0] for s in parents_scope if len(s["drawing_uids"]) == 1}
        for partition in partitions:
            for key in partition["frames"]:
                if key in access or key not in eligible or fixed.get(key) != eligible[key]:
                    raise ValueError("Route partition does not match the active inverter inventory")
    inferred_profiles = {}
    if models := observations.get("inverter_models"):
        scopes_by_model = list(model_scopes(
            snapshot, devices.inverters, drawing, active, models, fixed, groups,
            allow_unresolved_membership=not legacy,
        ))
        resolve_scopes("inverter", choices, fixed, scopes_by_model, active.keys(), groups, conflicts,
                       preserve_fixed=not legacy)
        inferred_profiles = {key: scope["basis"] for scope in scopes_by_model for key in scope["drawing_uids"]}
    if discover or observations.get("string_scopes"):
        tracks = list(string_scopes(snapshot.topology, drawing, active, fixed))
        if discover and tracks:
            observations["string_scopes"] = tracks
        if not discover and any("source_checks" in e for e in snapshot.topology["relations"]["string_connections"]):
            if any(scope not in tracks for scope in observations["string_scopes"]):
                raise ValueError("String scope lacks verified terminal coverage")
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
    if not legacy:
        grouped = {key for group in groups if group["kind"] == "string" for key in group["drawing_uids"]}
        row_parents = {
            sid: row["drawing_inverter_uid"] for rows in drawing.values() for sid, row in rows.items()
        }
        confirmed_parents = {
            key for key, row in parents.items() if row["status"] == "confirmed"
        }
        settled_parents = {
            parent for sid, parent in row_parents.items()
            if parent in confirmed_parents and any(path["status"] == "confirmed" for path in paths.get(sid, ()))
        }
        pending_choices = {}
        pending_evidence = {}
        row_evidence = {sid: row["evidence_refs"] for rows in drawing.values() for sid, row in rows.items()}
        for sid, options in paths.items():
            if sid in grouped or row_parents.get(sid) not in settled_parents:
                continue
            if not options or any(path["status"] == "confirmed" for path in options):
                continue
            pending_targets = {path["device_string_id"] for path in options}
            if len(pending_targets) == 1 and len(options) == 1:
                continue
            pending_choices[sid] = pending_targets
            pending_evidence[sid] = row_evidence[sid]
        group_string_candidates(pending_choices, pending_evidence, groups)
        for sid, allowed in pending_choices.items():
            paths[sid] = [path for path in paths[sid] if path["device_string_id"] in allowed]
    disputed_counts = _disputed_counts(snapshot)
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
    return _associate(
        snapshot, devices, drawing_version=drawing_version, component_ids=component_ids,
        observations=observations, policy_version=ASSOCIATION_POLICY_VERSION,
    )


def _associate(snapshot: StationSnapshot, devices: DeviceSnapshot, *, drawing_version: str,
               component_ids: dict[str, str] | None = None, observations: dict | None = None,
               policy_version: int) -> dict:
    if policy_version not in _SUPPORTED_POLICIES:
        raise ValueError("Unsupported association policy version")
    _require_current_policy(snapshot, policy_version)
    if not drawing_version or snapshot.report["status"] not in {"completed", "completed_with_unresolved"}:
        raise ValueError("A published drawing version is required")
    bindings = dict(component_ids or {})
    modules = {row["uid"] for row in snapshot.topology["modules"]}
    if not bindings.keys() <= modules:
        raise ValueError("Invalid component bindings for drawing")
    evidence = deepcopy(observations or {})
    parents, strings, groups, issues = _resolve(
        snapshot, devices, bindings, evidence, discover=observations is None, policy_version=policy_version,
    )
    summary = _coverage(devices, parents, strings, issues)
    unresolved = (issues or summary["unresolved_device_inverters"] or summary["unmatched_device_strings"]
                  or summary["attached_modules"] < len(modules) or (component_ids is not None and bindings.keys() != modules))
    mapping: dict[str, Any] = dict(
        policy_version=policy_version,
        drawing_version=drawing_version, drawing_digest=uid("drawing", snapshot.bodies()),
        plant_id=devices.plant_id, device_version=devices.version, component_ids=bindings,
        binding_version=uid("bindings", bindings) if component_ids is not None else None,
        observations=evidence, inverters=parents, strings=strings, groups=groups, issues=issues, summary=summary,
        status="completed_with_unresolved" if unresolved else "completed",
    )
    mapping["mapping_id"] = uid("mapping", mapping)
    return mapping


def _validate_paths(mapping, snapshot, devices):
    """Check device paths against raw enabled ports independently of the matching algorithm."""
    policy_version = mapping.get("policy_version")
    if policy_version not in _SUPPORTED_POLICIES:
        raise ValueError("Association policy version is not supported")
    legacy = policy_version == 1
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
    orders = connection_orders(snapshot) if legacy else verified_connection_orders(snapshot)
    for observation in mapping["observations"].get("orders", []):
        if orders.setdefault(observation["string_uid"], observation["number"]) != observation["number"]:
            raise ValueError("Conflicting original connection positions")
    evidence = {item["uid"] for item in snapshot.evidence["evidence"]}
    disputed = _disputed_counts(snapshot)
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
            if (row["module_uids"] is not None or row["device_string_id"] is not None
                    or row.get("component_ids_by_module_uid")
                    or row.get("drawing_component_count") is not None or row.get("count_basis") is not None
                    or row.get("effective_component_count") is not None):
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
        source = series[sid]
        members = _validate_member_row(
            row, source, mapping["component_ids"], count_disputed=sid in disputed, attached=attached,
        )
        attached.update(members)
    if used & pending:
        raise ValueError("Confirmed device string remains a candidate")


def _validate_member_row(row, source, bindings, *, count_disputed, attached=None):
    status, expected, basis, effective = membership_outcome(
        source, row.get("configured_component_count"), count_disputed=count_disputed,
    )
    if row.get("membership_status") != status:
        raise ValueError("Membership status differs from the verified drawing membership")
    if expected is None:
        if (row["module_uids"] is not None or row.get("component_ids_by_module_uid")
                or row.get("drawing_component_count") is not None
                or row.get("count_basis") != basis or row.get("effective_component_count") is not None):
            raise ValueError("Unverified component membership cannot bind components")
        return []
    members = row["module_uids"]
    if members != expected or len(set(members)) != len(members):
        raise ValueError("Invalid component membership")
    if attached is not None and attached.intersection(members):
        raise ValueError("Duplicate component membership")
    if (row.get("component_ids_by_module_uid") != {m: bindings[m] for m in members if m in bindings}
            or row.get("drawing_component_count") != len(members)):
        raise ValueError("Component identity differs from the registered drawing binding")
    if row.get("count_basis") != basis or row.get("effective_component_count") != effective:
        raise ValueError("Component count differs from the membership outcome")
    return members


def validate_mapping(mapping, snapshot, devices):
    _validate_paths(mapping, snapshot, devices)
    expected = _associate(
        snapshot, devices, drawing_version=mapping["drawing_version"],
        component_ids=mapping["component_ids"] if mapping["binding_version"] else None,
        observations=mapping["observations"], policy_version=mapping["policy_version"],
    )
    if expected != mapping:
        raise ValueError("Mapping does not match the drawing, device snapshot or evidence")


def _check_version(mapping, snapshot):
    body = {k: v for k, v in mapping.items() if k != "mapping_id"}
    if mapping["mapping_id"] != uid("mapping", body) or mapping["drawing_digest"] != uid("drawing", snapshot.bodies()):
        raise ValueError("Mapping or drawing version mismatch")


def _validate_membership_mapping(mapping, snapshot):
    policy_version = mapping.get("policy_version")
    if policy_version not in _SUPPORTED_POLICIES:
        raise ValueError("Association policy version is not supported")
    _require_current_policy(snapshot, policy_version)
    legacy = policy_version == 1
    series = {row["string_uid"]: row for row in snapshot.topology["relations"]["series"]}
    if mapping["strings"].keys() != series.keys():
        raise ValueError("Incomplete drawing string inventory")
    disputed = _disputed_counts(snapshot)
    if legacy:
        for sid, source in series.items():
            row = mapping["strings"][sid]
            if row.get("membership_status") != membership_state(source):
                raise ValueError("Membership status differs from the verified drawing membership")
            if row["status"] == "confirmed":
                _validate_member_row(
                    row, source, mapping.get("component_ids", {}), count_disputed=sid in disputed,
                )
            elif (row["module_uids"] is not None or row.get("component_ids_by_module_uid")
                  or row.get("drawing_component_count") is not None or row.get("count_basis") is not None
                  or row.get("effective_component_count") is not None):
                raise ValueError("Unconfirmed paths cannot bind components")
        return
    if mapping["inverters"].keys() != {row["uid"] for row in snapshot.topology["inverters"]}:
        raise ValueError("Incomplete drawing inverter inventory")
    evidence = {item["uid"] for item in snapshot.evidence["evidence"]}
    drawing = {} if legacy else drawing_rows(
        snapshot, mapping.get("observations", {}), enforce_source_checks=True,
    )[0]
    confirmed_inverters: set[str] = set()
    confirmed_strings: set[str] = set()
    pending_strings: set[str] = set()
    attached: set[str] = set()
    for inverter in mapping["inverters"].values():
        if inverter["status"] == "confirmed":
            target = inverter["device_inverter_id"]
            if not isinstance(target, str) or target in confirmed_inverters:
                raise ValueError("Duplicate or invalid confirmed inverter path")
            confirmed_inverters.add(target)
        elif inverter["device_inverter_id"] is not None:
            raise ValueError("Unconfirmed inverter path cannot bind a device")
    for sid, source in series.items():
        row = mapping["strings"][sid]
        status = membership_state(source)
        if row.get("membership_status") != status:
            raise ValueError("Membership status differs from the drawing membership")
        if row["status"] == "confirmed":
            parent_key = row.get("drawing_inverter_uid")
            if not legacy and (not parent_key or sid not in drawing.get(parent_key, {})):
                raise ValueError("Confirmed string path lacks verified drawing ownership")
            target = row["device_string_id"]
            if (not isinstance(target, str) or target in confirmed_strings or row.get("candidates")):
                raise ValueError("Duplicate or unconfirmed device string path")
            confirmed_strings.add(target)
            parent = mapping["inverters"].get(row["drawing_inverter_uid"])
            if (not parent or parent["status"] != "confirmed"
                    or parent["device_inverter_id"] != row["device_inverter_id"]):
                raise ValueError("Confirmed string lacks a confirmed parent inverter")
            refs = row.get("evidence_refs")
            if not isinstance(refs, list) or not refs or not set(refs) <= evidence:
                raise ValueError("Confirmed string path lacks original drawing evidence")
            members = _validate_member_row(
                row, source, mapping.get("component_ids", {}), count_disputed=sid in disputed,
                attached=attached,
            )
            attached.update(members)
        elif (row["module_uids"] is not None or row.get("component_ids_by_module_uid")
              or row.get("drawing_component_count") is not None or row.get("count_basis") is not None
              or row.get("effective_component_count") is not None):
            raise ValueError("Unconfirmed paths cannot bind components")
        if row["status"] != "confirmed":
            for path in row.get("candidates", []):
                target = path.get("device_string_id")
                if not isinstance(target, str):
                    raise ValueError("Unconfirmed string path lacks a device string candidate")
                pending_strings.add(target)
    if confirmed_strings & pending_strings:
        raise ValueError("Confirmed device string remains a candidate")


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
    _validate_membership_mapping(mapping, snapshot)
    view = build_station_space(snapshot)
    view.update(mapping_id=mapping["mapping_id"], plant_id=mapping["plant_id"],
                drawing_version=mapping["drawing_version"], device_version=mapping["device_version"])
    by_module = {
        mid: mapping["strings"][row["string_uid"]]
        for row in snapshot.topology["relations"]["series"] if membership_state(row) == "confirmed"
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
    _validate_membership_mapping(mapping, snapshot)
    if module_uid not in {module["uid"] for module in snapshot.topology["modules"]}:
        raise KeyError(module_uid)
    matches = [mapping["strings"][row["string_uid"]] for row in snapshot.topology["relations"]["series"]
               if module_uid in row["module_uids"] and membership_state(row) == "confirmed"]
    result = deepcopy(matches[0]) if matches else dict(status="unmatched", candidates=[])
    result.update(module_uid=module_uid, component_id=mapping["component_ids"].get(module_uid),
                  mapping_id=mapping["mapping_id"])
    return result


def association_reasons(mapping, snapshot, devices):
    """Return stable retained/excluded bases and remaining gaps for one mapping."""
    _validate_paths(mapping, snapshot, devices)

    def add_gap(gaps, code, needed):
        if all(item["code"] != code for item in gaps):
            gaps.append({"code": code, "needed_observation": needed})

    def finish(rows, gaps):
        rows["gaps"] = gaps
        rows["primary_gap"] = gaps[0]["code"] if gaps else None
        rows["needed_observations"] = list(dict.fromkeys(item["needed_observation"] for item in gaps))

    confirmed_inverters = {
        row["device_inverter_id"]: key
        for key, row in mapping["inverters"].items() if row["status"] == "confirmed"
    }
    inverters = {}
    for key, row in mapping["inverters"].items():
        retained = {}
        if row["status"] == "confirmed":
            retained[row["device_inverter_id"]] = [
                "direct_identifier" if row["method"] == "direct" else "closed_identity_scope",
            ]
        else:
            for target in row["candidates"]:
                bases = ["identity_candidate"]
                if row.get("group_id"):
                    bases.append("equivalence_group")
                retained[target] = bases
        excluded = {}
        for device in devices.inverters:
            target = device["id"]
            if target in retained:
                continue
            if target in confirmed_inverters:
                excluded[target] = ["assigned_to_another_drawing_inverter"]
            elif row.get("basis"):
                excluded[target] = ["outside_closed_identity_scope"]
            else:
                excluded[target] = ["outside_identity_candidates"]
        gaps: list[dict[str, str]] = []
        if row["status"] == "candidate":
            if len(row["candidates"]) > 1:
                add_gap(gaps, "identity_ambiguous", "补核区分剩余设备候选的原图符号、分区或设备依据")
            else:
                add_gap(gaps, "identity_scope_not_closed", "排除剩余设备候选并闭合逆变器身份范围")
        elif row["status"] != "confirmed":
            add_gap(gaps, "identity_unresolved", "补核设备编号、型号或独立身份范围")
        item = dict(status=row["status"], retained=retained, excluded=excluded)
        finish(item, gaps)
        inverters[key] = item

    inventory = {}
    device_conflicts = {}
    for device in devices.inverters:
        try:
            active = {string["id"] for string in ranked_strings(device)}
        except ValueError as error:
            device_conflicts[device["id"]] = str(error)
            active = {string["id"] for mppt in device["mppts"]
                      for string in mppt["strings"] if string["isMain"]}
        for mppt in device["mppts"]:
            for string in mppt["strings"]:
                inventory[string["id"]] = dict(
                    inverter_id=device["id"], mppt_no=mppt["mpptNo"], active=string["id"] in active,
                )
    used_strings = {
        row["device_string_id"]: key
        for key, row in mapping["strings"].items() if row["status"] == "confirmed"
    }
    method_reasons = {
        "connection_order": "verified_connection_order",
        "mppt_connection_order": "local_mppt_rank",
        "drawing_string_no": "drawing_string_number",
        "inferred": "unconfirmed_rank_candidate",
    }
    strings = {}
    for key, row in mapping["strings"].items():
        paths = [row] if row["status"] == "confirmed" else row["candidates"]
        retained = {}
        for path in paths:
            bases = [method_reasons[path["method"]]]
            if path["status"] == "confirmed":
                bases.insert(0, "confirmed_path")
            else:
                bases.insert(0, "candidate_path")
            if path["mppt_check"] == "different":
                bases.append("drawing_mppt_differs")
            if row.get("group_id"):
                bases.append("equivalence_group")
            retained.setdefault(path["device_string_id"], [])
            for basis in bases:
                if basis not in retained[path["device_string_id"]]:
                    retained[path["device_string_id"]].append(basis)
        parents = {path["device_inverter_id"] for path in paths}
        parent = mapping["inverters"].get(row.get("drawing_inverter_uid"))
        if parent and row["drawing_inverter_uid"] is not None:
            if parent["status"] == "confirmed":
                parents.add(parent["device_inverter_id"])
            else:
                parents.update(parent["candidates"])
        excluded = {}
        for device_string, details in inventory.items():
            if details["inverter_id"] not in parents or device_string in retained:
                continue
            if not details["active"]:
                reason = "disabled_device_string"
            elif device_string in used_strings and used_strings[device_string] != key:
                reason = "assigned_to_another_drawing_string"
            elif row["drawing_mppt_no"] is not None and details["mppt_no"] != row["drawing_mppt_no"]:
                reason = "different_physical_mppt"
            else:
                reason = "outside_rank_or_scope"
            excluded[device_string] = [reason]
        gaps = []
        if row["drawing_inverter_uid"] is None:
            add_gap(gaps, "drawing_inverter_unresolved", "核实图纸串所属逆变器及原图归属依据")
        elif not parent or parent["status"] != "confirmed":
            add_gap(gaps, "device_inverter_unresolved", "先确认该图纸逆变器对应的唯一设备")
        if row["status"] == "confirmed":
            if row["mppt_check"] == "different":
                add_gap(gaps, "device_mppt_disagreement", "核对设备物理 MPPT 与图纸分组的差异")
        elif not paths:
            add_gap(gaps, "no_device_string_candidate", "补核设备启用串与图纸排位依据")
        elif len(retained) > 1:
            add_gap(gaps, "device_string_ambiguous", "核实唯一设备串位置或完整闭合范围")
        else:
            add_gap(gaps, "rank_not_confirmed", "补核唯一设备串的接线顺序或完整无表编号依据")
        if row["membership_status"] != "confirmed":
            add_gap(gaps, "membership_unresolved", "核实完整组件成员集合及反向连续性")
        if row.get("count_basis") == "conflict":
            add_gap(gaps, "component_count_conflict", "独立核实组件数量差异，不修改原始设备快照")
        item = dict(status=row["status"], retained=retained, excluded=excluded)
        finish(item, gaps)
        strings[key] = item
    return dict(inverters=inverters, strings=strings, device_conflicts=device_conflicts)
