"""Reconstruct a missing wiring code from the original grid and independent CAD passages."""

from collections import Counter

from shapely import LineString, MultiPolygon, box


def _unique_row(plan, topology, observed, access_rows, report, outcomes, passages, target):
    unit_id = target["source_ref"]["unit_id"]
    unit = next(u for u in plan.ledger["units"] if u["unit_id"] == unit_id)
    signals = unit["signals"]
    # Capacity, empty slots and neighbouring cables are properties of one layout.
    grids = [g for g in report.get("cad_grids", []) if g["unit_id"] == unit_id]
    strings = [s for s in topology["strings"] if s["source_ref"]["unit_id"] == unit_id]
    modules = {key for key, item in topology["modules"].items() if item["source_ref"]["unit_id"] == unit_id}
    local_rows = [r for r in access_rows if r["source_ref"]["unit_id"] == unit_id]
    passages = {group: routes for group, routes in passages.items() if not modules.isdisjoint(group)}
    if (len(signals.get("wiring_frames", [])) != 1 or not grids or plan.pending
            or len(grids) != signals["access_headings"] or any(not g["totals"] for g in grids)
            or sum(g["slots"] for g in grids) != len(local_rows)
            or sum(g["modules"] for g in grids) != len(modules)
            or report["access_fields_unverified"] or report["access_conflicts"]
            or len(passages) != len(strings) or any(len(v) != 1 for v in passages.values())
            or Counter(m for s in strings for m in s["member_ids"]) != Counter(modules)):
        return
    frame, = signals["wiring_frames"]
    copies = signals.get("repeated_arrays", [])
    if (frame["component_like"] != len(modules) or frame["label_count"] != len(strings) - 1
            or len(modules) + sum(r["matched_modules"] for r in copies) != signals["module_like"]):
        return
    rows = {r["string_id"]: r for r in local_rows if r.get("string_id")}
    if len(rows) != len(strings) or len(rows) != sum(g["rows"] for g in grids):
        return
    if (any(r.get("string_id") in rows and r["source_ref"]["unit_id"] != unit_id for r in access_rows)
            or any(s["string_id"] in rows and s["source_ref"]["unit_id"] != unit_id for s in topology["strings"])):
        return
    named = {}
    for s in strings:
        status = outcomes[s["string_uid"]]
        if status["membership_reverse_status"] != "supported":
            return
        if s is target:
            continue
        code = s["string_id"]
        if (status["label_binding_status"] != "supported" or code not in rows or code in named
                or rows[code]["count"] != len(s["member_ids"]) or s.get("label_status") == "inferred"):
            return
        named[code] = s
    missing, = rows.keys() - named.keys()
    row = rows[missing]
    if row["count"] != len(target["member_ids"]) or not row.get("mppt_source_ref"):
        return
    # Extra printed identifiers, even on another layer, defeat the elimination argument.
    data = observed[unit_id]
    if (any(l["code"] == missing for original in observed.values() for l in original["labels"])
            or any(v["text"] == missing for key, obj in observed.items() if key != unit_id for v in obj.get("values", []))
            or [v["handle"] for v in data["values"] if v["text"] == missing] != row["label_source_ref"]["entity_handles"]):
        return
    peers = {code for code in named if rows[code]["inverter_id"] == row["inverter_id"]
             and rows[code]["mppt"] == row["mppt"]}
    if len(peers) < 2 or any(rows[c]["count"] != row["count"] or rows[c]["mppt_source_ref"] != row["mppt_source_ref"]
                            for c in peers):
        return
    local = passages[frozenset(target["member_ids"])][0]
    cable = local.get("cad_cable")
    if not cable:
        return
    cells = MultiPolygon([box(*r) for r in local["outlines"]])
    short = min(r[2] - r[0] for r in local["outlines"])
    short = min(short, min(r[3] - r[1] for r in local["outlines"]))
    axis = LineString(local["axis"])
    handles = set(cable["outlines"])
    for code, s in named.items():
        other = passages[frozenset(s["member_ids"])][0]
        adjacent = min(cells.distance(box(*r)) for r in other["outlines"])
        distance = axis.distance(LineString(other["axis"]))
        if code not in peers:
            if adjacent <= short or distance <= 2 * short:
                return
            continue
        neighbor = other.get("cad_cable")
        if (not neighbor or adjacent > short * .1 or distance > 1.5 * short
                or any(cable[k] != neighbor[k] for k in ("layer", "color"))):
            return
        handles.update(neighbor["outlines"])
    differences = [r for r in copies if handles.intersection(r.get("absent_wiring_handles", []))]
    if any(set(r["absent_wiring_handles"]) != handles for r in differences):
        return
    basis = (f'接线处无印刷编号。原接入表唯一未配对行 {missing} 有 {row["count"]} 块，'
             f'同一 {row["inverter_id"]}/{row["mppt"]} 单元格的 {", ".join(sorted(peers))} '
             '均为同色相邻走线，未发现竞争路径。')
    if differences:
        basis += f'电缆路径图副本与完整视图相差的 {len(handles)} 块恰好组成该组。'
    evidence = dict(method="cad_access_row", row_id=row["row_id"], cable=cable["handle"],
                    anchor_codes=sorted(peers), inverter=row["inverter_id"], mppt=row["mppt"],
                    difference_modules=len(handles) if differences else 0)
    return dict(string_uid=target["string_uid"], string_id=missing, count=row["count"], basis=basis,
                evidence=evidence, label_ref=row["label_source_ref"], mppt_ref=row["mppt_source_ref"],
                anchor_refs=[named[c]["source_ref"] for c in sorted(peers)])


def check_missing_label(plan, topology, observed, rows, report, outcomes, passages, issues):
    """The proposed number never participates in determining which row remains."""
    inferred = [s for s in topology["strings"] if (s.get("label_match_evidence") or {}).get("method") == "cad_access_row"]
    missing = [s for s in topology["strings"] if not s.get("label_text")]
    proof = None
    if len(inferred) + len(missing) == 1:
        target, = inferred + missing
        # An issue without an explicit independent source may affect the elimination.
        source = target["source_ref"]["source_id"]
        if all(ref.get("source_id") and ref["source_id"] != source for issue in issues
               for ref in [issue.get("source_ref") or {}, *issue.get("source_refs", [])]):
            proof = _unique_row(plan, topology, observed, rows, report, outcomes, passages, target)
    if proof and missing:
        report["cad_label_candidate"] = proof
    for s in inferred:
        if (proof and s["label_status"] == "inferred" and s["string_id"] == s["label_text"] == proof["string_id"]
                and s["source_ref"] == proof["label_ref"] and s["declared_module_count"] == proof["count"]
                and s["label_match_evidence"] == proof["evidence"] and s["label_evidence"] == proof["basis"]):
            outcomes[s["string_uid"]]["label_binding_status"] = "supported"
            report["cad_inferred_binding"] = proof
        else:
            issues.append(dict(type="original_label_review", reason="unverified_access_binding",
                               source_ref=s["source_ref"], string_id=s["string_id"],
                               description="未能独立重建接入表编号与无号物理走线之间的唯一对应。"))
