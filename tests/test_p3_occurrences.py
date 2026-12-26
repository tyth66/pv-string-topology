"""Independent geometry constraints for repeated details and cross-sheet links."""
from copy import deepcopy
import json
from types import SimpleNamespace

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


def test_aligned_views_map_detail_routes_to_overview_module_outlines():
    from types import SimpleNamespace
    from pv_topology.workflow.fact_verification import _panel_ids

    def route(x, y, scale=1.0, offset=(0.0, 0.0), code="A"):
        ox, oy = offset
        panels = [
            (ox + scale*x, oy + scale*y,
             ox + scale*(x + 10), oy + scale*(y + 10)),
            (ox + scale*(x + 14), oy + scale*y,
             ox + scale*(x + 24), oy + scale*(y + 10)),
        ]
        return SimpleNamespace(
            code=code,
            panels=panels,
            directed=False,
            evidence={},
            polyline=[
                (ox + scale*(x - 1), oy + scale*(y + 5)),
                (ox + scale*(x + 25), oy + scale*(y + 5)),
            ],
        )

    anchors = {"A": (0.0, 0.0), "B": (40.0, 0.0), "C": (0.0, 30.0)}
    wires = {
        code: [("U1", route(x, y, code=code)),
               ("U3", route(x, y, scale=2.0, offset=(100.0, 200.0), code=code))]
        for code, (x, y) in anchors.items()
    }
    cells = {code: [1] for code in wires}
    aligned, transforms = occurrences.aligned_views(wires, cells)

    assert aligned == set(wires)
    assert transforms["U1", "U3"] == (2.0, (100.0, 200.0))
    assert transforms["U3", "U1"] == (0.5, (-50.0, -100.0))

    objects = {
        "M1": {"kind": "module", "refs": ["E1"], "polygon": [[0, 0], [10, 0], [10, 10], [0, 10]]},
        "M2": {"kind": "module", "refs": ["E2"], "polygon": [[14, 0], [24, 0], [24, 10], [14, 10]]},
    }
    evidence = {"E1": {"unit_id": "U1"}, "E2": {"unit_id": "U1"}}
    detail = route(0.0, 0.0, scale=2.0, offset=(100.0, 200.0), code="D")
    match, module_units = _panel_ids(objects, evidence, transforms)
    assert module_units == {"U1"}
    assert match("U3", detail) == ["M1", "M2"]

    detail.panels[0] = (104.0, 204.0, 124.0, 224.0)
    assert match("U3", detail) == [None, None]


def test_same_view_geometry_accepts_reversible_transform_and_rejects_shape_change():
    left = SimpleNamespace(
        panels=[(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)],
        polyline=[(-2.0, 5.0), (32.0, 5.0)],
    )
    right = SimpleNamespace(
        panels=[(100.0, 200.0, 120.0, 220.0), (140.0, 200.0, 160.0, 220.0)],
        polyline=[(164.0, 210.0), (96.0, 210.0)],
    )

    assert occurrences.same_view_geometry(left, right, (2.0, (100.0, 200.0)))
    assert occurrences.same_view_geometry(right, left, (0.5, (-50.0, -100.0)))
    assert occurrences.same_view_route(
        left, SimpleNamespace(panels=left.panels, polyline=list(reversed(left.polyline))),
    )

    right.panels[1] = (140.0, 200.0, 166.0, 220.0)
    assert not occurrences.same_view_geometry(left, right, (2.0, (100.0, 200.0)))
    right.panels[1] = (140.0, 200.0, 160.0, 220.0)
    right.polyline = [(164.0, 210.0), (96.0, 210.0), (96.0, 230.0)]
    assert not occurrences.same_view_geometry(left, right, (2.0, (100.0, 200.0)))


def test_route_fragment_of_requires_panel_subset_and_contained_path():
    container = SimpleNamespace(
        panels=[(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0), (40.0, 0.0, 50.0, 10.0)],
        polyline=[(-2.0, 5.0), (52.0, 5.0)],
    )
    fragment = SimpleNamespace(
        panels=container.panels[:2],
        polyline=[(-2.0, 5.0), (32.0, 5.0)],
    )

    assert occurrences.route_fragment_of(fragment, container)
    fragment.polyline = [(-2.0, 5.0), (32.0, 5.0), (32.0, 20.0)]
    assert not occurrences.route_fragment_of(fragment, container)
    assert not occurrences.route_fragment_of(container, container)


