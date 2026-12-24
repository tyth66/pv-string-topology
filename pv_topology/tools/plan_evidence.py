"""Re-read framed inverter numbers and complete vector string runs on layout-only PDFs."""
from collections import Counter, defaultdict
from hashlib import sha256
from itertools import combinations

import pymupdf

from pv_topology.contracts.association_scopes import equipment_number
from pv_topology.contracts.device_snapshot import ranked_strings
from pv_topology.contracts.route_partition import verified_partition_links
from pv_topology.extract.glyph.recognition import boxed_groups, original_labels
from pv_topology.extract.sources import pdf_page


def _inventory(topology, inverter):
    key, code = inverter["uid"], inverter["original_code"]
    strings = {s["uid"]: s for s in topology["strings"]}
    series = {s["string_uid"]: s for s in topology["relations"]["series"]}
    rows = {}
    pending = []
    for link in topology["relations"]["string_connections"]:
        parent = link["inverter"]
        sid = link["string_uid"]
        string = strings[sid]
        label = string["original_code"] or ""
        if not label.startswith(code + "-"):
            if parent["target_uid"] == key or key in parent.get("candidates", []):
                return
            continue
        path = series[sid]
        if (label in rows or path["membership"]["status"] != "confirmed"
                or path.get("membership_reverse_status") != "supported"
                or path.get("label_binding_status") != "supported"):
            return
        if parent["status"] == "confirmed":
            if parent["target_uid"] != key or parent["basis"] != "cross_page_inverter_legend":
                return
        elif (parent["status"] == "unresolved" and parent.get("candidates") == [key]
              and parent["observed_code"] == code):
            pending.append(label)
        else:
            return
        rows[label] = string["evidence_uids"]
    if (pending and len(pending) < len(rows)
            and set(rows) == {f"{code}-{i}" for i in range(1, len(rows) + 1)}):
        return rows, sorted(pending)


def _frame(markers, code, keys, evidence):
    matched = [m for m in markers if m["code"] == code]
    if len(matched) != 1:
        return
    marker, = matched
    refs = [key for key in keys if evidence[key].get("bbox") == marker["bbox"]]
    if len(refs) == 1:
        return refs[0], marker["fill"]


def _routes(strings, labels, wire, paths, evidence):
    """Bind each occurrence to its own glyph run and the cable recorded on that string."""
    if len(labels) != len(strings):
        return
    lookup = {(r["code"], tuple(r["seqnos"])): r["bbox"] for r in labels if r.get("seqnos")}
    proof, routes = [], {}
    for string in strings:
        refs = [evidence[k] for k in string["evidence_uids"] if evidence[k]["unit_uid"] == wire]
        glyphs = [r for r in refs if (string["original_code"], tuple(r.get("seqnos", []))) in lookup]
        if len(glyphs) != 1:
            return
        label, = glyphs
        if lookup.pop((string["original_code"], tuple(label["seqnos"]))) != label["bbox"]:
            return
        cables = [r for r in refs if len(r.get("seqnos", [])) == 1 and r != label]
        if len(cables) != 1:
            return
        cable, = cables
        strokes = paths[cable["seqnos"][0]]
        if len(strokes) != 1:
            return
        line, = strokes
        if (not line["stroke"] or line["fill"] != line["stroke"]
                or not pymupdf.Rect(cable["bbox"]).contains(pymupdf.Rect(line["bbox_pt"]))):
            return
        proof.extend([label["uid"], cable["uid"]])
        routes[string["uid"]] = dict(uid=cable["uid"], stroke=list(line["stroke"]), bbox=line["bbox_pt"])
    return routes, proof


def _paired_plans(snapshot, entries, wire, page, evidence):
    options: list[tuple[dict, dict]] = []
    for (left, first, a), (right, second, b) in combinations(entries, 2):
        frames = {left["uid"]: first, right["uid"]: second}
        prefixes = (left["original_code"] + "-", right["original_code"] + "-")
        strings = [s for s in snapshot.topology["strings"] if (s["original_code"] or "").startswith(prefixes)]
        if len(strings) != a["count"] + b["count"]:
            continue
        labels = [r for r in page["labels"] if r["code"].startswith(prefixes)]
        verified = _routes(strings, labels, wire, page["strokes"], evidence)
        if not verified:
            continue
        routes, refs = verified
        basis = "跨页框号一致，接线图中两区原始路径不跨界且各自线色一致，重复串标在每区各出现一次，连续编号与启用数量吻合"
        proof = dict(frames=frames, routes=routes, basis=basis,
                     evidence_uids=sorted(refs + list(first.values()) + list(second.values())))
        resolved = verified_partition_links(snapshot, proof)
        if not resolved:
            continue
        counts = Counter(r["inverter"]["target_uid"] for r in snapshot.topology["relations"]["string_connections"])
        counts.update(key for key, _ in resolved.values())
        if counts[left["uid"]] != a["count"] or counts[right["uid"]] != b["count"]:
            continue
        scopes = [dict(drawing_uids=[inv["uid"]], device_ids=[device["id"]], basis=basis,
                       evidence_uids=proof["evidence_uids"]) for inv, device in ((left, a), (right, b))]
        locator = dict(frames=[first, second], routes=sorted(routes[sid]["uid"] for sid in resolved))
        options.append((dict(codes=[left["original_code"], right["original_code"]], locator=locator,
                             labels=len(strings)), dict(inverter_scopes=scopes, route_partitions=[proof])))
    uses = Counter(key for item, _ in options for key in item["codes"])
    for item, facts in options:
        if all(uses[k] == 1 for k in item["codes"]):
            yield item, facts


