"""Closed equipment sets derived from the drawing and the active device inventory."""
from collections import Counter, defaultdict
import re
import unicodedata


def equipment_number(code, *, device=False):
    text = unicodedata.normalize("NFKC", code or "").strip().upper()
    if device:
        text = re.sub(r"^\d+号楼", "", text)
    match = re.fullmatch(r"(?:NB?|INV)[- ]*0*([1-9]\d*)|0*([1-9]\d*)[号#]逆变器", text)
    return int(match[1] or match[2]) if match else None


def inverter_scopes(inverters, devices, drawing, active, choices, fixed, *, topology=None, serial_suffix=False):
    """Close an equipment number by member closure or verified string ownership."""
    if topology is None:
        links = {}
    else:
        links = {link["string_uid"]: link for link in topology["relations"]["string_connections"]}
    plans = defaultdict(list)
    inventory = defaultdict(list)
    for inv in inverters:
        plans[equipment_number(inv["original_code"])].append(inv)
    for device in devices:
        name = device.get("name", "")
        if serial_suffix and (serial := device.get("sn")) and name.endswith("-" + serial):
            # The suffix identifies this inventory record, not a serial observed in the drawing.
            if match := re.fullmatch(r"((?:NB?|INV)\d+)号?逆变器", name.removesuffix("-" + serial), re.I):
                name = match[1]
        inventory[equipment_number(name, device=True)].append(device["id"])
    for number in sorted((plans.keys() & inventory.keys()) - {None}):
        left, right = plans[number], inventory[number]
        if len(left) != len(right) or any(inv["uid"] in fixed for inv in left):
            continue
        if any(i not in active or i in fixed.values() for i in right):
            continue
        refs = set()
        for inv in left:
            rows = list(drawing[inv["uid"]].values())
            if not rows or not inv["evidence_uids"] or not set(right) & choices[inv["uid"]]:
                break
            member_closed = all(
                row["membership_status"] == "confirmed" and row["evidence_refs"] for row in rows
            )
            owned = (topology is not None and all(
                row["evidence_refs"]
                and (link := links.get(row["drawing_string_uid"])) is not None
                and _confirmed(link, "inverter")
                and link.get("source_checks", {}).get("inverter") == "supported"
                and link["inverter"].get("target_uid") == inv["uid"]
                for row in rows
            ))
            if not (member_closed or owned):
                break
            if any(len(active[i]) != len(rows) for i in right):
                break
            refs.update(inv["evidence_uids"])
            for row in rows:
                refs.update(row["evidence_refs"])
        else:
            yield dict(drawing_uids=sorted(i["uid"] for i in left), device_ids=sorted(right),
                       basis=f"逆变器设备编号 {number} 的原图路径归属与设备启用串清单一致，编号范围内无额外设备",
                       evidence_uids=sorted(refs))


def _confirmed(edge, field):
    return edge[field]["status"] == "confirmed" and (
        "source_checks" not in edge or edge["source_checks"].get(field) == "supported")


def string_scopes(topology, drawing, active, fixed):
    """Require a fully observed occupied terminal set before closing a physical MPPT."""
    relations = topology["relations"]
    usage = {t["uid"]: t.get("usage_status") for t in topology["terminals"]}
    ports: dict[str, dict[str, str | None]] = defaultdict(dict)
    for edge in relations["terminal_mppts"]:
        if _confirmed(edge, "target"):
            ports[edge["target"]["target_uid"]][edge["source_uid"]] = usage[edge["source_uid"]]
    links = {link["string_uid"]: link for link in relations["string_connections"]}
    for inv in topology["inverters"]:
        key = inv["uid"]
        if fixed.get(key) not in active or inv.get("access_diagram", {}).get("status") != "present":
            continue
        tracks = defaultdict(list)
        for row in drawing[key].values():
            tracks[row["drawing_mppt_no"]].append(row)
        for number, rows in tracks.items():
            if number is None or all(row["connection_order"] is not None for row in rows):
                continue
            edges = [links[row["drawing_string_uid"]] for row in rows]
            if any(not _confirmed(e, k)
                   for e in edges for k in ("inverter", "mppt", "terminal")):
                continue
            track_ids = {e["mppt"]["target_uid"] for e in edges}
            connected = {e["terminal"]["target_uid"] for e in edges}
            if len(track_ids) != 1 or len(connected) != len(rows):
                continue
            statuses = ports[track_ids.pop()]
            if set(statuses.values()) - {"used", "unused"}:
                continue
            if connected != {uid for uid, status in statuses.items() if status == "used"}:
                continue
            targets = [s["id"] for s in active[fixed[key]] if s["mpptNo"] == number]
            if len(targets) != len(rows) or not all(e["terminal"]["evidence_uids"] for e in edges):
                continue
            yield dict(drawing_uids=sorted(row["drawing_string_uid"] for row in rows),
                       device_ids=sorted(targets), basis=f"MPPT{number} 原图占用端子与组串逐一覆盖，设备有效输入数量一致",
                       evidence_uids=sorted({eid for row in rows for eid in row["evidence_refs"]}))


