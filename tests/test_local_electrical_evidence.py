"""Local electrical edits keep unrelated partitions and require relevant views."""

from types import SimpleNamespace

import pytest

from pv_topology.tools.system_links import _route_anchor, apply_system_links, note_devices
from pv_topology.topology.corrections import apply_electrical, update_changes
from pv_topology.workflow.evidence import _validate_evidence


def _string_scene(specs):
    units = [dict(unit_id=key, source_ref=dict(source_id="main", page=page))
             for page, key in enumerate(("table", "wire"), 1)]
    plan = SimpleNamespace(changes=[], ledger=dict(
        units=units, decisions=dict(table=dict(roles=["notes"]), wire=dict(roles=["wiring"]))),
        pending=set())
    observed = dict(table=dict(inverter_totals=[]),
                    wire=dict(native_devices=[], connection_notes={}, labels=[]))
    modules, strings, links = {}, [], []
    for band, (inverter, printed, expected, string_count) in enumerate(specs):
        box = [1, band * 20, 20, band * 20 + 5]
        observed["table"]["inverter_totals"].append(
            dict(code=inverter, module_count=string_count * len(printed), bbox=box))
        observed["wire"]["native_devices"].append(dict(code=inverter, bbox=box))
        tracks = []
        for index in range(0, len(expected), 2):
            tracks.append(dict(code=f"MPPT{index // 2 + 1}", heading=box,
                               strings=expected[index:index + 2], bbox=box))
        observed["wire"]["connection_notes"][inverter] = tracks
        for local_index, code in enumerate(printed):
            observed["wire"]["labels"].append(dict(code=code, bbox=box))
            uid = len(strings)
            x, y = band * 1000 + local_index * 12, band * 100
            members = []
            for module_index in range(string_count):
                key = (uid, module_index)
                members.append(key)
                modules[key] = dict(source_ref=dict(
                    unit_id="wire", bbox=[x + module_index, y, x + module_index + 1, y + 1]))
            ref = dict(source_id="main", unit_id="wire", region_id="R1", page=2,
                       coordinate_frame="pdf_display_pt", bbox=[x, y, x + string_count, y + 1])
            string_id = f"{code}@{uid}"
            strings.append(dict(
                string_uid=uid, string_id=string_id, original_code=code, group_id=None,
                member_ids=members, module_count=string_count, declared_module_count=string_count,
                label_text=f"{code}({string_count})", membership_reverse_status="supported",
                source_ref=ref, evidence_status=dict(membership="confirmed")))
            links.append(dict(
                string_uid=uid, string_id=string_id, route_id=f"route-{uid}", region_id="R1",
                source_ref=ref, inverter_basis="inverter_unresolved", inverter_id=None, mppt=None,
                mppt_basis="access_assignment", terminal=None, inverter_status="unresolved"))
    work = dict(strings=strings, modules=modules, connection_observations=links,
                summary={}, unresolved=[])
    return plan, observed, work


def _partition_scene(edit_status=None):
    first = [f"S{i:02d}" for i in range(1, 17)]
    middle_expected = [f"S{i:02d}" for i in range(1, 16)]
    middle_printed = ["S01", "S02", "S03", "S04", "S07", "S07", "S08", "S08",
                      *[f"S{i:02d}" for i in range(9, 16)]]
    last = [f"S{i:02d}" for i in range(1, 17)]
    plan, observed, work = _string_scene(
        [("INV01", first, first, 4), ("INV02", middle_printed, middle_expected, 5),
         ("INV03", last, last, 6)])
    disputed = [uid for uid in range(16, 31)
                if work["strings"][uid]["original_code"] in ("S07", "S08")]
    if edit_status is not None:
        for offset, uid in enumerate(disputed, 5):
            row = work["connection_observations"][uid]
            mppt = f"MPPT{offset}"
            row.update(inverter_id="INV02", inverter_status=edit_status, inverter_basis="local evidence",
                       mppt=mppt, mppt_status=edit_status, mppt_basis="local evidence")
            work["strings"][uid]["evidence_status"].update(
                inverter_id=edit_status, mppt=edit_status)
            plan.changes.append(dict(
                type="electrical", region_id="R1", route_id=row["route_id"],
                inverter_id="INV02", mppt=mppt, status=edit_status, basis="local evidence"))
    return plan, observed, work, disputed


