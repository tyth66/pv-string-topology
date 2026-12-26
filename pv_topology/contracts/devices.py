"""Resolve local access-table labels within their observed equipment hierarchy."""
from collections.abc import Mapping
from typing import Any

from collections import Counter, defaultdict

from .drawing import assessment, uid

LEVELS = ("inverter", "mppt", "terminal")


def _reference_evidence(drawing, refs, description):
    evidence = []
    for ref in refs:
        if not isinstance(ref, Mapping) or not ref:
            continue
        clean = {key: value for key, value in ref.items() if value is not None}
        if not any(clean.get(key) for key in ("unit_id", "page", "layout")):
            continue
        identifier = drawing.observe(clean, description)
        if identifier not in evidence:
            evidence.append(identifier)
    return evidence


def _row_inverter_uid(row, groups, by_code, inventory):
    group_id = row.get("group_id")
    codes = [
        row.get("inverter_id"),
        groups.get(group_id) if group_id is not None else None,
        groups.get(row.get("inverter_id")),
        group_id if not row.get("inverter_id") else None,
    ]
    for code in codes:
        if code is None:
            continue
        paths = by_code.get(("inverter", str(code)), [])
        if len(paths) == 1:
            return inventory[paths[0]]["uid"]
    return None


def _sequence_reference_key(row):
    row_ref = row.get("row_source_ref")
    sequence_ref = row.get("sequence_source_ref")
    if not isinstance(row_ref, Mapping) or not isinstance(sequence_ref, Mapping):
        return None
    return (
        uid("access-row-ref", row_ref),
        uid("access-sequence-ref", sequence_ref),
    )


def _sequence_block_reliable(rows):
    if not rows:
        return False
    sequences = [row.get("seq") for row in rows]
    if any(type(value) is not int or value < 1 for value in sequences):
        return False
    if len(sequences) != len(set(sequences)) or set(sequences) != set(range(1, len(rows) + 1)):
        return False
    reference_keys = [_sequence_reference_key(row) for row in rows]
    if any(key is None for key in reference_keys):
        return False
    return len({key[0] for key in reference_keys}) == len(rows) and len({key[1] for key in reference_keys}) == len(rows)


def _pdf_reference_key(row):
    ref = row.get("source_ref")
    if not isinstance(ref, Mapping) or ref.get("coordinate_frame") != "pdf_display_pt":
        return None
    bbox = ref.get("bbox")
    if (
        not isinstance(bbox, (list, tuple))
        or len(bbox) != 4
        or any(not isinstance(value, (int, float)) or isinstance(value, bool) for value in bbox)
        or bbox[0] >= bbox[2]
        or bbox[1] >= bbox[3]
    ):
        return None
    return tuple(bbox)


def _explicit_pdf_block_reliable(rows):
    if not rows:
        return False
    sequences = [row.get("seq") for row in rows]
    if any(type(value) is not int or value < 1 for value in sequences):
        return False
    if len(sequences) != len(set(sequences)) or set(sequences) != set(range(1, len(rows) + 1)):
        return False
    geometries = [_pdf_reference_key(row) for row in rows]
    return all(geometry is not None for geometry in geometries) and len(set(geometries)) == len(rows)


def _access_row_strings(manifest, raw_rows):
    rows_by_id = defaultdict(list)
    for row in raw_rows:
        if row.get("row_id"):
            rows_by_id[row["row_id"]].append(row)
    owners = defaultdict(set)
    label_rows = {}
    for label in manifest.get("labels", []):
        row_ids = {
            claim.get("row_id")
            for claim in (label.get("electrical_assignment") or {}).get("claims", [])
            if claim.get("row_id")
        }
        for row_id in row_ids:
            owners[row_id].add(label.get("string_id"))
        if len(row_ids) == 1:
            label_rows[label.get("string_id")] = next(iter(row_ids))
    result = {}
    for string_id, row_id in label_rows.items():
        if len(rows_by_id[row_id]) == 1 and owners[row_id] == {string_id}:
            result[row_id] = string_id
    return result