def test_cross_view_series_candidates_require_corroboration_and_keep_competitors():
    from pv_topology.workflow.fact_verification import _ambiguous_competitors, _series_candidates

    def route(panels, polyline):
        return SimpleNamespace(code="S1", panels=panels, polyline=polyline, directed=False, evidence={})

    left = route(
        [(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0), (40.0, 0.0, 50.0, 10.0)],
        [(-2.0, 5.0), (52.0, 5.0)],
    )
    right = route(
        [(100.0, 200.0, 120.0, 220.0), (140.0, 200.0, 160.0, 220.0),
         (180.0, 200.0, 200.0, 220.0)],
        [(96.0, 210.0), (204.0, 210.0)],
    )
    fragment = route(left.panels[:2], [(-2.0, 5.0), (32.0, 5.0)])
    competitor = route(
        [(0.0, 20.0, 10.0, 30.0), (20.0, 20.0, 30.0, 30.0)],
        [(-2.0, 25.0), (32.0, 25.0)],
    )
    transforms = {
        ("U1", "U3"): (2.0, (100.0, 200.0)),
        ("U3", "U1"): (0.5, (-50.0, -100.0)),
    }
    ambiguous = [("U1", left), ("U3", right), ("U1", fragment), ("U1", competitor)]

    candidates = _series_candidates([], ambiguous, transforms)
    assert candidates == [("U1", left), ("U3", right)]
    assert _ambiguous_competitors(ambiguous, candidates, transforms) == [("U1", competitor)]
    assert _series_candidates([], [("U1", left)], transforms) == []
    assert _ambiguous_competitors([("U1", left)], [], transforms) == [("U1", left)]


def test_ambiguous_index_assigns_unique_strong_label_only_with_cross_view_shape():
    from pv_topology.workflow.fact_verification import _ambiguous_index

    def route(code, panels, polyline, candidates=()):
        return SimpleNamespace(
            code=code,
            panels=panels,
            polyline=polyline,
            directed=False,
            evidence={},
            details={"label_candidates": list(candidates)},
        )

    candidates = [
        {"code": "A", "evidence": ["terminal_endpoint"]},
        {"code": "B", "evidence": ["fold_enclosure", "centered_axis_span"]},
    ]
    unique_a = route("A", [(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)],
                     [(-2.0, 5.0), (32.0, 5.0)])
    multi_left = route(
        None,
        [(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0), (40.0, 0.0, 50.0, 10.0)],
        [(-2.0, 5.0), (52.0, 5.0)],
        candidates,
    )
    multi_right = route(
        None,
        [(100.0, 200.0, 120.0, 220.0), (140.0, 200.0, 160.0, 220.0),
         (180.0, 200.0, 200.0, 220.0)],
        [(96.0, 210.0), (204.0, 210.0)],
        candidates,
    )
    transforms = {
        ("U1", "U3"): (2.0, (100.0, 200.0)),
        ("U3", "U1"): (0.5, (-50.0, -100.0)),
    }

    index = _ambiguous_index({"U1": [unique_a, multi_left], "U3": [multi_right]}, {}, transforms)
    assert index["A"] == [("U1", unique_a)]
    assert index["B"] == [("U1", multi_left), ("U3", multi_right)]
    assert "B" not in _ambiguous_index({"U1": [multi_left]}, {}, transforms)

    other_left = route(
        None,
        [(0.0, 20.0, 10.0, 30.0), (20.0, 20.0, 30.0, 30.0), (40.0, 20.0, 50.0, 30.0)],
        [(-2.0, 25.0), (52.0, 25.0)],
        candidates,
    )
    other_right = route(
        None,
        [(100.0, 240.0, 120.0, 260.0), (140.0, 240.0, 160.0, 260.0),
         (180.0, 240.0, 200.0, 260.0)],
        [(96.0, 250.0), (204.0, 250.0)],
        candidates,
    )
    conflict = _ambiguous_index(
        {"U1": [multi_left, other_left], "U3": [multi_right, other_right]}, {}, transforms,
    )
    assert "B" not in conflict