def _series(model):
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", model or "").upper())
    # KTL series can differ by revision digit. Keep maker, rating, series and voltage suffix.
    return re.sub(r"^([A-Z]+\d+KTL\d*-[A-Z])\d*(LV|HV)$", r"\1\2", text)


def _port_inventory(topology):
    from .association_drawing import _number

    ports = defaultdict(list)
    status = {t["uid"]: t["usage_status"] for t in topology["terminals"]}
    for edge in topology["relations"]["terminal_mppts"]:
        target = edge["target"]
        if not _confirmed(edge, "target") or not target["evidence_uids"]:
            return {}
        ports[target["target_uid"]].append(status[edge["source_uid"]])
    codes = {m["uid"]: _number(m["original_code"], "MPPT") for m in topology["mppts"]}
    result: dict[str, dict] = defaultdict(dict)
    for edge in topology["relations"]["mppt_inverters"]:
        target = edge["target"]
        if not _confirmed(edge, "target") or not target["evidence_uids"]:
            return {}
        inv = result[target["target_uid"]]
        track = edge["source_uid"]
        number, usage = codes[track], ports[track]
        if not number or number in inv or not usage or set(usage) - {"used", "unused"}:
            return {}
        inv[number] = (len(usage), usage.count("used"))
    return result


def model_scopes(snapshot, devices, drawing, active, models, fixed, groups,
                 *, allow_unresolved_membership=False):
    """Infer only within a fully accounted series, retaining every indistinguishable pairing."""
    inverters = {i["uid"]: i for i in snapshot.topology["inverters"]}
    evidence = {e["uid"]: e["unit_uid"] for e in snapshot.evidence["evidence"]}
    for key, record in models.items():
        if (key not in inverters or record["evidence_uid"] not in inverters[key]["evidence_uids"]
                or evidence[record["evidence_uid"]] != record["unit_uid"] or not _series(record["model"])):
            raise ValueError("Invalid inverter model evidence")
    if drawing.get(None) or any(not _series(d.get("model")) for d in devices):
        return
    reserved = set(fixed)
    for group in groups:
        reserved.update(group["drawing_uids"])
    if not (inverters.keys() - reserved) <= models.keys():
        return
    ports = _port_inventory(snapshot.topology)
    plans = defaultdict(list)
    inventory = defaultdict(list)
    for key in inverters.keys() - reserved:
        plans[_series(models[key]["model"])].append(key)
    taken = set(fixed.values()) | {d for g in groups for d in g["candidates_by_device"]}
    for device in devices:
        if device["id"] not in taken:
            inventory[_series(device["model"])].append(device)
    for family, keys in sorted(plans.items()):
        peers = inventory[family]
        if (len(keys) != len(peers) or len({models[k]["model"] for k in keys}) != 1
                or len({d["model"] for d in peers}) != 1 or any(d["id"] not in active for d in peers)):
            continue
        left, right = defaultdict(list), defaultdict(list)
        for key in keys:
            rows = drawing[key].values()
            usage = Counter(row["drawing_mppt_no"] for row in rows)
            if (not rows or key not in ports or inverters[key].get("access_diagram", {}).get("status") != "present"
                    or any((not allow_unresolved_membership and r["membership_status"] != "confirmed")
                           or not r["evidence_refs"]
                           for r in rows)
                    or usage != Counter({n: count for n, (_, count) in ports[key].items()})):
                break
            left[tuple(sorted(ports[key].items()))].append(key)
        else:
            for device in peers:
                used = Counter(s["mpptNo"] for s in active[device["id"]])
                profile = tuple(sorted((m["mpptNo"], (len(m["strings"]), used[m["mpptNo"]])) for m in device["mppts"]))
                right[profile].append(device["id"])
            if {k: len(v) for k, v in left.items()} != {k: len(v) for k, v in right.items()}:
                continue
            for profile in sorted(left):
                members = sorted(left[profile])
                yield dict(drawing_uids=members, device_ids=sorted(right[profile]),
                           evidence_uids=sorted({ref for k in members for ref in inverters[k]["evidence_uids"]}),
                           basis=f"图纸 {models[members[0]]['model']}，设备 {peers[0]['model']}。"
                                 f"系列 {family} 全组台数、逐 MPPT 端子与启用串分布一致，按组内接入分布推断。")
