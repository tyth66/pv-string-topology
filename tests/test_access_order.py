from copy import deepcopy

from pv_topology.contracts.access_order import access_inverters, connection_orders
from pv_topology.contracts.drawing import uid
from pv_topology.contracts.snapshot import StationSnapshot
from pv_topology.contracts.station import compile_station
from pv_topology.contracts.station_merge import merge_station_snapshots


def _pdf_ref(y, x=20, width=10, height=8):
    return {
        "source_id": "main",
        "unit_id": "P1",
        "page": 1,
        "coordinate_frame": "pdf_display_pt",
        "bbox": [x, y, x + width, y + height],
    }


def _compiled_snapshot(
    name,
    strings,
    *,
    access_rows=(),
    terminals=(),
    inverter_groups=None,
    device_inventory=(),
    preview=False,
):
    scope = {
        "units": [{
            "unit_id": "P1",
            "source_ref": {"source_id": "main", "page": 1},
            "signals": {"bounds": [0, 0, 240, 200]},
        }],
        "decisions": {"P1": {"decision": "extract", "reason": "test access drawing"}},
    }
    modules = {}
    work_strings = []
    connections = []
    labels = []
    groups = inverter_groups if inverter_groups is not None else [
        {"group_id": "G1", "inverter_id": "INV1", "source_ref": _pdf_ref(2)}
    ]
    for index, item in enumerate(strings):
        string_id = item["string_id"]
        module_id = f"module-{string_id}"
        ref = item.get("source_ref") or _pdf_ref(30 + index * 20)
        modules[module_id] = {
            "module_uid": uid("module", name, module_id),
            "source_ref": ref,
            "source_refs": [ref],
            "polygon": [[20 + index * 25, 20], [28 + index * 25, 20],
                        [28 + index * 25, 28], [20 + index * 25, 28]],
        }
        string_uid = uid("string", name, string_id)
        work_strings.append({
            "string_id": string_id,
            "string_uid": string_uid,
            "original_code": item["original_code"],
            "label_text": item["original_code"],
            "status": "traced",
            "member_ids": [module_id],
            "ordered_module_ids": [module_id],
            "edges": [],
            "source_ref": ref,
            "source_refs": [ref],
            "region_id": "P1-R1",
        })
        claims = [{"row_id": item["row_id"]}] if item.get("row_id") else []
        labels.append({
            "string_id": string_id,
            "group_id": item.get("group_id", "G1"),
            "label_text": item["original_code"],
            "expected_count": 1,
            "status": "confirmed",
            "evidence": "原图组串标注",
            "source_ref": ref,
            "electrical_assignment": {
                "status": "confirmed",
                "mppt": item.get("mppt", "MPPT1"),
                "terminal": item.get("terminal", "1"),
                "claims": claims,
            },
        })
        connections.append({
            "string_id": string_id,
            "string_uid": string_uid,
            "inverter_id": "INV1",
            "mppt": item.get("mppt", "MPPT1"),
            "terminal": item.get("terminal", "1"),
            "inverter_status": "confirmed",
            "mppt_status": "confirmed",
            "terminal_status": "confirmed",
            "source_ref": ref,
            "source_refs": [ref],
        })
    manifest = {
        "labels": labels,
        "access_rows": list(access_rows),
        "source": {
            "inverter_groups": deepcopy(groups),
            "device_inventory": list(device_inventory),
            "mppt_inventory": [],
            "terminal_inventory": list(terminals),
            "access_tables": [],
        },
    }
    work = {
        "modules": modules,
        "strings": work_strings,
        "connection_observations": connections,
        "cad_grids": [],
        "system_inverters": [],
    }
    sha = "a" * 64
    data = {
        "input_hashes": {"main": sha},
        "issues": {"open": 0, "issues": []},
        "status": "completed",
        "scope": scope,
        "manifest": manifest,
        "topology": work,
        "settings": {},
        "provenance": {},
        "result": {},
    }
    inputs = {
        "project": name,
        "files": {"main.pdf": {
            "object_key": f"objects/{name}.pdf",
            "filename": "main.pdf",
            "content_type": "application/pdf",
            "size": 10,
            "sha256": sha,
        }},
    }
    return compile_station(f"job-{name}", data, inputs, preview=preview)