def test_verify_series_keeps_cross_view_geometry_and_label_text():
    from pv_topology.workflow.fact_validation import ValidationReport
    from pv_topology.workflow.fact_verification import Observations, _panel_ids, _verify_series

    left = wiring.UnresolvedRoute(
        reason="ambiguous_label",
        bbox=(-2.0, 0.0, 32.0, 10.0),
        panels=[(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)],
        seqnos=[1],
        code="S1",
        polylines=[[(-2.0, 5.0), (32.0, 5.0)]],
        details={"label_candidates": [{"text": "S1-01-MTTP1-2"}]},
    )
    right = wiring.UnresolvedRoute(
        reason="ambiguous_label",
        bbox=(96.0, 200.0, 164.0, 220.0),
        panels=[(100.0, 200.0, 120.0, 220.0), (140.0, 200.0, 160.0, 220.0)],
        seqnos=[1],
        code="S1",
        polylines=[[(96.0, 210.0), (164.0, 210.0)]],
        details={"label_candidates": [{"text": "S1-01-MTTP1-2"}]},
    )
    objects = {
        "M1": {"id": "M1", "kind": "module", "refs": ["E1"],
               "polygon": [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]},
        "M2": {"id": "M2", "kind": "module", "refs": ["E1"],
               "polygon": [[20.0, 0.0], [30.0, 0.0], [30.0, 10.0], [20.0, 10.0]]},
        "S1": {"id": "S1", "kind": "string", "refs": ["E1", "E2"], "original_code": "S1-01"},
    }
    evidence = {
        "E1": {"id": "E1", "unit_id": "U1", "bbox": [-2.0, 0.0, 32.0, 10.0]},
        "E2": {"id": "E2", "unit_id": "U3", "bbox": [96.0, 200.0, 164.0, 220.0]},
    }
    transforms = {
        ("U1", "U3"): (2.0, (100.0, 200.0)),
        ("U3", "U1"): (0.5, (-50.0, -100.0)),
    }
    match, module_units = _panel_ids(objects, evidence, transforms)
    row = {
        "id": "R1",
        "subject": "S1",
        "membership": {"value": ["M1", "M2"], "refs": ["E1"]},
        "order": {"value": None, "refs": []},
        "edges": [],
    }
    report = ValidationReport(None, "inventory")
    checks = {"membership": "not_checked", "order": "unresolved"}
    sources = Observations(ambiguous={"U1": [left], "U3": [right]})

    _verify_series(
        row, objects["S1"], objects, evidence, [("U1", left), ("U3", right)],
        match, report, checks, sources, set(), module_units, transforms,
    )

    assert checks["membership"] == "supported"
    assert not report.blocking
    diagnostic = report.diagnostics["series_geometry"]["R1"]
    assert [part["unit_id"] for part in diagnostic["parts"]] == ["U1"]
    assert [part["unit_id"] for part in diagnostic["corroborating"]] == ["U3"]
    assert diagnostic["parts"][0]["label_texts"] == ["S1-01-MTTP1-2"]
    assert diagnostic["corroborating"][0]["label_texts"] == ["S1-01-MTTP1-2"]
    assert diagnostic["corroborating"][0]["panels"] == right.panels
    assert diagnostic["corroborating"][0]["polyline"] == [[96.0, 210.0], [164.0, 210.0]]


