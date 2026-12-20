"""Same-sheet string numbers require a complete spatial and electrical match."""

from types import SimpleNamespace

import pytest

from pv_topology.tools.system_links import apply_system_links, note_devices


def test_capacity_rows_require_aligned_units_and_both_power_checks():
    from pv_topology.extract.pdf.connection_notes import capacity_rows

    words = [dict(text=text, bbox_pt=[x, y*12, x+15, y*12+8]) for y, cells in enumerate((
        ["设备", "组件规格(Wp)", "数量", "直流(kW)", "逆变器(kW)", "容配比"],
        ["INV11", "600", "60", "36.0", "30", "1.2"],
        ["INV12", "600", "66", "39.6", "36", "1.1"],
        ["INV13", "600", "66", "36.0", "30", "1.2"],
        ["INV14", "600", "76", "45.6", "110", "1.189"],
    ), 1) for x, text in zip(range(10, 250, 40), cells)]
    rows = capacity_rows(words[::-1])
    assert [(a["code"], a["module_count"]) for a in rows] == [("INV11", 60), ("INV12", 66)]
    assert rows[0]["bbox"] == [10, 24, 225, 32]
    assert not capacity_rows(words[6:])


def scene(counts=(4, 6, 6)):
    units = [dict(unit_id=key, source_ref=dict(source_id="main", page=n))
             for n, key in enumerate(("table", "wire"), 1)]
    plan = SimpleNamespace(changes=[], ledger=dict(units=units, decisions=dict(
        table=dict(roles=["notes"]), wire=dict(roles=["wiring"]))), pending=set())
    data = dict(native_devices=[], connection_notes={}, labels=[])
    table = []
    modules, strings, links = {}, [], []
    for i, count in enumerate(counts):
        inv = f"INV{i+1:02}"
        bbox = [1, i*10, 20, i*10+5]
        table.append(dict(code=inv, module_count=count, bbox=bbox))
        data["native_devices"].append(dict(code=inv, bbox=bbox))
        data["connection_notes"][inv] = [dict(code=f"MPPT{i+1}", heading=bbox, strings=["S01", "S02"], bbox=bbox)]
        for j in range(2):
            sid, key = f"S0{j+1}", 2*i+j
            members = []
            for k in range(count//2):
                x, y = j*5+k, i*10
                members.append((key, k))
                modules[key, k] = dict(source_ref=dict(unit_id="wire", bbox=[x, y, x+1, y+1]))
            data["labels"].append(dict(code=sid, bbox=bbox))
            strings.append(dict(string_uid=key, string_id=f"{sid}@{key}", original_code=sid, group_id=None,
                                member_ids=members, module_count=len(members), declared_module_count=len(members),
                                label_text=sid, membership_reverse_status="supported", source_ref=dict(unit_id="wire"),
                                evidence_status=dict(membership="confirmed")))
            links.append(dict(string_uid=key, string_id=f"{sid}@{key}", route_id=key,
                              inverter_basis="inverter_unresolved", inverter_id=None, mppt=None,
                              mppt_basis="access_assignment", terminal=None, inverter_status="unresolved"))
    work = dict(strings=strings[::-1], modules=modules, connection_observations=links, summary={}, unresolved=[])
    return plan, dict(table=dict(inverter_totals=table), wire=data), work


def resolve(plan, observed, work):
    devices = list(note_devices(plan, observed, [], []))
    return apply_system_links(plan, work, dict(routes=[]), [], set(range(len(work["strings"]))), [], devices)


def test_only_invariant_partition_is_assigned_and_swappable_pairs_stay_local():
    plan, observed, work = scene()
    result = resolve(plan, observed, work)
    links = result["connection_observations"]
    assert [(r["inverter_id"], r["mppt"]) for r in links[:2]] == [("INV01", "MPPT1")]*2
    assert all(r["inverter_id"] is None and r["system_candidates"] == [
        ["INV02", "MPPT2"], ["INV03", "MPPT3"]] for r in links[2:])
    assert links[0]["partition"]["source_ref"]["bbox"] == [0, 0, 7, 1]
    assert links[2]["partition"]["source_ref"]["bbox"] == [0, 10, 8, 11]
    assert result["system_inverters"][0]["capacity"]["source_ref"]["unit_id"] == "table"
    assert not any(l["terminal"] for l in links)
    assert "partition" not in work["connection_observations"][0]


@pytest.mark.parametrize("failure", ["wrong_file", "pending", "duplicate", "wrong_sum", "unverified", "edited",
                                     "interleaved", "wrong_count", "wrong_page", "missing_code"])
def test_no_partition_from_invalid_or_incomplete_evidence(failure):
    plan, observed, work = scene((4, 6))
    table = observed["table"]["inverter_totals"]
    if failure == "wrong_file":
        plan.ledger["units"][0]["source_ref"]["source_id"] = "other"
    elif failure == "pending":
        plan.pending.add("table")
    elif failure == "duplicate":
        table.append(dict(table[0], module_count=6))
    elif failure == "wrong_sum":
        table[0]["module_count"] = 2
    elif failure == "unverified":
        work["strings"][0]["membership_reverse_status"] = "insufficient"
    elif failure == "edited":
        work["connection_observations"][0].update(inverter_id="INV99", inverter_basis="explicit")
    elif failure == "interleaved":
        for module in work["modules"].values():
            module["source_ref"]["bbox"] = [0, 0, 1, 1]
    elif failure == "wrong_count":
        work["strings"][0]["declared_module_count"] = 7
    elif failure == "wrong_page":
        work["modules"][0, 0]["source_ref"]["unit_id"] = "other"
    elif failure == "missing_code":
        observed["wire"]["labels"][0]["code"] = "S03"
    rows = resolve(plan, observed, work)["connection_observations"]
    assert all("partition" not in row and row["inverter_id"] in (None, "INV99") for row in rows)
    assert rows[0]["inverter_id"] == ("INV99" if failure == "edited" else None)


def test_alternative_complete_cuts_leave_both_assignments_open():
    plan, observed, work = scene((4, 6))
    # A B / B A can be split into rows or columns, both meeting the same 4/6 totals.
    for (key, k), module in work["modules"].items():
        x, y = [(0, 0), (10, 0), (10, 10), (0, 10)][key]
        module["source_ref"]["bbox"] = [x+k, y, x+k+1, y+1]
    # Both B paths must have the same size for these cuts to agree on the totals.
    by_uid = {s["string_uid"]: s for s in work["strings"]}
    moved = by_uid[3]["member_ids"].pop()
    by_uid[2]["member_ids"].append(moved)
    work["modules"][moved]["source_ref"]["bbox"] = [13, 10, 14, 11]
    for i, n in [(2, 4), (3, 2)]:
        by_uid[i].update(module_count=n, declared_module_count=n)
    rows = resolve(plan, observed, work)["connection_observations"]
    assert all("partition" not in row and len(row["system_candidates"]) == 2 for row in rows)


def test_only_resolved_duplicate_route_leaves_review():
    plan, observed, work = scene()
    work["unresolved"] = [dict(reason="duplicate_label", string_id=s["string_id"], route_id=s["string_uid"])
                          for s in work["strings"]]
    work["unresolved"].append(dict(reason="original_path_review", string_id="S01@0", route_id=0))
    result = resolve(plan, observed, work)
    assert [i["route_id"] for i in result["unresolved"]] == [5, 4, 3, 2, 0]
    assert len(work["unresolved"]) == 7


def test_review_locates_the_swappable_zone_and_keeps_mppts_paired():
    from pv_topology.topology.checks import _connection_electrical_issues

    result = resolve(*scene())
    row = result["connection_observations"][2]
    issues = _connection_electrical_issues(dict(row, mppt_status="unresolved", terminal_status="unresolved"))
    assert [i["type"] for i in issues] == ["missing_inverter", "missing_mppt", "missing_terminal"]
    for i in issues[:2]:
        assert row["partition"]["source_ref"] in i["source_refs"]
        assert len(i["source_refs"]) == 4
        assert "INV02/MPPT2" in i["description"] and "INV03/MPPT3" in i["description"]
    assert "source_refs" not in issues[-1]


def test_diagonal_separation_uses_modules_instead_of_the_string_bounding_box():
    plan, observed, work = scene((4, 6))
    # Two interlocking L-shaped regions overlap on X and Y, with a clear diagonal gap.
    for key, points in enumerate([
        [(0, 3), (3, 0)], [(0, 6), (6, 0)], [(4, 5), (5, 5), (6, 5)], [(7, 2), (7, 3), (7, 4)]
    ]):
        for k, (x, y) in enumerate(points):
            work["modules"][key, k]["source_ref"]["bbox"] = [x, y, x+1, y+1]
    rows = resolve(plan, observed, work)["connection_observations"]
    assert [r["inverter_id"] for r in rows] == ["INV01", "INV01", "INV02", "INV02"]
    observed["table"]["inverter_totals"][0]["module_count"] = 5
    observed["table"]["inverter_totals"][1]["module_count"] = 5
    assert all(r["inverter_id"] is None for r in resolve(plan, observed, work)["connection_observations"])


def conflict_scene():
    plan, observed, work = scene((4, 6, 8))
    # One repeated S01 replaces S02 in the middle zone. Its S03 is unaffected.
    data = observed["wire"]
    data["connection_notes"]["INV02"][0]["strings"].append("S03")
    data["labels"][3]["code"] = "S01"
    data["labels"].append(dict(code="S03", bbox=[1, 14, 2, 15]))
    by_uid = {s["string_uid"]: s for s in work["strings"]}
    by_uid[3].update(original_code="S01", label_text="S01", string_id="S01@3")
    work["connection_observations"][3]["string_id"] = "S01@3"
    members = []
    for key in (2, 3):
        members.append(by_uid[key]["member_ids"].pop())
        by_uid[key].update(module_count=2, declared_module_count=2)
    work["strings"].append(dict(by_uid[2], string_uid=6, string_id="S03@6", original_code="S03",
                                label_text="S03", member_ids=members))
    work["connection_observations"].append(dict(work["connection_observations"][2], string_uid=6,
                                                string_id="S03@6", route_id=6))
    for s in work["strings"]:
        s["source_ref"]["bbox"] = work["modules"][s["member_ids"][0]]["source_ref"]["bbox"]
    return plan, observed, work


def test_local_conflict_keeps_clean_zones_and_uncontested_paths():
    plan, observed, work = conflict_scene()
    issues = []
    devices = list(note_devices(plan, observed, [], issues))
    result = apply_system_links(plan, work, dict(routes=[]), [], set(range(7)), issues, devices)
    rows = result["connection_observations"]
    assert [r["inverter_id"] for r in rows] == ["INV01", "INV01", None, None, "INV03", "INV03", "INV02"]
    assert rows[6]["mppt"] == "MPPT2"
    assert all(rows[i]["mppt"] is None and "system_candidates" not in rows[i] for i in (2, 3))
    issue, = issues
    assert issue["inverter_id"] == "INV02"
    assert set(issue["string_ids"]) == {"S01@2", "S01@3"}
    assert issue["extra_on_plan"] == {"S01": 1} and issue["extra_in_notes"] == {"S02": 1}
    assert all(10 <= ref["bbox"][1] < 20 for ref in issue["source_refs"])


@pytest.mark.parametrize("failure", ["two_zones", "unverified", "counts", "bad_total", "no_table"])
def test_conflict_requires_a_unique_local_explanation(failure):
    plan, observed, work = conflict_scene()
    labels = observed["wire"]["labels"]
    if failure == "two_zones":
        labels[1]["code"] = "S01"
        work["strings"][-2].update(original_code="S01", label_text="S01")
    if failure == "counts":
        labels[3]["code"] = "S03"
    if failure == "bad_total":
        observed["table"]["inverter_totals"][0]["module_count"] = 3
    if failure == "no_table":
        observed["table"]["inverter_totals"] = []
    issues = []
    devices = list(note_devices(plan, observed, [], issues))
    verified = set(range(7)) - ({3} if failure == "unverified" else set())
    result = apply_system_links(plan, work, dict(routes=[]), [], verified, issues, devices)
    assert all(r["inverter_id"] is None and "partition" not in r for r in result["connection_observations"])
    assert issues[0]["string_ids"] == []


def test_system_string_length_separates_two_clean_peers_only_when_unique():
    plan, observed, work = scene((6, 6))
    # One region is 3+3, the other 4+2. The same S01 has different lengths.
    by_uid = {s["string_uid"]: s for s in work["strings"]}
    by_uid[2]["member_ids"].append(by_uid[3]["member_ids"].pop())
    for key, n in [(2, 4), (3, 2)]:
        by_uid[key].update(module_count=n, declared_module_count=n)
    devices = list(note_devices(plan, observed, [], []))
    anchor = dict(code="S01", module_count=4, inverter_id="INV02", source_ref=dict(unit_id="sys"))
    devices[1]["string_anchor"] = anchor

    def links():
        return apply_system_links(plan, work, dict(routes=[]), [], set(range(4)), [], devices)["connection_observations"]

    rows = links()
    assert [s["inverter_id"] for s in rows] == ["INV01", "INV01", "INV02", "INV02"]
    assert all(s["partition"]["system_anchors"] == [anchor] for s in rows)
    devices[0]["string_anchor"] = dict(anchor, inverter_id="INV01")
    assert all(s["inverter_id"] is None for s in links())
    del devices[0]["string_anchor"]
    anchor["module_count"] = 5
    assert all(s["inverter_id"] is None for s in links())


def test_unverified_path_in_peer_region_never_receives_assignment():
    plan, observed, work = conflict_scene()
    work["strings"][0]["membership_reverse_status"] = "insufficient"
    issues = []
    devices = list(note_devices(plan, observed, [], issues))
    rows = apply_system_links(plan, work, dict(routes=[]), [], set(range(7)), issues, devices)["connection_observations"]
    assert [r["inverter_id"] for r in rows] == ["INV01", "INV01", None, None, "INV03", None, "INV02"]
    assert rows[5]["mppt"] is None


def anchor_route(plan, work, key, inv):
    row = work["connection_observations"][key]
    for path in work["strings"]:
        i = path["string_uid"]
        path["source_ref"].update(source_id="main", page=2, coordinate_frame="pdf_display_pt",
                                  bbox=[i%2*5, i//2*10, i%2*5+1, i//2*10+1])
    row.update(region_id="R1", inverter_id=inv, inverter_status="confirmed", inverter_basis="原图引线",
               source_ref=next(s["source_ref"] for s in work["strings"] if s["string_uid"] == key))
    ref = dict(row["source_ref"])
    plan.ledger.setdefault("views", []).append(dict(unit_id="wire", source_ref=ref, overlay=False))
    plan.changes.append(dict(type="electrical", region_id="R1", route_id=key, inverter_id=inv,
                             source_ref=ref, basis="原图引线"))


@pytest.mark.parametrize("key", [0, 1, 2, 3])
def test_single_verified_route_selects_the_whole_permutation(key):
    plan, observed, work = scene((6, 6))
    anchor_route(plan, work, key, "INV02")
    rows = resolve(plan, observed, work)["connection_observations"]
    expected = [("INV02", "MPPT2")]*2 + [("INV01", "MPPT1")]*2
    assert [(r["inverter_id"], r["mppt"]) for r in rows] == (expected if key < 2 else expected[::-1])
    assert rows[key]["inverter_basis"] == "原图引线"
    assert all(r["partition"]["route_anchors"][0]["route_id"] == key for r in rows)
    assert all("system_candidates" not in r for r in rows)
    assert sum(r["inverter_id"] is not None for r in work["connection_observations"]) == 1


@pytest.mark.parametrize("failure", ["other_zone", "same_zone", "wrong_device", "inferred", "not_viewed", "overlay",
                                     "both_labels", "wrong_unit", "wrong_route", "wrong_area", "insufficient", "system"])
def test_unsafe_route_never_propagates(failure):
    plan, observed, work = scene((6, 6))
    anchor_route(plan, work, 0, "INV99" if failure == "wrong_device" else "INV02")
    change = plan.changes[0]
    if failure == "other_zone":
        anchor_route(plan, work, 3, "INV02")
    elif failure == "same_zone":
        anchor_route(plan, work, 1, "INV01")
    elif failure == "inferred":
        work["connection_observations"][0]["inverter_status"] = "inferred"
    elif failure == "not_viewed":
        plan.ledger["views"].clear()
    elif failure == "overlay":
        plan.ledger["views"][0]["overlay"] = True
    elif failure == "both_labels":
        change["source_ref"]["bbox"] = [-1, -1, 8, 15]
    elif failure == "wrong_unit":
        change["source_ref"]["unit_id"] = "table"
    elif failure == "wrong_route":
        change["route_id"] = 1
    elif failure == "wrong_area":
        change["source_ref"]["bbox"] = [0, 10, 1, 11]
    elif failure == "insufficient":
        work["strings"][-1]["membership_reverse_status"] = "insufficient"
    devices = list(note_devices(plan, observed, [], []))
    if failure == "system":
        devices[1]["string_anchor"] = dict(code="S01", module_count=4, inverter_id="INV02", source_ref={})
    issues = []
    result = apply_system_links(plan, work, dict(routes=[]), [], set(range(4)), issues, devices)
    assert [(r["inverter_id"], r["mppt"]) for r in result["connection_observations"]] == [
        (r["inverter_id"], None) for r in work["connection_observations"]]
    if failure in ("same_zone", "other_zone", "system"):
        assert any(i.get("reason") == "inverter_partition_conflict" for i in issues)


def test_peer_review_has_two_whole_zone_choices_and_one_group():
    from pv_topology.topology.checks import _connection_electrical_issues
    from pv_topology.workflow.review import build_review_groups

    plan, observed, work = scene((6, 6))
    rows = resolve(plan, observed, work)["connection_observations"]
    issues = []
    for row in rows:
        item = _connection_electrical_issues(dict(row, mppt_status="unresolved", terminal_status="unresolved"))[0]
        issues.append(dict(item, issue_id=str(row["route_id"]), status="open", can_defer=True))
    group, = build_review_groups(dict(issues=issues))["groups"]
    assert group["issue_count"] == 4
    choice = group["inverter_choices"]
    assert choice["orders"] == [["INV01", "INV02"], ["INV02", "INV01"]]
    assert [z["string_ids"] for z in choice["zones"]] == [["S01@0", "S02@1"], ["S01@2", "S02@3"]]
    work["strings"].reverse()
    observed["wire"]["native_devices"].reverse()
    again = resolve(plan, observed, work)["connection_observations"]
    assert again == rows


def test_device_partition_uses_membership_independently_of_order():
    plan, observed, work = scene((4, 6))
    for row in work["strings"]:
        row["reverse_status"] = "insufficient"
    rows = resolve(plan, observed, work)["connection_observations"]
    assert [r["inverter_id"] for r in rows] == ["INV01", "INV01", "INV02", "INV02"]
    work["strings"][0].update(reverse_status="supported", membership_reverse_status="ambiguous")
    assert not any(r["inverter_id"] for r in resolve(plan, observed, work)["connection_observations"])