def _sequence_row(row_id, seq, *, code=None, inverter_id="INV1", mppt=None,
                  terminal=None, reserved=False, blank=False, block_ref=None):
    ref = _pdf_ref(20 + seq * 12)
    row = {
        "row_id": row_id,
        "group_id": "G1",
        "inverter_id": inverter_id,
        "mppt": mppt,
        "terminal": terminal,
        "string_id": code,
        "seq": seq,
        "source_ref": ref,
        "block_source_ref": block_ref or _pdf_ref(5, x=10, width=40, height=120),
        "row_source_ref": ref,
        "sequence_source_ref": _pdf_ref(20 + seq * 12, x=10, width=5),
    }
    if reserved:
        row["reserved"] = True
    if blank:
        row["blank"] = True
    return row


def _terminal(code, y, usage, *, mppt="MPPT1"):
    row = {
        "inverter_id": "INV1",
        "mppt": mppt,
        "terminal": code,
        "source_ref": _pdf_ref(y),
        "usage_status": usage,
    }
    if usage == "unused":
        row.update(usage_source_ref=_pdf_ref(y, x=40), usage_marker="/")
    return row


def _confirm_all(registrations):
    return [{
        **row,
        "judgment": "matched",
        "status": "confirmed",
        "evidence_class": "direct",
        "basis": {"title": [], "number": row["evidence_uids"], "geometry": []},
        "reason": "两册原图对象一致。",
    } for row in registrations]


def _merged_pair(left, right):
    pending = merge_station_snapshots("station", "site", [("left", left), ("right", right)])
    registrations = _confirm_all(pending.topology["cross_file_registrations"])
    return merge_station_snapshots(
        "station", "site", [("left", left), ("right", right)], registrations=registrations,
    )


def test_cad_sequence_order_uses_physical_rows_not_labels_or_list_order():
    strings = [
        {"string_id": "alpha", "original_code": "S03", "terminal": "1", "row_id": "row-1"},
        {"string_id": "beta", "original_code": "S03", "terminal": "2", "row_id": "row-3"},
        {"string_id": "gamma", "original_code": "S02", "terminal": "3", "row_id": "row-5"},
    ]
    rows = [
        _sequence_row("row-3", 3, code="S03", mppt="MPPT1", terminal="2"),
        _sequence_row("row-5", 5, code="S02", mppt="MPPT1", terminal="3"),
        _sequence_row("row-1", 1, code="S03", mppt="MPPT1", terminal="1"),
        _sequence_row("row-4", 4, blank=True),
        _sequence_row("row-2", 2, reserved=True),
    ]

    snapshot = _compiled_snapshot("cad", strings, access_rows=rows, preview=True)
    alpha, beta = uid("string", "cad", "alpha"), uid("string", "cad", "beta")
    inverter_uid = snapshot.topology["inverters"][0]["uid"]
    strings_by_uid = {row["uid"]: row for row in snapshot.topology["strings"]}

    assert strings_by_uid[alpha]["code"] != strings_by_uid[beta]["code"]
    assert connection_orders(snapshot) == {alpha: 1, beta: 2}
    assert access_inverters(snapshot) == {inverter_uid}


def test_pdf_terminal_geometry_orders_used_terminals_and_skips_explicit_unused():
    strings = [
        {"string_id": "first", "original_code": "S99", "terminal": "2"},
        {"string_id": "second", "original_code": "S01", "terminal": "7"},
    ]
    terminals = [
        _terminal("7", 70, "used"),
        _terminal("3", 40, "unused"),
        _terminal("2", 15, "used"),
    ]

    snapshot = _compiled_snapshot("pdf", strings, terminals=terminals)
    by_code = {row["original_code"]: row["uid"] for row in snapshot.topology["strings"]}

    assert connection_orders(snapshot) == {by_code["S99"]: 1, by_code["S01"]: 2}
    assert access_inverters(snapshot) == {snapshot.topology["inverters"][0]["uid"]}