@pytest.mark.parametrize("edit_status", [None, "inferred", "confirmed"])
def test_local_electrical_edits_keep_independent_partition_assignments(edit_status):
    plan, observed, work, disputed = _partition_scene(edit_status)
    issues = []
    devices = list(note_devices(plan, observed, [], issues))
    result = apply_system_links(
        plan, work, dict(routes=[]), [], set(range(47)), issues, devices)
    rows = result["connection_observations"]

    assert len(rows) == 47
    untouched = [row for uid, row in enumerate(rows) if uid not in disputed]
    assert len(untouched) == 43
    assert all(row["inverter_status"] == "confirmed" and row["mppt_status"] == "confirmed"
               for row in untouched)
    assert all("partition" in row for row in untouched)
    if edit_status is None:
        assert all(rows[uid]["inverter_id"] is None and rows[uid]["mppt"] is None for uid in disputed)
    else:
        assert all(rows[uid]["inverter_id"] == "INV02" and rows[uid]["inverter_status"] == edit_status
                   and rows[uid]["mppt"] == f"MPPT{disputed.index(uid) + 5}"
                   and rows[uid]["mppt_status"] == edit_status for uid in disputed)


def _anchor_scene():
    plan, observed, work = _string_scene(
        [("INV01", ["S01", "S02"], ["S01", "S02"], 3),
         ("INV02", ["S01", "S02"], ["S01", "S02"], 3)])
    row = work["connection_observations"][0]
    row.update(inverter_id="INV02", inverter_status="confirmed", inverter_basis="manual")
    return plan, observed, work, row


def _record_view(plan, reference, *, overlay=False):
    plan.ledger.setdefault("views", []).append(dict(
        unit_id="wire", source_ref=reference, full=False, overlay=overlay))


def _reference(bbox):
    return dict(source_id="main", unit_id="wire", page=2,
                coordinate_frame="pdf_display_pt", bbox=bbox)


@pytest.mark.parametrize("source_refs, expected", [
    (None, None),
    ([], None),
    ([_reference([30, 30, 31, 31])], None),
    ([_reference([-1, -1, 1004, 102])], None),
    ([_reference([30, 30, 31, 31]), _reference([0, 0, 3, 1])], [0, 0, 3, 1]),
])
def test_route_anchor_uses_only_a_relevant_source_ref(source_refs, expected):
    plan, _, work, row = _anchor_scene()
    wrong = _reference([20, 20, 21, 21])
    target = _reference([0, 0, 3, 1])
    for reference in (wrong, target, _reference([30, 30, 31, 31]),
                      _reference([-1, -1, 1004, 102])):
        _record_view(plan, reference)
    change = dict(type="electrical", region_id="R1", route_id=row["route_id"],
                  inverter_id="INV02", status="confirmed", basis="manual", source_ref=wrong)
    if source_refs is not None:
        change["source_refs"] = source_refs
    plan.changes.append(change)
    anchor = _route_anchor(plan, row, work["strings"][row["string_uid"]], work["strings"])
    if expected is None:
        assert anchor is None
    else:
        assert anchor["source_ref"]["bbox"] == expected


def test_multi_source_route_anchor_propagates_only_with_a_covering_view():
    plan, observed, work, row = _anchor_scene()
    wrong = _reference([20, 20, 21, 21])
    target = _reference([0, 0, 3, 1])
    _record_view(plan, wrong)
    _record_view(plan, target)
    plan.changes.append(dict(
        type="electrical", region_id="R1", route_id=row["route_id"], inverter_id="INV02",
        status="confirmed", basis="manual", source_ref=wrong, source_refs=[wrong, target]))
    issues = []
    devices = list(note_devices(plan, observed, [], issues))
    result = apply_system_links(
        plan, work, dict(routes=[]), [], set(range(4)), issues, devices)
    assert [(item["inverter_id"], item["mppt"]) for item in result["connection_observations"]] == [
        ("INV02", "MPPT1"), ("INV02", "MPPT1"), ("INV01", "MPPT1"), ("INV01", "MPPT1")]

    plan.changes[-1]["source_refs"] = [wrong]
    plan.pending.clear()
    work2 = dict(work, strings=[dict(item) for item in work["strings"]],
                 connection_observations=[dict(item) for item in work["connection_observations"]],
                 summary={}, unresolved=[])
    issues = []
    devices = list(note_devices(plan, observed, [], issues))
    result = apply_system_links(
        plan, work2, dict(routes=[]), [], set(range(4)), issues, devices)
    assert [item["inverter_id"] for item in result["connection_observations"]] == ["INV02", None, None, None]


