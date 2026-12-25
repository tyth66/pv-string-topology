"""Independent geometry constraints for repeated details and cross-sheet links."""
from copy import deepcopy
import json

import pymupdf

from pv_topology.engineering import occurrences, wiring
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from test_engineering_verification import candidate, PDF, rows


def _repeat(marker):
    with pymupdf.open(stream=PDF) as pdf:
        if marker:
            pdf[0].insert_text((181, 198), "DETAIL:A")
        pdf.fullcopy_page(0)
        context = DrawingInventory.from_bytes(pdf.tobytes())
    doc = candidate()
    doc["inventory_id"] = context.inventory_id
    doc["evidence"].append(dict(id="repeat", unit_id="U3", bbox=context.units()["U3"]["bbox"],
                                observation="局部对照，标注与两条路径逐一核查"))
    doc["survey"].append(dict(unit_id="U3", roles=["wiring"], decision="extract",
                              refs=["repeat"], basis="逐串对照"))
    for string in doc["objects"]:
        if string["kind"] == "string":
            string["refs"].append("repeat")
    return context, doc


def test_equal_geometry_does_not_establish_a_common_roof():
    context, doc = _repeat(False)
    report = validate(json.dumps(doc), context=context)
    conflicts = [i for i in report.issues if i["code"] == "SERIES_OWNER_UNRESOLVED"]
    assert len(conflicts) == 2
    assert {c["unit_id"] for c in conflicts[0]["competitors"]} == {"U1", "U3"}


def test_detail_pair_and_neighbour_preserve_members_but_not_unclaimed_neighbours():
    context, doc = _repeat(True)
    report = validate(json.dumps(doc), context=context)
    assert not report.blocking
    assert report.requirements["confirmed"] == 16
    next(o for o in doc["objects"] if o["id"] == "S08")["refs"].remove("repeat")
    assert "MISSING_SOURCE_STRING" in validate(json.dumps(doc), context=context).blocking


def test_neighbour_and_route_bend_must_use_the_same_transform():
    with pymupdf.open(stream=PDF) as pdf:
        primary = wiring.observe(pdf[0])
    enlarged = deepcopy(primary)
    for r in enlarged:
        r.panels = [tuple(2*x+30 for x in rect) for rect in r.panels]
        r.polyline = [(2*x+30, 2*y+30) for x, y in r.polyline]
    assert occurrences.duplicate_routes(enlarged, primary)
    enlarged[0].polyline.insert(1, (370, 900))
    assert not occurrences.duplicate_routes(enlarged, primary)
    enlarged[0].polyline.pop(1)
    enlarged[1].panels = [tuple(x+30 for x in rect) for rect in enlarged[1].panels]
    assert not occurrences.duplicate_routes(enlarged, primary)


def test_cross_sheet_join_requires_matching_unique_native_endpoints():
    with pymupdf.open(stream=PDF) as pdf:
        first, last = wiring.observe(pdf[0])
    last.code = first.code
    selected = [("U2", last), ("U1", first)]
    routes = dict(U1=[first], U2=[last])
    words = dict(U1=[dict(text="TO:W9", bbox_pt=[70, 140, 80, 150])],
                 U2=[dict(text="FROM:W9", bbox_pt=[334, 240, 348, 249])])
    assert occurrences.continuation(selected, routes, words) == selected[::-1]
    words["U2"][0]["text"] = "FROM:W7"
    assert occurrences.continuation(selected, routes, words) is None
    words["U2"][0]["text"] = "FROM:W9"
    routes["U2"].append(deepcopy(last))
    assert occurrences.continuation(selected, routes, words) is None


def test_unresolved_cannot_borrow_incompatible_evidence_or_another_series():
    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    row = rows(doc, "series")[0]
    row["order"].update(value=None, status="unresolved")
    row["edges"] = []
    doc["gaps"] = [dict(target=row["id"], field="order", refs=["E-T1"], candidates=["m01", "m06"],
                        attempts=["检查两端"], reason="没有唯一方向")]
    assert "GAP_SOURCE_MISMATCH" in validate(json.dumps(doc), context=context).blocking
    doc["gaps"][0].update(refs=["E-R07"], candidates=["m07"])
    assert "INVALID_GAP_CANDIDATE" in validate(json.dumps(doc), context=context).blocking


def test_aligned_details_require_noncollinear_anchors_unique_rows_and_complete_shape():
    with pymupdf.open(stream=PDF) as pdf:
        source = wiring.observe(pdf[0])[0]
    wires = {}
    for label, dx, dy in [("A", 0, 0), ("B", 400, 0), ("C", 0, 200), ("D", 400, 200)]:
        route = deepcopy(source)
        route.code = label
        route.panels = [(x+dx, y+dy, r+dx, b+dy) for x, y, r, b in route.panels]
        route.polyline = [(x+dx, y+dy) for x, y in route.polyline]
        wires[label] = [("U1", route), ("U3", deepcopy(route))]
    rows = {name: [1] for name in wires}
    assert occurrences.aligned_details(wires, rows) == set(wires)
    wires["D"][1][1].polyline.insert(1, (20, 50))
    assert occurrences.aligned_details(wires, rows) == {"A", "B", "C"}
    rows["A"].append(2)
    assert not occurrences.aligned_details(wires, rows)
    rows["A"].pop()
    wires["C"] = deepcopy(wires["A"])
    assert not occurrences.aligned_details(wires, rows)


def test_access_order_requires_the_complete_chain_of_original_pages():
    from test_p3_access import _draw_section

    with pymupdf.open(stream=PDF) as pdf:
        pdf.delete_page(1)
        for i, code in enumerate(("08", "07")):
            page = pdf.new_page(width=300, height=150)
            _draw_section(page, 0, 15, "INV3", [
                dict(mppt=f"MPPT{2*i+1}", terminal=str(2*i+1), string=code, count=6),
                dict(mppt=f"MPPT{2*i+2}", terminal=str(2*i+2), string="/", count=None)
            ], continuation=bool(i))
        context = DrawingInventory.from_bytes(pdf.tobytes())
    doc = candidate()
    doc["inventory_id"] = context.inventory_id
    doc["survey"].append(dict(doc["survey"][1], unit_id="U3", refs=["E-T2"]))
    doc["evidence"].append(dict(observation="INV3 续表端子三、四", unit_id="U3", id="E-T2", bbox=[0, 0, 300, 150]))
    for obj in doc["objects"]:
        if obj["id"] == "MPPT2":
            obj["original_code"] = "MPPT3"
        elif obj["id"] == "T2":
            obj["original_code"] = "3"
    for row in rows(doc, "string_connections"):
        if row["subject"] == "S07":
            for name in ("inverter", "terminal", "mppt", "connection_order"):
                row[name]["refs"] = ["E-T2"]
    report = validate(json.dumps(doc), context=context)
    assert report.verification, report.issues
    for row in rows(doc, "string_connections"):
        assert report.verification[row["id"]]["connection_order"] == "insufficient"
        row["connection_order"]["refs"] = ["E-T1", "E-T2"]
    report = validate(json.dumps(doc), context=context)
    assert not report.blocking
    assert report.requirements["confirmed"] == 16