def test_verify_series_does_not_store_diagnostics_for_clean_supported_route():
    from pv_topology.workflow.fact_validation import ValidationReport
    from pv_topology.workflow.fact_verification import Observations, _panel_ids, _verify_series

    route = wiring.Route(
        code="S1",
        bbox=(-2.0, 0.0, 32.0, 10.0),
        panels=[(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)],
        directed=False,
        seqnos=[1],
        polyline=[(-2.0, 5.0), (32.0, 5.0)],
        evidence={"label_text": "S1-01-MTTP1-2"},
    )
    objects = {
        "M1": {"id": "M1", "kind": "module", "refs": ["E1"],
               "polygon": [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]},
        "M2": {"id": "M2", "kind": "module", "refs": ["E1"],
               "polygon": [[20.0, 0.0], [30.0, 0.0], [30.0, 10.0], [20.0, 10.0]]},
        "S1": {"id": "S1", "kind": "string", "refs": ["E1"], "original_code": "S1-01"},
    }
    evidence = {"E1": {"id": "E1", "unit_id": "U1", "bbox": [-2.0, 0.0, 32.0, 10.0]}}
    match, module_units = _panel_ids(objects, evidence)
    row = {
        "id": "R1",
        "subject": "S1",
        "membership": {"value": ["M1", "M2"], "refs": ["E1"]},
        "order": {"value": None, "refs": []},
        "edges": [],
    }
    report = ValidationReport(None, "inventory")
    checks = {"membership": "not_checked", "order": "unresolved"}

    _verify_series(
        row, objects["S1"], objects, evidence, [("U1", route)],
        match, report, checks, Observations(routes={"U1": [route]}), set(), module_units,
    )

    assert checks["membership"] == "supported"
    assert "series_geometry" not in report.diagnostics


def test_verify_series_keeps_same_source_ambiguous_view_as_corroboration():
    from pv_topology.workflow.fact_validation import ValidationReport
    from pv_topology.workflow.fact_verification import Observations, _panel_ids, _verify_series

    left = wiring.Route(
        code="S1",
        bbox=(-2.0, 0.0, 32.0, 10.0),
        panels=[(0.0, 0.0, 10.0, 10.0), (20.0, 0.0, 30.0, 10.0)],
        directed=False,
        seqnos=[1],
        polyline=[(-2.0, 5.0), (32.0, 5.0)],
        evidence={"label_text": "S1-01-MTTP1-2"},
    )
    right = wiring.UnresolvedRoute(
        reason="ambiguous_label",
        bbox=(96.0, 200.0, 164.0, 220.0),
        panels=[(100.0, 200.0, 120.0, 220.0), (140.0, 200.0, 160.0, 220.0)],
        seqnos=[1],
        code="S1",
        polylines=[[(96.0, 210.0), (164.0, 210.0)]],
        details={"label_candidates": [{"text": "S1-01-MTTP1-2"}]},
    )
    objects = {
        "M1": {"id": "M1", "kind": "module", "refs": ["E1"],
               "polygon": [[0.0, 0.0], [10.0, 0.0], [10.0, 10.0], [0.0, 10.0]]},
        "M2": {"id": "M2", "kind": "module", "refs": ["E1"],
               "polygon": [[20.0, 0.0], [30.0, 0.0], [30.0, 10.0], [20.0, 10.0]]},
        "S1": {"id": "S1", "kind": "string", "refs": ["E1", "E2"], "original_code": "S1-01"},
    }
    evidence = {
        "E1": {"id": "E1", "unit_id": "U1", "bbox": [-2.0, 0.0, 32.0, 10.0]},
        "E2": {"id": "E2", "unit_id": "U3", "bbox": [96.0, 200.0, 164.0, 220.0]},
    }
    transforms = {
        ("U1", "U3"): (2.0, (100.0, 200.0)),
        ("U3", "U1"): (0.5, (-50.0, -100.0)),
    }
    match, module_units = _panel_ids(objects, evidence, transforms)
    row = {
        "id": "R1",
        "subject": "S1",
        "membership": {"value": ["M1", "M2"], "refs": ["E1"]},
        "order": {"value": None, "refs": []},
        "edges": [],
    }
    report = ValidationReport(None, "inventory")
    checks = {"membership": "not_checked", "order": "unresolved"}
    sources = Observations(routes={"U1": [left]}, ambiguous={"U3": [right]})

    _verify_series(
        row, objects["S1"], objects, evidence, [("U1", left)],
        match, report, checks, sources, set(), module_units, transforms, [("U3", right)],
    )

    assert checks["membership"] == "supported"
    diagnostic = report.diagnostics["series_geometry"]["R1"]
    assert [part["unit_id"] for part in diagnostic["parts"]] == ["U1"]
    assert [part["unit_id"] for part in diagnostic["corroborating"]] == ["U3"]
    assert diagnostic["corroborating"][0]["label_texts"] == ["S1-01-MTTP1-2"]
    assert diagnostic["corroborating"][0]["panels"] == right.panels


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