def _sequence_groups(raw_rows, row_inverter):
    blocks = defaultdict(list)
    explicit = defaultdict(list)
    unblocked = defaultdict(list)
    for row in raw_rows:
        block_ref = row.get("block_source_ref")
        if isinstance(block_ref, Mapping) and block_ref:
            blocks[uid("access-block", block_ref)].append(row)
            continue
        inverter_uid = row_inverter.get(id(row))
        if inverter_uid is None:
            continue
        if row.get("seq") is not None:
            ref = row.get("source_ref") or {}
            explicit[
                inverter_uid, ref.get("source_id"), ref.get("region_id"),
                ref.get("unit_id"), ref.get("page"), ref.get("layout"),
            ].append(row)
        else:
            unblocked[inverter_uid].append(row)
    return blocks, explicit, unblocked


def _numbered_cad_rows(rows, row_strings):
    """A physical grid and contiguous printed IDs can establish active rank, never terminal ID."""
    connected: list[dict[str, Any]] = []
    for row in sorted(rows, key=lambda item: item["seq"]):
        if (not row["source_ref"].get("layout") or row.get("terminal") or not row.get("mppt")
                or row.get("corrected") or not row.get("mppt_source_ref")):
            return []
        if row.get("blank"):
            if row.get("count") or row.get("string_id"):
                return []
            continue
        code = row["string_id"]
        if (not code or not row.get("label_source_ref") or not row.get("count_source_ref")
                or code != f"{row['inverter_id']}-{len(connected)+1:02d}"
                or row_strings.get(row["row_id"]) != code):
            return []
        connected.append(row)
    return connected


def _ordered_rows(rows, inverter_uid, row_strings, string_uid_by_id, links_by_uid):
    ordered: list[tuple[str, int, dict[str, Any]]] = []
    seen = set()
    position = 0
    for row in sorted(rows, key=lambda item: item["seq"]):
        if row.get("blank") is True:
            break
        if row.get("reserved") is True:
            continue
        string_id = row_strings.get(row.get("row_id"))
        string_uid = string_uid_by_id.get(string_id)
        link = links_by_uid.get(string_uid) if string_uid else None
        if (
            link is None
            or link["inverter"]["status"] != "confirmed"
            or link["inverter"]["target_uid"] != inverter_uid
        ):
            break
        if string_id in seen:
            ordered = [item for item in ordered if item[0] != string_uid]
            break
        seen.add(string_id)
        position += 1
        ordered.append((string_uid, position, row))
    return ordered


def _terminal_geometry(row):
    geometry = _pdf_reference_key(row)
    if geometry is None:
        return None
    x0, y0, x1, y1 = geometry
    return y0, x0, y1, x1


def _terminal_lookup(inventory):
    result = defaultdict(list)
    for path, device in inventory.items():
        if len(path) != 3:
            continue
        inverter = inventory.get(path[:1])
        mppt = inventory.get(path[:-1])
        if not inverter or not mppt or not mppt.get("original_code") or not device.get("original_code"):
            continue
        result[inverter["uid"], mppt["original_code"], device["original_code"]].append(device["uid"])
    return result