def plan_candidates(snapshot, originals, devices, mapping):
    """Offer only complete, independently verifiable sets of drawing locators."""
    topology = snapshot.topology
    unresolved = {uid for link in topology["relations"]["string_connections"]
                  for uid in link["inverter"].get("candidates", [])}
    duplicates = {issue["target_uid"] for issue in snapshot.issues["issues"] if issue["type"] == "duplicate_label"}
    if not unresolved and not duplicates:
        return
    evidence = {r["uid"]: r for r in snapshot.evidence["evidence"]}
    duplicate_pages = {evidence[k]["unit_uid"] for s in topology["strings"] if s["uid"] in duplicates
                       for k in s["evidence_uids"]}
    units = {u["uid"]: u for u in snapshot.evidence["units"]}
    sources = {s["uid"]: s["sha256"] for s in snapshot.evidence["sources"]}
    blobs = {sha256(data).hexdigest(): data for data in originals.values()}
    numbers = Counter(equipment_number(i["original_code"]) for i in topology["inverters"])
    peers = defaultdict(list)
    for device in devices.inverters:
        peers[equipment_number(device.get("name"), device=True)].append(device)

    pages = {}
    pairs = defaultdict(list)
    for inv in topology["inverters"]:
        key, code = inv["uid"], inv["original_code"]
        if (key not in unresolved and not duplicates) or inv.get("access_diagram", {}).get("status") != "absent":
            continue
        number = equipment_number(code)
        if not number or numbers[number] != 1 or len(peers[number]) != 1:
            continue
        device, = peers[number]
        parent = mapping["inverters"][key]
        if (parent["status"] != "candidate" or "group_id" in parent
                or device["id"] not in parent["candidates"]):
            continue
        inventory = _inventory(topology, inv)
        try:
            active = ranked_strings(device)
        except ValueError:
            # An invalid rank inventory is already reported by the initial association.
            continue
        if inventory and len(inventory[0]) != len(active):
            continue
        by_unit = defaultdict(list)
        for ref in inv["evidence_uids"]:
            by_unit[evidence[ref]["unit_uid"]].append(ref)
        if len(by_unit) != 2:
            continue
        wire, overview = sorted(by_unit, key=lambda u: units[u]["decision"] != "extract")
        if not inventory and wire not in duplicate_pages:
            continue
        if (units[wire]["decision"] != "extract" or units[overview]["decision"] != "reference"
                or units[wire]["source_uid"] != units[overview]["source_uid"]
                or units[wire]["page"] == units[overview]["page"]):
            continue
        frames = []
        for uid in (wire, overview):
            if units[uid]["kind"] != "pdf_page":
                break
            if uid not in pages:
                unit = units[uid]
                data = blobs[sources[unit["source_uid"]]]
                with pymupdf.open(stream=data, filetype="pdf") as pdf:
                    page = pdf_page(pdf[unit["page"] - 1], True)
                strokes = defaultdict(list)
                if uid in duplicate_pages:
                    for path in page["paths"]:
                        strokes[path["seqno"]].append({k: path[k] for k in ("stroke", "fill", "bbox_pt")})
                pages[uid] = dict(markers=list(boxed_groups(page["paths"])), strokes=strokes,
                                  labels=list(original_labels(page)) if uid == wire else [])
            frame = _frame(pages[uid]["markers"], code, by_unit[uid], evidence)
            if not frame:
                break
            frames.append(frame)
        if len(frames) != 2 or frames[0][1] != frames[1][1]:
            continue
        locator = dict(wiring=frames[0][0], overview=frames[1][0])
        if not inventory:
            pairs[wire, overview].append((inv, locator, dict(id=device["id"], count=len(active))))
            continue
        rows, pending = inventory
        labels = [r for r in pages[wire]["labels"] if r["code"].startswith(code + "-")]
        if Counter(r["code"] for r in labels) != Counter(rows.keys()):
            continue
        proof = [ref for ref, _ in frames]
        for label in labels:
            refs = [ref for ref in rows[label["code"]] if evidence[ref]["unit_uid"] == wire
                    and evidence[ref].get("bbox") == label["bbox"]
                    and label.get("seqnos") and evidence[ref].get("seqnos") == label["seqnos"]]
            if len(refs) != 1:
                break
            proof.append(refs[0])
        else:
            scope = dict(drawing_uids=[key], device_ids=[device["id"]], evidence_uids=sorted(proof),
                         basis=f"{code} 在接线图与总图框号一致，连续串标 {len(rows)} 个与同编号设备启用串数一致。"
                               f"仅确认逆变器身份，{len(pending)} 条争议接线仍待核实。")
            yield dict(code=code, locator=locator, labels=len(labels), pending=pending), dict(inverter_scopes=[scope])
    for (wire, _), entries in pairs.items():
        yield from _paired_plans(snapshot, entries, wire, pages[wire], evidence)