def test_pdf_terminal_numbers_order_used_positions_when_display_rows_differ():
    strings = [
        {"string_id": "s1", "original_code": "S01", "terminal": "PV01"},
        {"string_id": "s2", "original_code": "S02", "terminal": "PV02"},
        {"string_id": "s3", "original_code": "S03", "terminal": "PV05", "mppt": "MPPT2"},
        {"string_id": "s4", "original_code": "S04", "terminal": "PV03", "mppt": "MPPT3"},
    ]
    terminals = [
        _terminal("PV01", 15, "used", mppt="MPPT1"),
        _terminal("PV02", 30, "used", mppt="MPPT1"),
        _terminal("PV05", 45, "used", mppt="MPPT2"),
        _terminal("PV03", 60, "used", mppt="MPPT3"),
        _terminal("PV04", 75, "unused", mppt="MPPT3"),
    ]

    snapshot = _compiled_snapshot("pdf-terminal-order", strings, terminals=terminals)
    by_code = {row["original_code"]: row["uid"] for row in snapshot.topology["strings"]}

    assert connection_orders(snapshot) == {
        by_code["S01"]: 1,
        by_code["S02"]: 2,
        by_code["S04"]: 3,
        by_code["S03"]: 4,
    }


def test_raster_terminal_missed_by_ocr_does_not_shift_subsequent_positions():
    strings = [
        {"string_id": "known", "original_code": "S99", "terminal": "PV01"},
        {"string_id": "after_gap", "original_code": "S01", "terminal": "PV03"},
    ]
    terminals = [_terminal("PV01", 15, "used"), _terminal("PV03", 70, "used")]
    for row in terminals:
        row["source_ref"]["raster_xref"] = 10
    snapshot = _compiled_snapshot("raster-gap", strings, terminals=terminals, preview=True)
    assert connection_orders(snapshot) == {uid("string", "raster-gap", "known"): 1}
    spare = _terminal("PV02", 30, "unused")
    spare["source_ref"]["raster_xref"] = 10
    snapshot = _compiled_snapshot("raster-gap", strings, terminals=terminals + [spare], preview=True)
    assert connection_orders(snapshot)[uid("string", "raster-gap", "after_gap")] == 2
    occupied = _terminal("PV02", 30, "used")
    occupied["source_ref"]["raster_xref"] = 10
    snapshot = _compiled_snapshot("raster-gap", strings, terminals=terminals + [occupied], preview=True)
    assert connection_orders(snapshot) == {uid("string", "raster-gap", "known"): 1}
    occupied.update(usage_source_ref=_pdf_ref(30, x=40), usage_marker="INV1 ZC08")
    snapshot = _compiled_snapshot("raster-gap", strings, terminals=terminals + [occupied], preview=True)
    assert connection_orders(snapshot) == {
        uid("string", "raster-gap", "known"): 1,
        uid("string", "raster-gap", "after_gap"): 3,
    }


def test_zero_padded_pdf_terminal_grid_missing_slot_keeps_later_order_unknown():
    strings = [
        {"string_id": "known", "original_code": "S99", "terminal": "PV01"},
        {"string_id": "after_gap", "original_code": "S01", "terminal": "PV03"},
    ]
    terminals = [_terminal("PV01", 15, "used"), _terminal("PV03", 70, "used")]

    snapshot = _compiled_snapshot("pdf-padded-gap", strings, terminals=terminals, preview=True)

    assert connection_orders(snapshot) == {}


def test_pdf_unknown_terminal_usage_stops_later_positions():
    strings = [
        {"string_id": "known", "original_code": "S99", "terminal": "2"},
        {"string_id": "after_gap", "original_code": "S01", "terminal": "7"},
    ]
    terminals = [
        _terminal("2", 15, "used"),
        _terminal("3", 40, "unknown"),
        _terminal("7", 70, "used"),
    ]

    snapshot = _compiled_snapshot("pdf-gap", strings, terminals=terminals, preview=True)
    by_code = {row["original_code"]: row["uid"] for row in snapshot.topology["strings"]}

    assert connection_orders(snapshot) == {by_code["S99"]: 1}
    assert access_inverters(snapshot) == {snapshot.topology["inverters"][0]["uid"]}


