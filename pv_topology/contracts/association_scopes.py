"""Closed equipment sets derived from the drawing and the active device inventory."""
from collections import defaultdict
import re
import unicodedata


def _equipment_number(code, *, device=False):
    text = unicodedata.normalize("NFKC", code or "").strip().upper()
    if device:
        text = re.sub(r"^\d+号楼", "", text)
    match = re.fullmatch(r"(?:NB?|INV)[- ]*0*([1-9]\d*)|0*([1-9]\d*)[号#]逆变器", text)
    return int(match[1] or match[2]) if match else None


def inverter_scopes(inverters, devices, drawing, active, choices, fixed):
    """An equipment designation needs independent support from the connected paths."""
    plans = defaultdict(list)
    inventory = defaultdict(list)
    for inv in inverters:
        plans[_equipment_number(inv["original_code"])].append(inv)
    for device in devices:
        inventory[_equipment_number(device.get("name"), device=True)].append(device["id"])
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
            if any(row["membership_status"] != "confirmed" or not row["evidence_refs"] for row in rows):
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


def string_scopes(topology, drawing, active, fixed):
    """Require a fully observed occupied terminal set before closing a physical MPPT."""
    relations = topology["relations"]
    usage = {t["uid"]: t.get("usage_status") for t in topology["terminals"]}
    ports: dict[str, dict[str, str | None]] = defaultdict(dict)
    for edge in relations["terminal_mppts"]:
        if edge["target"]["status"] == "confirmed":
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
            if any(e[k]["status"] != "confirmed" for e in edges for k in ("inverter", "mppt", "terminal")):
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
