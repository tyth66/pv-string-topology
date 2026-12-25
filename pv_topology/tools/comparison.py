"""Read-only comparison of physical MPPT occupancy after drawing acceptance."""

from collections import Counter, defaultdict

from pv_topology.contracts.association import association_reasons
from pv_topology.contracts.association_drawing import drawing_rows
from pv_topology.contracts.bundle import read_bundle
from pv_topology.contracts.device_snapshot import read_devices
from pv_topology.workspace.io import read_json


def compare_mppts(store, bundle: str, devices: str, plant_id: str):
    """Group inverters by connected strings per physical MPPT. Equal counts do not establish identity."""
    data = read_json(store.root / bundle)
    snapshot = read_bundle(data)
    inventory = read_devices(read_json(store.root / devices), plant_id)
    return occupancy_report(snapshot, inventory, data["manifest.json"]["version"])


def occupancy_report(snapshot, inventory, drawing_version):
    drawing, _, _ = drawing_rows(snapshot, {})
    groups: dict[tuple, dict[str, list]] = defaultdict(lambda: {"drawing_inverters": [], "device_inverter_ids": []})
    incomplete = []
    for inv in sorted(snapshot.topology["inverters"], key=lambda row: row["uid"]):
        rows = drawing[inv["uid"]]
        counts = Counter(row["drawing_mppt_no"] for row in rows.values())
        item = dict(uid=inv["uid"], code=inv["original_code"])
        if not counts or None in counts:
            incomplete.append(dict(item, strings=len(rows), missing_mppt=counts[None]))
            continue
        groups[tuple(sorted(counts.items()))]["drawing_inverters"].append(item)
    for device in sorted(inventory.inverters, key=lambda row: row["id"]):
        counts = Counter(mppt["mpptNo"] for mppt in device["mppts"] for s in mppt["strings"] if s["isMain"])
        groups[tuple(sorted(counts.items()))]["device_inverter_ids"].append(device["id"])
    return dict(plant_id=inventory.plant_id, device_version=inventory.version,
                drawing_version=drawing_version,
                strings_without_inverter=sorted(drawing[None]), incomplete_inverters=incomplete,
                occupancy_groups=[dict(strings_by_mppt=dict(key), **group) for key, group in sorted(groups.items())])


def association_findings(snapshot, inventory, mapping):
    """Locate unresolved identities and design differences without changing the solver's decisions."""
    counts = {inv["id"]: sum(s["isMain"] for mppt in inv["mppts"] for s in mppt["strings"])
              for inv in inventory.inverters}
    codes = {row["uid"]: row["original_code"] for row in snapshot.topology["inverters"]}
    inverters = {}
    for key, row in mapping["inverters"].items():
        target = row["device_inverter_id"]
        if target and counts[target] == row["drawing_count"]:
            continue
        choices = [target] if target else row["candidates"]
        inverters[key] = dict(original_code=codes[key], status=row["status"], drawing_count=row["drawing_count"],
                              device_active_counts={device: counts[device] for device in choices},
                              evidence_refs=row["evidence_refs"])
    strings = {}
    for key, row in mapping["strings"].items():
        if (row["status"] == "confirmed" and row["mppt_check"] != "different"
                and row["count_basis"] not in {"membership_unresolved", "conflict", "drawing_corrected"}):
            continue
        fields = ("original_code", "drawing_inverter_uid", "drawing_mppt_no", "connection_order", "status",
                  "device_string_id", "device_mppt_no", "mppt_check", "count_basis", "drawing_component_count",
                  "configured_component_count", "evidence_refs")
        strings[key] = {field: row[field] for field in fields if field in row}
        strings[key]["candidate_basis"] = [
            {k: path[k] for k in ("device_inverter_id", "device_string_id", "device_mppt_no", "active_rank",
                                  "mppt_active_rank", "method", "mppt_check")}
            for path in row["candidates"]
        ]
        strings[key]["device_candidates"] = sorted(p["device_string_id"] for p in row["candidates"])
    summary = mapping["summary"]
    return dict(drawing_minus_active=summary["drawing_strings"] - summary["active_strings"],
                summary=summary, inverters=inverters, strings=strings)


def association_trial(snapshot, inventory, baseline, mapping):
    """Compare a verified trial to the frozen baseline, including the device side of each gap."""
    if any(baseline[k] != mapping[k] for k in ("drawing_version", "drawing_digest", "device_version", "binding_version",
                                               "policy_version")) or mapping["device_version"] != inventory.version:
        raise ValueError("Incompatible association trial versions")
    findings = association_findings(snapshot, inventory, mapping)
    summary = findings["summary"]
    pending = set(summary["candidate_device_strings"]) | set(summary["unmatched_device_strings"])
    candidates = defaultdict(list)
    for key, row in findings["strings"].items():
        for device in row["device_candidates"]:
            candidates[device].append(key)
    findings["pending_devices"] = {
        s["id"]: dict(inverter_id=inv["id"], mpptNo=mppt["mpptNo"], stringNo=s["stringNo"],
                      drawing_uids=sorted(candidates[s["id"]]))
        for inv in inventory.inverters for mppt in inv["mppts"] for s in mppt["strings"] if s["id"] in pending
    }
    findings["inferred_orders"] = [item for item in mapping["observations"].get("orders", []) if "inference" in item]
    findings["inverter_groups"] = [
        dict(drawing_uids=g["drawing_uids"], candidates_by_device=g["candidates_by_device"], basis=g["basis"])
        for g in mapping["groups"] if g["kind"] == "inverter"
    ]
    findings["excluded_inverter_candidates"] = {
        key: sorted(excluded) for key, row in mapping["inverters"].items()
        if (excluded := set(baseline["inverters"][key]["candidates"]) - set(row["candidates"]))
    }
    findings["reasons"] = association_reasons(mapping, snapshot, inventory)
    findings.update(mapping_id=mapping["mapping_id"], baseline_id=baseline["mapping_id"],
                    path_changes={}, attachment_changes={}, conflicts=mapping["issues"])

    def paths(row):
        if row["device_string_id"]:
            return {row["device_string_id"]}
        return {path["device_string_id"] for path in row["candidates"]}

    def attachment(row):
        if row["module_uids"]:
            return dict(device_string_id=row["device_string_id"], module_uids=sorted(row["module_uids"]))
        return None

    for sid, row in mapping["strings"].items():
        old = baseline["strings"][sid]
        before, after = paths(old), paths(row)
        if before != after:
            findings["path_changes"][sid] = dict(
                excluded=sorted(before - after), added=sorted(after - before), method=row.get("method"),
                parent=row["drawing_inverter_uid"], evidence_refs=row["evidence_refs"],
                retained=sorted(before & after),
            )
        previous, current = attachment(old), attachment(row)
        if previous != current:
            findings["attachment_changes"][sid] = dict(before=previous, after=current)
    if findings["excluded_inverter_candidates"] or findings["path_changes"]:
        findings["trial_observations"] = mapping["observations"]
    for kind, field in (("inverters", "device_inverter_id"), ("strings", "device_string_id")):
        changes = {}
        for key, row in mapping[kind].items():
            before = baseline[kind][key]
            if before[field] != row[field]:
                changes[key] = dict(before=before[field], after=row[field])
        findings["changed_" + kind] = changes
    return findings