def test_legacy_snapshot_without_verified_access_evidence_stays_unknown():
    snapshot = StationSnapshot(
        topology={
            "strings": [{"uid": "string-a", "original_code": "01"}],
            "inverters": [{"uid": "inverter-a", "original_code": "INV1"}],
            "relations": {"string_connections": [{
                "string_uid": "string-a",
                "inverter": {"status": "confirmed", "target_uid": "inverter-a"},
                "connection_order": 1,
            }]},
        },
        evidence={"evidence": []},
        issues={"issues": []},
        report={"status": "completed"},
    )

    assert connection_orders(snapshot) == {}
    assert access_inverters(snapshot) == set()


def test_cross_booklet_merge_preserves_agreed_orders_and_access_presence():
    cad_strings = [{"string_id": "left", "original_code": "S01", "terminal": "1", "row_id": "r1"}]
    cad = _compiled_snapshot(
        "cad", cad_strings,
        access_rows=[_sequence_row("r1", 1, code="S01", mppt="MPPT1", terminal="1")],
    )
    pdf_strings = [{"string_id": "right", "original_code": "S01", "terminal": "2"}]
    pdf = _compiled_snapshot("pdf", pdf_strings, terminals=[_terminal("2", 15, "used")])

    merged = _merged_pair(cad, pdf)

    assert len(merged.topology["strings"]) == 1
    assert connection_orders(merged) == {merged.topology["strings"][0]["uid"]: 1}
    assert access_inverters(merged) == {merged.topology["inverters"][0]["uid"]}


def test_cross_booklet_conflicting_orders_become_unknown_and_record_conflict():
    left_strings = [{"string_id": "left", "original_code": "S01", "terminal": "1", "row_id": "r1"}]
    left = _compiled_snapshot(
        "left", left_strings,
        access_rows=[_sequence_row("r1", 1, code="S01", mppt="MPPT1", terminal="1")],
    )
    right_strings = [
        {"string_id": "first", "original_code": "S00", "terminal": "1"},
        {"string_id": "right", "original_code": "S01", "terminal": "2"},
    ]
    right = _compiled_snapshot(
        "right", right_strings,
        terminals=[
            _terminal("2", 50, "used"),
            _terminal("1", 10, "used"),
        ],
    )

    merged = _merged_pair(left, right)

    merged_by_code = {row["original_code"]: row["uid"] for row in merged.topology["strings"]}
    assert connection_orders(merged) == {merged_by_code["S00"]: 1}
    assert merged_by_code["S01"] not in connection_orders(merged)
    assert any(
        issue["type"] == "cross_file_relation_conflict" and issue["field"] == "connection_order"
        for issue in merged.issues["issues"]
    )


def test_cross_booklet_access_marker_survives_incomplete_table():
    incomplete_strings = [{"string_id": "left", "original_code": "S01", "terminal": "1", "row_id": "r2"}]
    incomplete = _compiled_snapshot(
        "incomplete", incomplete_strings,
        access_rows=[
            _sequence_row("r1", 1, blank=True),
            _sequence_row("r2", 2, code="S01", mppt="MPPT1", terminal="1"),
        ],
    )
    layout_strings = [{"string_id": "right", "original_code": "S01", "terminal": "7"}]
    layout = _compiled_snapshot(
        "layout", layout_strings,
        device_inventory=[
            {"kind": "inverter", "key": "inv", "original_code": "INV1", "source_ref": _pdf_ref(2)},
            {"kind": "mppt", "key": "mppt", "parent_key": "inv", "original_code": "MPPT1",
             "source_ref": _pdf_ref(4)},
            {"kind": "terminal", "key": "term", "parent_key": "mppt", "original_code": "7",
             "usage_status": "used", "source_ref": _pdf_ref(6)},
        ],
        inverter_groups=[],
    )

    assert access_inverters(layout) == set()
    merged = _merged_pair(incomplete, layout)

    assert connection_orders(merged) == {}
    assert access_inverters(merged) == {merged.topology["inverters"][0]["uid"]}
