"""Resolve local access-table labels within their observed equipment hierarchy."""
from typing import Any

from collections import Counter, defaultdict

from .drawing import assessment, uid

LEVELS = ("inverter", "mppt", "terminal")


def entity(identifier, code, refs):
    return dict(
        uid=identifier,
        code=code,
        original_code=code,
        code_source="drawing" if code else "generated",
        evidence_uids=sorted(set(refs)),
    )


def number(rows, prefix, issue, *, conflicts=None):
    counts = Counter(row["code"] for row in rows)
    used = set(counts)
    index = 1
    for row in sorted(rows, key=lambda r: r["uid"]):
        code = row["code"]
        if code and counts[code] > 1:
            if conflicts is None or row["uid"] in conflicts:
                issue("code_conflict", row, "original_code", "同一范围内出现重复编号")
            row.update(code=None, code_source="generated")
    for row in sorted(rows, key=lambda r: r["uid"]):
        if row["code"]:
            continue
        while f"{prefix}-{index:03}" in used:
            index += 1
        row["code"] = f"{prefix}-{index:03}"
        index += 1


def build_devices(work, manifest, strings, drawing, issue, reviews):
    inventory = {}
    by_code = defaultdict(list)
    source = manifest["source"]
    connections = work["connection_observations"]

    unknown_parent = {}
    identities = set()
    usage_conflicts = set()
    usage_conflict_reason = "同一端子同时存在占用和未接入证据"
    groups = {
        row["group_id"]: row["inverter_id"] for row in source.get("inverter_groups", []) if row.get("inverter_id")
    }

    def add(path, ref, usage="unknown", *, anchor=None, code=None):
        level = LEVELS[len(path) - 1]
        if code is None and isinstance(path[-1], str):
            code = path[-1]
        evidence = drawing.observe(ref, f"{level} {code or '未标号'}，使用状态 {usage}")
        if path not in inventory:
            if isinstance(anchor, dict):
                anchor = {k: v for k, v in anchor.items() if k not in {"file", "region_id"}}
                if anchor.get("entity_handles"):
                    anchor.pop("bbox", None)
            key = uid(level, anchor) if anchor else uid(level, path)
            if key in identities:
                key = uid(level, anchor, path)
            identities.add(key)
            device = entity(key, code, [evidence])
            device.update(geometry=None, usage_status=usage)
            if level == "inverter":
                device.update(name=None, model=None)
            inventory[path] = device
            if code:
                by_code[level, code].append(path)
        device = inventory[path]
        if evidence not in device["evidence_uids"]:
            device["evidence_uids"].append(evidence)
        if usage != "unknown":
            if level == "terminal" and device["usage_status"] not in ("unknown", usage):
                usage_conflicts.add(path)
            elif device["usage_status"] == "unknown":
                device["usage_status"] = usage

    paths_by_key: dict[str, tuple[Any, ...]] = {}
    observations = source.get("device_inventory", [])
    for row in sorted(observations, key=lambda item: LEVELS.index(item["kind"])):
        kind, key, ref = row["kind"], row["key"], row["source_ref"]
        if not isinstance(key, str) or not key.strip() or key in paths_by_key:
            raise ValueError("Each equipment observation requires a unique key")
        usage = row.get("usage_status", "unknown")
        code = row.get("original_code")
        if (
            usage not in {"used", "unused", "unknown"}
            or code is not None
            and (not isinstance(code, str) or not code.strip())
        ):
            raise ValueError(f"Invalid equipment observation: {key}")
        depth = LEVELS.index(kind)
        parent_key = row.get("parent_key")
        parent = paths_by_key[parent_key] if parent_key else (None,) * depth
        if len(parent) != depth:
            raise ValueError(f"Invalid equipment parent: {key}")
        path = parent + (code or (key,),)
        if path in inventory or depth and not parent_key:
            path = parent + ((key,),)
        if depth and not parent_key:
            unknown_parent[path] = row
        paths_by_key[key] = path
        add(path, ref, usage, anchor=key, code=code)
        if kind == "inverter":
            inventory[path].update(name=row.get("name"), model=row.get("model"))
        if row.get("polygon"):
            inventory[path]["geometry"] = drawing.device_geometry(ref, row["polygon"])
        if row.get("basis"):
            inventory[path]["evidence_uids"].append(drawing.observe(ref, row["basis"]))

    for row in source.get("inverter_groups", []):
        if row.get("inverter_id") and row.get("source_ref"):
            path = (row["inverter_id"],)
            add(path, row["source_ref"], anchor=row["source_ref"])
            for field in ("name", "model"):
                if row.get(field):
                    inventory[path][field] = row[field]
    note_tracks = set()
    capacity_refs = {}
    for row in work.get("system_inverters", []):
        anchor = row["source_refs"][0]
        if "legend_strings" in row:
            # The first verified string can change when a missing member is recovered.
            anchor = {**row["source_refs"][1], "inverter_id": row["inverter_id"]}
        for ref in row["source_refs"]:
            add((row["inverter_id"],), ref, anchor=anchor)
        if "rating_kw" in row:
            symbol, caption = row["source_refs"]
            device = inventory[(row["inverter_id"],)]
            x, y, u, v = symbol["bbox"]
            device["geometry"] = drawing.device_geometry(symbol, [[x, y], [u, y], [u, v], [x, v]])
            device["evidence_uids"].append(drawing.observe(caption, f"逆变器标注 {row['caption']}"))
        if "capacity" in row:
            capacity = row["capacity"]
            code = row["inverter_id"]
            capacity_refs[code] = drawing.observe(capacity["source_ref"], f"{code} 汇总表组件数量 {capacity['module_count']}")
            inventory[(code,)]["evidence_uids"].append(capacity_refs[code])
        if "cad_polygon" in row:
            inventory[(row["inverter_id"],)]["geometry"] = drawing.device_geometry(row["source_refs"][0], row["cad_polygon"])
        for track in row.get("tracks", []):
            path = (row["inverter_id"], track["code"])
            note_tracks.add(path)
            add(path, track["source_ref"], "used", anchor=track["source_ref"])
            if "system_ref" in track:
                add(path, track["system_ref"])
    observations = [
        (kind, item)
        for kind, rows in (
            ("mppt", source.get("mppt_inventory", [])),
            ("terminal", source.get("terminal_inventory", [])),
            ("access", manifest.get("access_rows", [])),
            ("connection", connections),
        )
        for item in rows
    ]
    for kind, row in observations:
        ref = row.get("source_ref")
        if not ref:
            continue
        path = ()
        for field in LEVELS:
            code = row.get("inverter_id" if field == "inverter" else field)
            if field == "inverter" and not code and row.get("group_id") and row.get("mppt") and kind == "access":
                path = (groups.get(row["group_id"], (row["group_id"],)),)
                add(path, row.get("block_source_ref") or ref)
                continue
            status = row.get(field + "_status", "confirmed")
            if (kind == "access" and field in (row.get("access_column_mismatch") or [])
                    and field not in (row.get("corrected") or {})):
                status = "unresolved"
            if not code or status != "confirmed":
                break
            path += (str(code),)
            usage = row.get("usage_status", "unknown") if field == "terminal" else "unknown"
            if field == "terminal" and row.get("reserved"):
                usage = "unused"
            if field == "terminal" and row.get("string_id") and kind == "access":
                usage = "used"
            anchor = row.get(field + "_source_ref")
            if field == kind:
                anchor = ref
            add(path, anchor or ref, usage, anchor=anchor)
            if field == "terminal" and row.get("usage_source_ref"):
                evidence = drawing.observe(row["usage_source_ref"], f"组串编号栏标记 {row['usage_marker']}，端子未接入")
                inventory[path]["evidence_uids"].append(evidence)

    scopes = defaultdict(list)
    for path, device in inventory.items():
        scopes[path[:-1]].append(device)
    for parent, rows in scopes.items():
        number(rows, ("INV", "MPPT", "TERM")[len(parent)], issue)

    links = []
    owners = defaultdict(list)
    for row in connections:
        string = strings[row["string_id"]]
        link = dict(uid=uid("connection", string["uid"]), string_uid=string["uid"])
        links.append(link)
        parent_path: tuple[Any, ...] | None = None
        for level in LEVELS:
            key = "inverter_id" if level == "inverter" else level
            code = row.get(key)
            review = reviews.get((row["string_id"], level))
            codes = set()
            for record in (row, review or {}):
                for name in (level + "_candidate", level + "_candidates", "candidate_" + key + "s"):
                    values = record.get(name) or []
                    for candidate in values if isinstance(values, list) else [values]:
                        if isinstance(candidate, dict):
                            candidate = candidate.get(key) or candidate.get("value")
                        if candidate:
                            codes.add(str(candidate))
            if code:
                codes.add(str(code))
            paths = [
                path
                for value in sorted(codes)
                for path in by_code[level, value]
                if not parent_path or path[: len(parent_path)] == parent_path
            ]
            if level != "terminal" and row.get("system_candidates"):
                # MPPT numbers are local. Never combine one inverter with another inverter's input.
                depth = LEVELS.index(level) + 1
                paths = sorted({tuple(pair[:depth]) for pair in row["system_candidates"]})
            matches = [p for p in paths if inventory[p]["original_code"] == code]
            confirmed = row.get(level + "_status") == "confirmed" and len(matches) == 1
            refs = list(string["evidence_uids"])
            if row.get(level + "_source_ref"):
                refs.append(drawing.observe(row[level + "_source_ref"], f"{level} {code or sorted(codes)}"))
            if row.get("system_candidates"):
                for path in paths:
                    refs.extend(inventory[path]["evidence_uids"])
            basis = row.get(level + "_basis") or "原图未能唯一定位对应设备"
            if level == "inverter" and basis == "cad_inverter_configuration":
                basis = "接线图设备框号和组串编号分组一致，设计说明中的逐串块数及组件合计与原图路径相符"
            if level == "inverter" and basis == "wiring_symbol":
                zone = row["inverter_zone"]
                refs.extend(inventory[(code,)]["evidence_uids"])
                refs.append(drawing.observe(zone["source_ref"], f"同号分区共 {zone['string_count']} 串，"
                                            f"组件到设备最近距离 {zone['distance_pt']} pt"))
                basis = "组串完整编号与同区逆变器标注一致，原图走线、组件集合及设备位置相符"
            if level == "terminal" and row.get("terminal_unmarked"):
                basis = "已识别设备接入范围，未发现可定位的直流输入端子编号"
            if level != "terminal" and "partition" in row:
                zone = row["partition"]
                refs.extend(capacity_refs[inv] for inv in zone["inverters"])
                refs.append(drawing.observe(zone["source_ref"], f"接线分区共 {zone['module_count']} 块组件"))
                for anchor in zone.get("system_anchors", []):
                    desc = f"系统图 {anchor['inverter_id']} 的 {anchor['code']} 串共 {anchor['module_count']} 块"
                    refs.append(drawing.observe(anchor["source_ref"], desc))
                for anchor in zone.get("route_anchors", []):
                    desc = f"已核对 {anchor['string_id']} 接入 {anchor['inverter_id']}"
                    refs.append(drawing.observe(anchor["source_ref"], desc))
                if "route_anchors" in zone:
                    if not (level == "inverter" and any(a["route_id"] == row["route_id"]
                                                        for a in zone["route_anchors"])):
                        basis = "已核对组串确定两个分区与逆变器的一一对应，接入说明确定 MPPT"
                elif "system_anchors" in zone:
                    basis = "系统图逐串块数区分同容量分区，接入说明确定 MPPT"
                elif "conflicting_codes" in zone:
                    basis = "分区串数与组件总数唯一匹配，本串编号唯一且未涉及重号冲突"
                elif confirmed:
                    basis = "接线分区串号与组件数量唯一对应逆变器接入说明"
            method = "observed" if basis == "access_table" else "reasoned"
            if review:
                refs.extend(review["refs"])
                basis = review["resolution"]
                method = "reasoned"
            if confirmed:
                parent_path = matches[0]
                device = inventory[parent_path]
                refs.extend(device["evidence_uids"])
                owners[parent_path].append(link)
            elif code:
                basis = f"{basis}，局部编号 {code} 无法唯一定位实体"
            link[level] = dict(
                **assessment(confirmed, basis, refs, method),
                target_uid=device["uid"] if confirmed else None,
                observed_code=code or row.get(level + "_candidate"),
                candidates=[] if confirmed else sorted({inventory[p]["uid"] for p in paths}),
            )

        if row.get("terminal_basis") == "terminal_conflict":
            for candidate in link["terminal"]["candidates"]:
                device = next(d for d in inventory.values() if d["uid"] == candidate)
                issue("terminal_assignment_conflict", device, "assignment", "同一端子存在多条组串记录")
    for path, links_for_device in owners.items():
        device = inventory[path]
        if len(path) == 3 and device["usage_status"] == "unused":
            usage_conflicts.add(path)
        if path in usage_conflicts or len(path) == 3 and len(links_for_device) > 1:
            reason = usage_conflict_reason if path in usage_conflicts else "同一输入端子的占用记录冲突"
            if path not in usage_conflicts:
                issue("terminal_assignment_conflict", device, "assignment", reason)
            for link in links_for_device:
                link["terminal"].update(target_uid=None, status="unresolved", basis=reason, candidates=[device["uid"]])
        device["usage_status"] = "used"
    for link in links:
        for field in LEVELS:
            target = link[field]
            if target["status"] == "unresolved":
                issue("connection_unresolved", link, field, target["basis"], target["evidence_uids"])
    relations = {"string_connections": links, "terminal_mppts": [], "mppt_inverters": []}
    devices: dict[str, list[Any]] = {level + "s": [] for level in LEVELS}
    blank_cells = {}
    for grid in work.get("cad_grids", []):
        for cell in grid["blanks"]:
            blank_cells[grid["group"], cell["mppt"]] = dict(
                unit_id=grid["unit_id"], bbox=cell["bbox"], entity_handles=cell["handles"]
            )
    for path, device in sorted(inventory.items(), key=lambda item: -len(item[0])):
        devices[LEVELS[len(path) - 1] + "s"].append(device)
        if path in usage_conflicts:
            device["usage_status"] = "unknown"
            issue("terminal_assignment_conflict", device, "assignment", usage_conflict_reason)
        elif device["usage_status"] == "unknown" and path in blank_cells:
            proof = drawing.observe(blank_cells[path], "已核对原表序号、组串编号栏及块数栏，未印接入记录")
            device["evidence_uids"].append(proof)
            issue("device_usage_unmarked", device, "usage_status", "原表此 MPPT 的接入行均为空白，实际占用状态未知")
        elif device["usage_status"] == "unknown":
            issue("device_usage_unknown", device, "usage_status", "图纸缺少明确占用或空闲依据")
        if len(path) > 1:
            if path in unknown_parent:
                row = unknown_parent[path]
                reason = row.get("basis") or "原图无法唯一确定上级设备"
                candidates = [inventory[paths_by_key[k]]["uid"] for k in row.get("candidate_keys", [])]
                name = "terminal_mppts" if len(path) == 3 else "mppt_inverters"
                target = dict(
                    **assessment(False, reason, device["evidence_uids"], "reasoned"),
                    target_uid=None,
                    observed_code=row.get("parent_code"),
                    candidates=candidates,
                )
                relation = dict(uid=uid(name, device["uid"]), source_uid=device["uid"], target=target)
                relations[name].append(relation)
                issue("device_parent_unresolved", relation, "target", reason, device["evidence_uids"])
                continue
            parent = inventory[path[:-1]]
            if device["usage_status"] == "used":
                parent["usage_status"] = "used"
            name = "terminal_mppts" if len(path) == 3 else "mppt_inverters"
            target = dict(
                **assessment(True, "接线图逐串接入说明" if path in note_tracks else "接入表所属设备栏",
                             device["evidence_uids"] + parent["evidence_uids"]),
                target_uid=parent["uid"],
                observed_code=parent["original_code"],
                candidates=[],
            )
            relations[name].append(dict(uid=uid(name, device["uid"]), source_uid=device["uid"], target=target))
    return devices, relations
