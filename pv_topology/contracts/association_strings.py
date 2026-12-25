"""Compare an inverter pair in its own rank space, including conditional pairs."""
from collections import Counter

from .association_identity import resolve_scopes


def membership_state(series):
    """Use the verified membership state without making legacy snapshots look newly checked."""
    membership = series["membership"]
    if membership["status"] != "confirmed" or not membership.get("evidence_uids"):
        return "unresolved"
    checks = series.get("source_checks")
    reverse = series.get("membership_reverse_status")
    if checks is not None:
        return "confirmed" if checks.get("membership") == reverse == "supported" else "unresolved"
    if reverse is not None:
        return "confirmed" if reverse == "supported" else "unresolved"
    return "confirmed"


def membership_outcome(series, configured_count, *, count_disputed):
    """Return membership status, attached members, count basis and effective count."""
    status = membership_state(series)
    if status != "confirmed":
        return status, None, "membership_unresolved", None
    members = list(series["module_uids"])
    count = len(members)
    if count_disputed:
        basis, effective = "conflict", None
    elif configured_count is None:
        basis, effective = "drawing", count
    elif configured_count == count:
        basis, effective = "matched", count
    elif series.get("membership_reverse_status") == "supported":
        basis, effective = "drawing_corrected", count
    else:
        basis, effective = "conflict", None
    return status, members, basis, effective


def _choices(rows, active, access):
    if not access:
        method = "drawing_string_no"
    elif len(rows) == len(active):
        method = "connection_order"
    else:
        method = "mppt_connection_order"
    local = method == "mppt_connection_order"
    positions = {(s["mpptNo"], s["mppt_active_rank"]) if local else s["active_rank"]: s["id"]
                 for s in active}
    keys = {sid: (row["drawing_mppt_no"], row[method]) if local else row[method] for sid, row in rows.items()}
    counts = Counter(keys.values())
    fixed = {sid: positions[key] for sid, key in keys.items() if key in positions and counts[key] == 1}
    assigned = set(fixed.values())
    remaining = [s for s in active if s["id"] not in assigned]
    choices = {}
    for sid, row in rows.items():
        if sid in fixed:
            choices[sid] = {fixed[sid]}
        elif keys[sid] in positions:
            choices[sid] = {positions[keys[sid]]}
        elif row[method] is not None:
            choices[sid] = set()
        else:
            choices[sid] = {s["id"] for s in remaining if not access or row["drawing_mppt_no"] in (None, s["mpptNo"])}
    return method, choices, fixed


def device_path(device, *, drawing_inverter_uid, device_inverter_id, drawing_mppt_no,
                drawing_count, active_count, method, confirmed):
    """The mapping-v1 device fields are identical on candidates and resolved paths."""
    return dict(
        parent_pair=[drawing_inverter_uid, device_inverter_id], device_inverter_id=device_inverter_id,
        device_mppt_id=device["mppt_id"], device_mppt_no=device["mpptNo"], device_string_id=device["id"],
        stringNo=device["stringNo"], active_rank=device["active_rank"],
        mppt_active_rank=device["mppt_active_rank"], configured_component_count=device["componentCount"],
        drawing_count=drawing_count, active_count=active_count, method=method,
        status="confirmed" if confirmed else "candidate",
        mppt_check=("unobserved" if drawing_mppt_no is None
                    else "matched" if drawing_mppt_no == device["mpptNo"] else "different"),
    )


def pair_strings(rows, active, access, inverter_id, confirmed, scopes, groups, conflicts):
    method, choices, fixed = _choices(rows, active, access)
    direct = set(fixed)
    ranked = {s["id"]: s for s in active}
    if scopes:
        for scope in scopes:
            drawing_tracks = {rows[sid]["drawing_mppt_no"] for sid in scope["drawing_uids"]}
            tracks = {ranked[sid]["mpptNo"] for sid in scope["device_ids"] if sid in ranked}
            if len(tracks) != 1 or drawing_tracks != tracks:
                raise ValueError("String closure must cover one physical MPPT")
        resolve_scopes("string", choices, fixed, scopes, ranked.keys(), groups, conflicts)
    for sid, row in rows.items():
        for target in sorted(choices[sid]):
            yield sid, device_path(
                ranked[target], drawing_inverter_uid=row["drawing_inverter_uid"], device_inverter_id=inverter_id,
                drawing_mppt_no=row["drawing_mppt_no"], confirmed=confirmed and sid in fixed,
                drawing_count=len(rows), active_count=len(active), method=method if sid in direct else "inferred",
            )


def attach_members(result, series, bindings, *, count_disputed):
    status, members, basis, effective = membership_outcome(
        series, result["configured_component_count"], count_disputed=count_disputed,
    )
    result["membership_status"] = status
    if members is None:
        result.update(module_uids=None, effective_component_count=None, count_basis=basis)
        return
    result.update(
        module_uids=list(members), component_ids_by_module_uid={mid: bindings[mid] for mid in members if mid in bindings},
        drawing_component_count=len(members), count_basis=basis, effective_component_count=effective,
    )