def test_partition_does_not_overwrite_an_unproven_local_electrical_edit():
    plan, observed, work, row0 = _anchor_scene()
    target = _reference([0, 0, 3, 1])
    _record_view(plan, target)
    plan.changes.append(dict(
        type="electrical", region_id="R1", route_id=row0["route_id"], inverter_id="INV02",
        status="confirmed", basis="manual", source_ref=target))
    row1 = work["connection_observations"][1]
    row1.update(inverter_id="INV99", inverter_status="inferred", inverter_basis="local evidence",
                mppt="MPPT9", mppt_status="inferred", mppt_basis="local evidence")
    plan.changes.append(dict(
        type="electrical", region_id="R1", route_id=row1["route_id"], inverter_id="INV99",
        mppt="MPPT9", status="inferred", basis="local evidence", source_ref=target))
    issues = []
    devices = list(note_devices(plan, observed, [], issues))
    result = apply_system_links(
        plan, work, dict(routes=[]), [], set(range(4)), issues, devices)
    rows = result["connection_observations"]
    assert (rows[0]["inverter_id"], rows[0]["mppt"], rows[0]["mppt_status"]) == (
        "INV02", "MPPT1", "confirmed")
    assert (rows[1]["inverter_id"], rows[1]["inverter_status"], rows[1]["mppt"],
            rows[1]["mppt_status"]) == ("INV99", "inferred", "MPPT9", "inferred")
    assert [(row["inverter_id"], row["mppt"]) for row in rows[2:]] == [
        ("INV01", "MPPT1"), ("INV01", "MPPT1")]


def test_route_anchor_accepts_source_refs_without_a_primary_reference():
    plan, _, work, row = _anchor_scene()
    target = _reference([0, 0, 3, 1])
    _record_view(plan, target)
    plan.changes.append(dict(
        type="electrical", region_id="R1", route_id=row["route_id"], inverter_id="INV02",
        status="confirmed", basis="manual", source_refs=[target]))
    anchor = _route_anchor(plan, row, work["strings"][row["string_uid"]], work["strings"])
    assert anchor["source_ref"] == target


def _view_ledger():
    def view(bbox, *, overlay=False):
        reference = _reference(bbox)
        return reference, dict(unit_id="wire", source_ref=reference, full=False, overlay=overlay)
    first, first_view = view([0, 0, 3, 1])
    second, second_view = view([5, 0, 8, 1])
    overlay, overlay_view = view([10, 10, 13, 11], overlay=True)
    ledger = dict(
        units=[dict(unit_id="wire", source_ref=dict(source_id="main", page=2))],
        views=[first_view, second_view, overlay_view])
    return ledger, first, second, overlay


def test_electrical_evidence_accepts_multiple_view_references():
    ledger, first, second, _ = _view_ledger()
    _validate_evidence(ledger, dict(type="electrical", source_ref=first,
                                    source_refs=[first, second]))
    _validate_evidence(ledger, dict(type="electrical", source_refs=[first, second]))


def test_electrical_batch_preserves_multiple_original_views_in_manifest():
    ledger, first, second, _ = _view_ledger()
    batch = dict(type="electrical", region_id="R1", rows=[dict(route_id="r", mppt="MPPT2")],
                 source_refs=[first, second], inverter_id="INV02", basis="线路及说明")
    changes = update_changes([], [batch], [], lambda item, issue: _validate_evidence(ledger, item, issue))
    manifest = {"labels": [dict(route_id="r", source_ref=dict(region_id="R1"))]}
    apply_electrical(manifest, changes)
    label, = manifest["labels"]
    assert (label["inverter_id"], label["mppt"]) == ("INV02", "MPPT2")
    assert label["source_refs"] == [first, second]


@pytest.mark.parametrize("source_refs, message", [
    ([], "non-empty list"),
    ("bad", "non-empty list"),
    ([None], r"source_refs\[0\].*non-overlay"),
])
def test_electrical_evidence_rejects_malformed_source_refs(source_refs, message):
    ledger, _, _, _ = _view_ledger()
    with pytest.raises(ValueError, match=message):
        _validate_evidence(ledger, dict(type="electrical", source_refs=source_refs))


def test_electrical_evidence_rejects_overlay_or_unviewed_source_refs():
    ledger, first, _, overlay = _view_ledger()
    unseen = _reference([20, 20, 23, 21])
    with pytest.raises(ValueError, match=r"source_refs\[1\].*non-overlay"):
        _validate_evidence(ledger, dict(type="electrical", source_refs=[first, overlay]))
    with pytest.raises(ValueError, match=r"source_refs\[1\].*non-overlay"):
        _validate_evidence(ledger, dict(type="electrical", source_refs=[first, unseen]))
    with pytest.raises(ValueError, match="electrical source_ref must match"):
        _validate_evidence(ledger, dict(type="electrical", source_ref=overlay, source_refs=[first]))