def _attach_access_evidence(manifest, source, drawing, inventory, by_code, links, strings, systems=()):
    raw_rows = manifest.get("access_rows") or []
    terminals = source.get("terminal_inventory") or []
    groups = {
        row["group_id"]: row["inverter_id"]
        for row in source.get("inverter_groups", [])
        if row.get("group_id") and row.get("inverter_id")
    }
    row_inverter = {
        id(row): _row_inverter_uid(row, groups, by_code, inventory)
        for row in raw_rows
    }
    terminal_inverter = {
        id(row): _row_inverter_uid(row, groups, by_code, inventory)
        for row in terminals
    }
    access_diagrams: dict[str, dict[str, Any]] = {}

    def mark(inverter_uid, basis, evidence):
        if not inverter_uid or not evidence:
            return
        current = access_diagrams.setdefault(inverter_uid, {"basis": [], "evidence_uids": set()})
        if basis not in current["basis"]:
            current["basis"].append(basis)
        current["evidence_uids"].update(evidence)

    sequence_refs = ("row_source_ref", "sequence_source_ref", "block_source_ref")
    for row in raw_rows:
        inverter_uid = row_inverter[id(row)]
        refs = [row.get(name) for name in sequence_refs]
        refs.append(row.get("source_ref"))
        mark(inverter_uid, "原图接入表", _reference_evidence(drawing, refs, "原图接入表物理行及表头证据"))
    for row in terminals:
        mark(
            terminal_inverter[id(row)], "原图端子占用表",
            _reference_evidence(drawing, [row.get("source_ref"), row.get("usage_source_ref")],
                                "原图接入端子及占用标记证据"),
        )
    for table in source.get("access_tables", []):
        group_id = table.get("group_id")
        codes = [groups.get(group_id), table.get("inverter_id"), group_id]
        table_inverter_uids: list[str] = []
        for code in codes:
            if code is None:
                continue
            paths = by_code.get(("inverter", str(code)), [])
            if len(paths) == 1:
                table_inverter_uids.append(inventory[paths[0]]["uid"])
                break
        refs = [table.get("source_ref")]
        if not refs[0] and table.get("region_id"):
            refs.extend(
                entry.get("source_ref") or (entry.get("source_refs") or [None])[0]
                for entry in source.get("inverter_groups", [])
                if (entry.get("source_ref") or (entry.get("source_refs") or [{}])[0]).get("region_id")
                == table["region_id"]
            )
        if not refs[0] and table.get("layout") and table.get("header_handle"):
            refs[0] = {
                "source_id": table.get("source_id"),
                "layout": table["layout"],
                "coordinate_frame": "drawing_xy",
                "layer": table.get("layer"),
                "entity_handles": [table["header_handle"]],
                "bbox": table.get("bounds"),
            }
        evidence = _reference_evidence(drawing, refs, "原图接入表区域证据")
        if not table_inverter_uids and table.get("region_id"):
            for entry in source.get("inverter_groups", []):
                ref = entry.get("source_ref") or (entry.get("source_refs") or [{}])[0]
                if ref.get("region_id") != table["region_id"]:
                    continue
                paths = by_code.get(("inverter", str(entry.get("inverter_id"))), [])
                if len(paths) == 1:
                    table_inverter_uids.append(inventory[paths[0]]["uid"])
        for inverter_uid in table_inverter_uids:
            mark(inverter_uid, "原图接入表", evidence)

    ordered_by_string = defaultdict(list)
    labels = {row["uid"]: row.get("original_code") for row in strings.values()}
    owners = defaultdict(list)
    for link in links:
        if link["inverter"]["status"] == "confirmed":
            owners[link["inverter"]["target_uid"], labels[link["string_uid"]]].append(link)
    for system in systems:
        if not system.get("diagram_rows"):
            continue
        inverter_uid = inventory[(system["inverter_id"],)]["uid"]
        for position, row in enumerate(system["diagram_rows"], 1):
            evidence = _reference_evidence(drawing, [row["source_ref"]], "系统图组串接线行")
            mark(inverter_uid, "原图系统图接线", evidence)
            matches = owners[inverter_uid, row["code"]]
            if len(matches) != 1:
                continue
            link = matches[0]
            if link["mppt"]["status"] != "confirmed" or link["mppt"]["observed_code"] != row["mppt"]:
                continue
            ordered_by_string[link["string_uid"]].append(dict(
                inverter_uid=inverter_uid, value=position, evidence_uids=evidence,
                basis=f"系统图接线自上而下第 {position} 行，串号 {row['code']} 与接线说明一致",
            ))
    for inverter_uid, diagram in access_diagrams.items():
        device = next(device for device in inventory.values() if device["uid"] == inverter_uid)
        device["access_diagram"] = {
            "status": "present",
            "basis": "；".join(diagram["basis"]),
            "evidence_uids": sorted(diagram["evidence_uids"]),
        }

    row_strings = _access_row_strings(manifest, raw_rows)
    links_by_uid = {link["string_uid"]: link for link in links}
    string_uid_by_id = {string_id: row["uid"] for string_id, row in strings.items()}
    blocks, explicit, unblocked = _sequence_groups(raw_rows, row_inverter)
    groups_by_inverter = defaultdict(list)
    for rows in blocks.values():
        block_inverter_uids = {row_inverter.get(id(row)) for row in rows} - {None}
        if len(block_inverter_uids) > 1:
            for inverter_uid in block_inverter_uids:
                groups_by_inverter[inverter_uid].append((rows, True))
        elif block_inverter_uids:
            inverter_uid = next(iter(block_inverter_uids))
            if all(row_inverter.get(id(row)) == inverter_uid for row in rows):
                groups_by_inverter[inverter_uid].append((rows, True))
    for (inverter_uid, _source, _region, _unit, _page, _layout), rows in explicit.items():
        groups_by_inverter[inverter_uid].append((rows, False))
    for inverter_uid, candidates in groups_by_inverter.items():
        inverter_rows = [row for row in raw_rows if row_inverter.get(id(row)) == inverter_uid]
        if len(candidates) != 1 or unblocked.get(inverter_uid) or len(candidates[0][0]) != len(inverter_rows):
            continue
        rows, from_block = candidates[0]
        reliable = _sequence_block_reliable(rows) if from_block else _explicit_pdf_block_reliable(rows)
        if not reliable:
            continue
        connected = _numbered_cad_rows(rows, row_strings) if from_block else []
        ordered = _ordered_rows(connected or rows, inverter_uid, row_strings, string_uid_by_id, links_by_uid)
        if connected and len(ordered) != len(connected):
            continue
        for string_uid, position, row in ordered:
            refs = [row.get(name) for name in sequence_refs]
            refs.append(row.get("source_ref"))
            evidence = _reference_evidence(drawing, refs, "原图接入表行位置证据")
            if evidence:
                ordered_by_string[string_uid].append({
                    "inverter_uid": inverter_uid,
                    "value": position,
                    "basis": (f"接入表第 {row['seq']} 行，逐机连续串号与有接线的行序吻合，有效排名 {position}，不推断端子"
                              if connected else
                              f"按原图接入表物理行序号 {row['seq']} 读取，跳过明确预留位后为第 {position} 个接线位置"),
                    "method": "reasoned" if connected else "computed",
                    "evidence_uids": evidence,
                })

    terminal_lookup = _terminal_lookup(inventory)
    devices_by_uid = {device["uid"]: device for device in inventory.values()}
    terminals_by_inverter = defaultdict(list)
    for row in terminals:
        inverter_uid = terminal_inverter[id(row)]
        if inverter_uid:
            terminals_by_inverter[inverter_uid].append(row)
    terminal_to_strings = defaultdict(list)
    for link in links:
        terminal = link["terminal"]
        if (
            link["inverter"]["status"] == "confirmed"
            and terminal["status"] == "confirmed"
            and terminal.get("target_uid")
        ):
            terminal_to_strings[terminal["target_uid"]].append(link["string_uid"])
    for inverter_uid, rows in terminals_by_inverter.items():
        surfaces = set()
        for row in rows:
            ref = row.get("source_ref") or {}
            surfaces.add(tuple(ref.get(field) for field in ("source_id", "unit_id", "page", "layout", "region_id")))
        if len(surfaces) != 1:
            continue
        geometry = [_terminal_geometry(row) for row in rows]
        if any(item is None for item in geometry):
            continue
        unique_rows: dict[str, tuple[Any, dict[str, Any]]] = {}
        consistent = True
        for row, point in zip(rows, geometry, strict=True):
            if any(existing[0] == point for existing in unique_rows.values()):
                consistent = False
                break
            terminal_uid = terminal_lookup.get((inverter_uid, row.get("mppt"), row.get("terminal")), [])
            if len(terminal_uid) != 1:
                consistent = False
                break
            device = devices_by_uid[terminal_uid[0]]
            if row.get("usage_status") in ("used", "unused") and device["usage_status"] != row["usage_status"]:
                consistent = False
                break
            previous = unique_rows.get(terminal_uid[0])
            if previous is not None and (previous[0] != point or previous[1].get("usage_status") != row.get("usage_status")):
                consistent = False
                break
            unique_rows[terminal_uid[0]] = (point, row)
        if not consistent:
            continue
        position = 0
        terminal_observations = []
        unlinked_refs = []
        ordered_terminals = sorted(unique_rows.items(), key=lambda item: item[1][0])
        basis = "按 PDF 显示坐标自上而下、自左向右核对端子占用，明确空闲位不计入顺序"
        if all("raster_xref" not in row["source_ref"] for _, (_, row) in ordered_terminals):
            codes = [row["terminal"] for _, (_, row) in ordered_terminals]
            if any(code.startswith("PV") for code in codes):
                slot_numbers = range(1, len(codes) + 1)
                if set(codes) not in ({f"PV{n:02d}" for n in slot_numbers}, {f"PV{n}" for n in slot_numbers}):
                    continue
                ordered_terminals.sort(key=lambda item: int(item[1][1]["terminal"][2:]))
                basis = "按接入表完整的 PV 端子编号递增核对占用，明确空闲位不计入顺序"
        for physical_row, (terminal_uid, (_point, row)) in enumerate(ordered_terminals, 1):
            # An OCR gap can remove the entire terminal row, including its occupancy.
            if "raster_xref" in row["source_ref"] and row["terminal"] not in (
                f"PV{physical_row:02d}", str(physical_row)
            ):
                break
            usage = row.get("usage_status")
            if usage == "unknown":
                break
            if usage == "unused":
                if not row.get("usage_source_ref") and not row.get("usage_marker"):
                    break
                if terminal_to_strings.get(terminal_uid):
                    consistent = False
                    break
                continue
            if usage != "used":
                break
            linked = terminal_to_strings[terminal_uid]
            if not linked and row.get("usage_source_ref") and row.get("usage_marker"):
                # A printed string occupies its position even when its roof route is unresolved.
                unlinked_refs.extend([row["source_ref"], row["usage_source_ref"]])
                position += 1
                continue
            if len(linked) != 1:
                break
            position += 1
            string_uid = linked[0]
            evidence = _reference_evidence(
                drawing, [*unlinked_refs, row.get("source_ref"), row.get("usage_source_ref")],
                "原图端子物理位置及占用标记证据",
            )
            if evidence:
                terminal_observations.append((string_uid, {
                    "inverter_uid": inverter_uid,
                    "value": position,
                    "basis": basis,
                    "evidence_uids": evidence,
                }))
        if consistent:
            for string_uid, observation in terminal_observations:
                ordered_by_string[string_uid].append(observation)

    confirmed = {}
    unresolved = {}
    evidence_by_string: defaultdict[str, set[str]] = defaultdict(set)
    for string_uid, observations in ordered_by_string.items():
        link = links_by_uid.get(string_uid)
        if not link or link["inverter"]["status"] != "confirmed":
            continue
        inverter_uid = link["inverter"].get("target_uid")
        matching = [item for item in observations if item["inverter_uid"] == inverter_uid]
        values = {item["value"] for item in matching}
        evidence_by_string[string_uid].update(
            evidence for item in matching for evidence in item["evidence_uids"]
        )
        if len(values) == 1:
            confirmed[string_uid] = (inverter_uid, next(iter(values)), matching)
        elif len(values) > 1:
            unresolved[string_uid] = ("原图接入位置证据给出不同顺序", matching)
    positions = defaultdict(list)
    for string_uid, (inverter_uid, position, _items) in confirmed.items():
        positions[inverter_uid, position].append(string_uid)
    for string_uids in positions.values():
        if len(string_uids) < 2:
            continue
        for string_uid in string_uids:
            unresolved[string_uid] = ("同一逆变器内有多个组串争用同一接入位置", confirmed.pop(string_uid)[2])
    for string_uid, (inverter_uid, position, items) in confirmed.items():
        basis = "；".join(dict.fromkeys(item["basis"] for item in items))
        links_by_uid[string_uid]["connection_order"] = {
            "status": "confirmed",
            "value": position,
            **({"method": "reasoned"} if any(i.get("method") == "reasoned" for i in items) else {}),
            "basis": basis,
            "evidence_uids": sorted(
                evidence for item in items for evidence in item["evidence_uids"]
            ),
        }
    for string_uid, (basis, _items) in unresolved.items():
        link = links_by_uid.get(string_uid)
        if link:
            link["connection_order"] = {
                "status": "unresolved",
                "basis": basis,
                "evidence_uids": sorted(evidence_by_string[string_uid]),
            }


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
            device = inventory[(row["inverter_id"],)]
            device["geometry"] = drawing.device_geometry(row["source_refs"][0], row["cad_polygon"])
            if "name" in row:
                device["name"] = row["name"]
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
            if (level == "mppt" and not parent_path and not row.get("system_candidates")
                    and (zone := row.get("partition")) and zone.get("inverters")):
                zone_inverters = set(zone["inverters"])
                paths = [path for path in paths if len(path) == 2 and path[0] in zone_inverters]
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
                elif "conflicting_codes" in zone and row.get("string_id", "").partition("@")[0] in zone["conflicting_codes"]:
                    basis = "分区串数及组件总数唯一对应逆变器，重号未能区分 MPPT 和接入顺序"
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
    _attach_access_evidence(manifest, source, drawing, inventory, by_code, links, strings, work.get("system_inverters", []))
    return devices, relations
