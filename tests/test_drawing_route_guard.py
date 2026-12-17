import json
from copy import deepcopy
from types import SimpleNamespace

import pytest

pytest.importorskip("pydantic")
pymupdf = pytest.importorskip("pymupdf")

from mcp.server.mcpserver.exceptions import ToolError

from pv_agent.delivery import _check_corrections, inspect_delivery
from pv_topology import tools
from pv_topology.interfaces import mcp_server
from pv_topology.topology import corrections
from pv_topology.topology.compile import compile_manifest
from pv_topology.workflow import pipeline


def _reference(bbox, seqnos, **extra):
    return {
        "source_id": "main",
        "unit_id": "P1",
        "region_id": "P1-R1",
        "page": 1,
        "coordinate_frame": "pdf_display_pt",
        "bbox": bbox,
        "seqnos": seqnos,
        **extra,
    }


def _geometry_manifest():
    polygons = {
        "M1": [[0, 0], [10, 0], [10, 10], [0, 10]],
        "M2": [[30, 0], [40, 0], [40, 10], [30, 10]],
        "M3": [[0, 20], [10, 20], [10, 30], [0, 30]],
        "M4": [[30, 20], [40, 20], [40, 30], [30, 30]],
    }
    boxes = {key: [min(x for x, _ in poly), min(y for _, y in poly),
                   max(x for x, _ in poly), max(y for _, y in poly)]
             for key, poly in polygons.items()}
    return {
        "source": {"source_id": "main", "unit_id": "P1", "region_id": "P1-R1",
                   "page": 1, "coordinate_frame": "drawing_xy"},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": key, "polygon": poly, "source_ref": _reference(boxes[key], [index])}
            for index, (key, poly) in enumerate(polygons.items(), 1)]},
        "labels": [],
        "routes": [
            {"string_id": "Q1-01", "route_id": "R1", "status": "traced",
             "direction_basis": "canonical", "ordered_module_ids": ["M1", "M2"],
             "source_polyline_xy": [[-5, 5], [45, 5]],
             "source_ref": _reference([-5, 5, 45, 5], [10])},
            {"string_id": "Q1-02", "route_id": "R2", "status": "traced",
             "direction_basis": "canonical", "ordered_module_ids": ["M3", "M4"],
             "source_polyline_xy": [[-5, 25], [45, 25]],
             "source_ref": _reference([-5, 25, 45, 25], [20])},
        ],
        "unresolved": [],
    }


def _route_change(route_id, members, **extra):
    return {"type": "route", "region_id": "P1-R1", "route_id": route_id,
            "ordered_module_ids": list(members), "basis": "table count suggests a regroup", **extra}


def _line_manifest():
    polygons = {
        "M1": [[0, 0], [10, 0], [10, 10], [0, 10]],
        "M2": [[30, 0], [40, 0], [40, 10], [30, 10]],
        "M3": [[60, 0], [70, 0], [70, 10], [60, 10]],
        "M4": [[90, 0], [100, 0], [100, 10], [90, 10]],
    }
    boxes = {key: [min(x for x, _ in poly), min(y for _, y in poly),
                   max(x for x, _ in poly), max(y for _, y in poly)]
             for key, poly in polygons.items()}
    return {
        "source": {"source_id": "main", "unit_id": "P1", "region_id": "P1-R1",
                   "page": 1, "coordinate_frame": "drawing_xy"},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": key, "polygon": poly, "source_ref": _reference(boxes[key], [index])}
            for index, (key, poly) in enumerate(polygons.items(), 1)]},
        "labels": [{
            "string_id": "Q1-01", "group_id": "Q1", "route_id": "R1", "expected_count": 4,
            "label_text": "Q1-01(4)", "evidence": "Read original label Q1-01",
            "source_ref": _reference([95, 15, 105, 25], [99, 100]),
            "inverter_id": "INV-A", "inverter_status": "confirmed", "inverter_basis": "Visible inverter",
            "mppt": "MPPT1", "mppt_status": "confirmed", "mppt_basis": "Visible MPPT",
            "terminal": "PV1", "terminal_status": "confirmed", "terminal_basis": "Visible terminal",
        }],
        "routes": [{
            "string_id": "Q1-01", "route_id": "R1", "status": "traced",
            "direction_basis": "canonical", "ordered_module_ids": ["M1", "M2", "M3", "M4"],
            "source_polyline_xy": [[-5, 5], [105, 5]],
            "source_ref": _reference([-5, 0, 110, 10], [10]),
            "source_line_handle": "W1",
        }],
        "unresolved": [],
    }


def test_cross_string_move_rejected_with_direct_source_locations():
    manifest = _geometry_manifest()
    before = deepcopy(manifest)
    changes = [
        _route_change("R1", ["M1", "M2", "M3"]),
        _route_change("R2", ["M4"]),
    ]

    with pytest.raises(ValueError, match=r"^drawing_route_conflict: ") as caught:
        corrections.apply_geometry([manifest], changes)

    detail = json.loads(str(caught.value).split(": ", 1)[1])
    assert (detail["original_route_id"], detail["revised_route_id"], detail["module_id"]) == (
        "R2", "R1", "M3")
    assert detail["module_source_ref"] == _reference([0, 20, 10, 30], [3])
    assert detail["original_route_source_ref"] == _reference([-5, 25, 45, 25], [20])
    assert detail["revised_route_source_ref"] == _reference([-5, 5, 45, 5], [10])
    assert "cross" in detail["reason"]
    assert manifest == before


def test_unknown_or_expired_route_keeps_stale_feedback():
    manifest = _geometry_manifest()
    before = deepcopy(manifest)
    changes = [
        _route_change("expired-route", ["M1", "M2"]),
        {**_route_change("R1", ["M1", "M2"]), "region_id": "expired-region"},
        _route_change("R1", ["M1", "M2", "expired-module"]),
    ]

    problems = corrections.apply_geometry([manifest], changes)

    assert [item["type"] for item in problems] == ["stale_correction"] * 3
    assert [item["route_id"] for item in problems] == ["expired-route", "R1", "R1"]
    assert manifest == before


def test_membership_preserving_changes_do_not_rebuild_geometry(monkeypatch):
    manifest = _geometry_manifest()
    calls = []
    for name in ("_native_line", "_module_polygon", "_interior_crossing"):
        monkeypatch.setattr(corrections, name,
                            lambda *args, _name=name, **kwargs: calls.append(_name))

    changes = [
        _route_change("R1", ["M2", "M1"], direction_basis="verified_polarity",
                      source_ref={"source_id": "main", "page": 1, "region_id": "P1-R1"}),
        {"type": "route", "region_id": "P1-R1", "route_id": "R2",
         "member_ids": ["M3", "M4"], "basis": "Checked membership only"},
        {"type": "electrical", "region_id": "P1-R1", "route_id": "R1",
         "mppt": "MPPT1", "basis": "visible device label"},
        {"type": "label", "region_id": "P1-R1", "route_id": "R1", "string_id": "Q1-01",
         "bbox": [1, 1, 2, 2]},
    ]

    assert corrections.apply_geometry([manifest], changes) == []
    assert calls == []
    assert manifest["routes"][0]["ordered_module_ids"] == ["M2", "M1"]
    assert manifest["routes"][0]["direction_basis"] == "verified_polarity"
    assert manifest["routes"][1]["status"] == "membership_only"


def test_guard_allows_crossing_paths_ambiguity_and_unmeasurable_sources():
    def target_crosses(manifest):
        manifest["routes"][0]["source_polyline_xy"] = [[-5, 5], [45, 5], [45, 25], [-5, 25]]

    def owner_ambiguous(manifest):
        manifest["routes"][1]["ambiguous_crossings"] = [{"module_id": "M3"}]

    def target_ambiguous(manifest):
        manifest["routes"][0]["ambiguous_crossings"] = [{"module_id": "M1"}]

    def owner_without_vector(manifest):
        manifest["routes"][1].pop("source_polyline_xy")

    def target_without_vector(manifest):
        manifest["routes"][0].pop("source_polyline_xy")

    def cross_page_owner(manifest):
        manifest["routes"][1]["source_ref"]["page"] = 2

    def raster_frame(manifest):
        manifest["source"]["coordinate_frame"] = "pdf_display_pt"

    def boundary_graze(manifest):
        manifest["routes"][1]["source_polyline_xy"] = [[-5, 20], [45, 20]]

    def missing_polygon(manifest):
        manifest["inventory"]["modules"][2].pop("polygon")

    def unclaimed_member(manifest):
        manifest["routes"][1]["ordered_module_ids"] = ["M4"]

    cases = [
        ("target crosses component", target_crosses),
        ("owner ambiguous", owner_ambiguous),
        ("target ambiguous", target_ambiguous),
        ("owner without vector", owner_without_vector),
        ("target without vector", target_without_vector),
        ("owner on another page", cross_page_owner),
        ("raster frame", raster_frame),
        ("boundary graze", boundary_graze),
        ("missing component polygon", missing_polygon),
        ("member had no original owner", unclaimed_member),
    ]
    for name, mutate in cases:
        manifest = _geometry_manifest()
        mutate(manifest)
        try:
            problems = corrections.apply_geometry([manifest], [_route_change("R1", ["M1", "M2", "M3"])])
        except ValueError as error:
            pytest.fail(f"{name}: {error}")
        assert problems == [], name
        assert manifest["routes"][0]["ordered_module_ids"] == ["M1", "M2", "M3"], name


def test_order_conflict_reports_native_order_and_loads_target_line_once(monkeypatch):
    manifest = _line_manifest()
    before = deepcopy(manifest)
    calls = []
    original = corrections._native_line
    monkeypatch.setattr(corrections, "_native_line",
                        lambda current, route: (calls.append(route["route_id"]),
                                                original(current, route))[1])

    with pytest.raises(ValueError, match=r"^drawing_route_conflict: ") as caught:
        corrections.apply_geometry([manifest], [_route_change("R1", ["M1", "M3", "M2", "M4"])])

    detail = json.loads(str(caught.value).split(": ", 1)[1])
    assert calls == ["R1"]
    assert (detail["original_route_id"], detail["revised_route_id"]) == ("R1", "R1")
    assert detail["source_ordered_module_ids"] == ["M1", "M2", "M3", "M4"]
    assert detail["submitted_ordered_module_ids"] == ["M1", "M3", "M2", "M4"]
    assert detail["route_source_ref"] == _reference([-5, 0, 110, 10], [10])
    assert [ref["module_id"] for ref in detail["module_source_refs"]] == ["M1", "M2", "M3", "M4"]
    assert detail["module_source_refs"][0] == {"module_id": "M1", **_reference([0, 0, 10, 10], [1])}
    assert detail["source_line_handle"] == "W1"
    assert "order" in detail["description"]
    assert manifest == before


def test_order_guard_uses_geometry_and_skips_unchanged_or_reversed_routes(monkeypatch):
    manifest = _line_manifest()
    manifest["routes"][0]["ordered_module_ids"] = ["M1", "M3", "M2", "M4"]
    assert corrections.apply_geometry([manifest], [_route_change("R1", ["M1", "M2", "M3", "M4"])]) == []
    assert manifest["routes"][0]["ordered_module_ids"] == ["M1", "M2", "M3", "M4"]

    calls = []
    for name in ("_native_line", "_module_polygon", "_interior_passages", "_ordered_crossings"):
        monkeypatch.setattr(corrections, name, lambda *args, _name=name, **kwargs: calls.append(_name))
    manifest = _line_manifest()
    assert corrections.apply_geometry([manifest], [
        _route_change("R1", ["M1", "M2", "M3", "M4"]),
        _route_change("R1", ["M4", "M3", "M2", "M1"]),
    ]) == []
    assert manifest["routes"][0]["ordered_module_ids"] == ["M4", "M3", "M2", "M1"]
    assert calls == []


def test_order_guard_isolates_scope_frames_and_ambiguous_geometry():
    def membership_only(manifest):
        route = manifest["routes"][0]
        route["status"] = "membership_only"
        route["member_ids"] = route.pop("ordered_module_ids")

    def ambiguous_crossings(manifest):
        manifest["routes"][0]["ambiguous_crossings"] = [{"module_id": "M1"}]

    def cross_page_module(manifest):
        manifest["inventory"]["modules"][2]["source_ref"]["page"] = 2

    def cross_source_module(manifest):
        manifest["inventory"]["modules"][2]["source_ref"]["source_id"] = "other"

    def mismatch_module_frame(manifest):
        manifest["inventory"]["modules"][2]["source_ref"]["coordinate_frame"] = "drawing_xy"

    def mismatch_route_source(manifest):
        manifest["routes"][0]["source_ref"]["source_id"] = "other"

    def non_drawing_source(manifest):
        manifest["source"]["coordinate_frame"] = "pdf_display_pt"

    def missing_ref_frame(manifest):
        manifest["routes"][0]["source_ref"].pop("coordinate_frame")

    def missing_polyline(manifest):
        manifest["routes"][0].pop("source_polyline_xy")

    def self_intersecting_polyline(manifest):
        manifest["routes"][0]["source_polyline_xy"] = [[-5, 0], [105, 10], [105, 0], [-5, 10]]

    def ring_polyline(manifest):
        manifest["routes"][0]["source_polyline_xy"] = [[-5, 0], [105, 0], [105, 10], [-5, 10], [-5, 0]]

    def boundary_only_path(manifest):
        manifest["routes"][0]["source_polyline_xy"] = [[-5, 20], [105, 20]]

    def missing_polygon(manifest):
        manifest["inventory"]["modules"][2].pop("polygon")

    def nonfinite_polygon(manifest):
        manifest["inventory"]["modules"][2]["polygon"][0][0] = float("nan")

    def two_passage_module(manifest):
        manifest["inventory"]["modules"][0]["polygon"] = [
            [0, 0], [12, 0], [12, 10], [7, 10], [7, 3], [5, 3], [5, 10], [0, 10]]

    def overlapping_modules(manifest):
        manifest["inventory"]["modules"][2]["polygon"] = deepcopy(
            manifest["inventory"]["modules"][0]["polygon"])

    cases = [
        ("membership-only source", membership_only),
        ("ambiguous crossings", ambiguous_crossings),
        ("cross-page module", cross_page_module),
        ("cross-source module", cross_source_module),
        ("module frame mismatch", mismatch_module_frame),
        ("route source mismatch", mismatch_route_source),
        ("non-drawing geometry frame", non_drawing_source),
        ("missing locator frame", missing_ref_frame),
        ("missing polyline", missing_polyline),
        ("self-intersecting polyline", self_intersecting_polyline),
        ("ring polyline", ring_polyline),
        ("boundary-only path", boundary_only_path),
        ("missing polygon", missing_polygon),
        ("nonfinite polygon", nonfinite_polygon),
        ("two-passage module", two_passage_module),
        ("overlapping module intervals", overlapping_modules),
    ]
    for name, mutate in cases:
        manifest = _line_manifest()
        mutate(manifest)
        try:
            problems = corrections.apply_geometry(
                [manifest], [_route_change("R1", ["M1", "M3", "M2", "M4"])])
        except ValueError as error:
            pytest.fail(f"{name}: {error}")
        assert problems == [], name
        assert manifest["routes"][0]["ordered_module_ids"] == ["M1", "M3", "M2", "M4"], name


def test_order_guard_matches_merged_source_regions_with_pdf_display_locators():
    manifest = _line_manifest()
    source = manifest["source"]
    manifest["source"] = {
        "coordinate_frame": "drawing_xy",
        "regions": [{**source, "page": 2, "region_id": "P1-R2"}, source],
    }
    route = manifest["routes"][0]
    change = _route_change("R1", ["M1", "M3", "M2", "M4"])

    conflict = corrections._route_geometry_conflict(manifest, route, change)
    assert conflict is not None and conflict.startswith("drawing_route_conflict: ")
    assert corrections._native_line(manifest, route) is not None
    assert corrections._same_scope({"coordinate_frame": "drawing_xy"},
                                    route["source_ref"], manifest["inventory"]["modules"][0]["source_ref"]) is False

    manifest["source"]["regions"] = [{**source, "page": 2, "region_id": "P1-R2"}]
    assert corrections._route_geometry_conflict(manifest, route, change) is None


def test_explicit_inferred_route_status_and_direction_only_updates_keep_grade():
    manifest = _line_manifest()
    change = _route_change("R1", ["M1", "M2", "M3", "M4"], status="inferred")
    changes = corrections.update_changes([], [change], [])
    assert changes[0]["status"] == "inferred"
    assert corrections.apply_geometry([manifest], changes) == []
    assert manifest["routes"][0]["status"] == "inferred"
    string = compile_manifest(manifest)["strings"][0]
    assert string["status"] == "inferred"
    assert string["evidence_status"] == {
        "label": "confirmed", "membership": "inferred", "order": "inferred", "edges": "inferred",
        "inverter_id": "confirmed", "mppt": "confirmed", "terminal": "confirmed",
    }

    direction = _route_change("R1", ["M4", "M3", "M2", "M1"], basis="Checked both string ends",
                              direction_basis="verified_polarity",
                              source_ref=_reference([-5, 0, 110, 10], [20]))
    updated = corrections.update_changes(changes, [direction], [])
    assert updated[0]["status"] == "inferred"
    assert corrections.apply_geometry([manifest], updated) == []
    route = manifest["routes"][0]
    assert (route["status"], route["direction_basis"]) == ("inferred", "verified_polarity")
    assert route["direction_evidence"] == {"basis": "Checked both string ends",
                                           "source_ref": direction["source_ref"]}
    string = compile_manifest(manifest)["strings"][0]
    assert string["status"] == "inferred"
    assert string["evidence_status"]["order"] == "inferred"
    assert string["evidence_status"]["inverter_id"] == "confirmed"

    direct = _line_manifest()
    direct["routes"][0]["status"] = "inferred"
    direct_change = _route_change("R1", ["M4", "M3", "M2", "M1"],
                                  direction_basis="verified_polarity",
                                  source_ref=_reference([-5, 0, 110, 10], [20]))
    assert corrections.apply_geometry([direct], [direct_change]) == []
    assert direct["routes"][0]["status"] == "inferred"
    assert direct["routes"][0]["direction_basis"] == "verified_polarity"


def test_member_ids_route_correction_keeps_membership_only_without_order_or_edges():
    manifest = _line_manifest()
    change = {"type": "route", "region_id": "P1-R1", "route_id": "R1",
              "member_ids": ["M1", "M2", "M3", "M4"], "basis": "Verified listed modules only"}
    changes = corrections.update_changes([], [change], [])
    assert "ordered_module_ids" not in changes[0]
    assert corrections.apply_geometry([manifest], changes) == []
    route = manifest["routes"][0]
    assert (route["status"], route["member_ids"]) == ("membership_only", ["M1", "M2", "M3", "M4"])
    assert "ordered_module_ids" not in route
    string = compile_manifest(manifest)["strings"][0]
    assert string["ordered_module_ids"] is None
    assert string["edges"] == []
    assert string["evidence_status"]["membership"] == "confirmed"
    assert string["evidence_status"]["order"] == "unresolved"
    assert string["evidence_status"]["edges"] == "unresolved"


def test_invalid_route_statuses_and_shapes_are_rejected_atomically():
    valid = _route_change("R1", ["M1", "M2", "M3", "M4"])
    cases = [
        {**valid, "status": "confirmed"},
        {**valid, "status": "guessed"},
        {**valid, "status": "membership_only"},
        {"type": "route", "region_id": "P1-R1", "route_id": "R1",
         "member_ids": ["M1", "M2"], "status": "inferred", "basis": "members only"},
        {"type": "route", "region_id": "P1-R1", "route_id": "R1",
         "member_ids": ["M1", "M2"], "status": "traced", "basis": "members only"},
        {**valid, "member_ids": ["M1"]},
        {**valid, "ordered_module_ids": "M1"},
        {"type": "route", "region_id": "P1-R1", "route_id": "R1", "basis": "no list"},
        {**valid, "ordered_module_ids": ["M1", 3]},
    ]
    for change in cases:
        manifest = _line_manifest()
        before = deepcopy(manifest)
        with pytest.raises(ValueError):
            corrections.apply_geometry([manifest], [change])
        assert manifest == before
        with pytest.raises(ValueError):
            corrections.update_changes([], [change], [])

    manifest = _line_manifest()
    manifest["labels"] = []
    before = deepcopy(manifest)
    label = {"type": "label", "region_id": "P1-R1", "route_id": "R1", "string_id": "Q1-01",
             "bbox": [1, 1, 2, 2], "basis": "Read label"}
    with pytest.raises(ValueError):
        corrections.apply_geometry([manifest], [label, {**valid, "status": "confirmed"}])
    assert manifest == before


def test_delivery_route_checks_allow_inferred_and_reject_invalid_status():
    def check(changes):
        problems = []
        _check_corrections(SimpleNamespace(changes=changes, ledger={}), {"issues": []}, problems)
        return problems

    ordered = {"type": "route", "region_id": "P1-R1", "route_id": "R1",
               "ordered_module_ids": ["M1", "M2"], "basis": "Checked path"}
    members = {"type": "route", "region_id": "P1-R1", "route_id": "R1",
               "member_ids": ["M1", "M2"], "basis": "Checked membership"}
    assert check([
        ordered,
        {**ordered, "status": "traced"},
        {**ordered, "status": "inferred"},
        members,
        {**members, "status": "membership_only"},
    ]) == []
    for change in (
        {**ordered, "status": "confirmed"},
        {**ordered, "status": "guessed"},
        {**members, "status": "inferred"},
        {**members, "status": "traced"},
        {**ordered, "member_ids": ["M1"]},
        {**ordered, "ordered_module_ids": "M1"},
        {"type": "route", "region_id": "P1-R1", "route_id": "R1", "basis": "No list"},
    ):
        problems = check([change])
        assert [(item["type"], item["detail"]) for item in problems] == [
            ("invalid_correction", "invalid route correction")]


def _two_route_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=160, height=140)
        for y in (30, 90):
            for x in (40, 70):
                page.draw_rect((x, y, x + 20, y + 10), color=(.4, .4, .4), width=.4)
            page.draw_line((25, y + 5), (105, y + 5), color=(0, .5, 0), width=.65)
        page.insert_text((42, 31), "Q1-01(2)", fontsize=8)
        page.insert_text((42, 91), "Q1-02(2)", fontsize=8)
        document.save(path)


def _four_module_pdf(path):
    with pymupdf.open() as document:
        page = document.new_page(width=240, height=120)
        for x in (30, 70, 110, 150):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((15, 45), (195, 45), color=(0, .5, 0), width=.65)
        page.insert_text((32, 35), "Q1-01(4)", fontsize=8)
        document.save(path)


def _two_route_config():
    return {
        "mode": "pdf",
        "scope": {"regions": [{"pages": [1], "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)",
                      "match_distance_pt": 12, "match_margin_pt": 2},
        }},
    }


def _workspace(tmp_path, monkeypatch, fixture=_two_route_pdf):
    monkeypatch.setattr(pipeline, "WORKSPACE", tmp_path)
    monkeypatch.setattr(pipeline, "RUNS", tmp_path / "runs")
    source = tmp_path / "array.pdf"
    fixture(source)
    return tools.TaskStore(tmp_path), source


def _four_module_setup(tmp_path, monkeypatch):
    store, _ = _workspace(tmp_path, monkeypatch, _four_module_pdf)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"decision": "extract", "roles": ["wiring"],
                                            "reason": "four modules on one line"}})
    config = _two_route_config()
    tools.extract(store, task, config)
    return store, task, meta, config


def _electrical(manifest, meta):
    return [{
        "type": "electrical", "region_id": "P1-R1", "route_id": route["route_id"],
        "inverter_id": "INV-A", "mppt": f"MPPT{index}", "terminal": f"PV{index}",
        "basis": "visible device labels on the original", "source_ref": meta["source_ref"],
    } for index, route in enumerate(manifest["routes"], 1)]


def _invalid_move(manifest, config):
    modules = {module["module_id"]: module for module in manifest["inventory"]["modules"]}
    owner = next(route for route in manifest["routes"]
                 if any(modules[module_id]["source_ref"]["bbox"][1] >= 90
                        for module_id in route["ordered_module_ids"]))
    moved = next(module_id for module_id in owner["ordered_module_ids"]
                 if modules[module_id]["source_ref"]["bbox"][1] >= 90)
    target = next(route for route in manifest["routes"] if route is not owner)
    changes = [
        {"type": "route", "region_id": "P1-R1", "route_id": target["route_id"],
         "ordered_module_ids": [*target["ordered_module_ids"], moved],
         "basis": "table count suggests a longer string"},
        {"type": "route", "region_id": "P1-R1", "route_id": owner["route_id"],
         "ordered_module_ids": [mid for mid in owner["ordered_module_ids"] if mid != moved],
         "basis": "table count suggests a shorter string"},
    ]
    return {**config, "corrections": [*config["corrections"], *changes]}, {
        "original_route_id": owner["route_id"], "revised_route_id": target["route_id"], "module_id": moved}


def test_mcp_extract_rejects_conflicting_move_and_keeps_prior_result(tmp_path, monkeypatch):
    store, source = _workspace(tmp_path, monkeypatch)
    found = mcp_server.discover(str(source))
    task = found["task_id"]
    viewed = mcp_server.view_unit(task, "P1")
    meta = json.loads(viewed[0].text)
    mcp_server.classify_units(task, {"P1": {"decision": "extract", "roles": ["wiring"],
                                            "reason": "two visible string paths"}})
    config = _two_route_config()
    mcp_server.extract(task, config)
    manifest = tools.read_artifact(store, task, "manifest")
    valid = {**config, "corrections": _electrical(manifest, meta)}
    assert mcp_server.extract(task, valid)["status"] == "completed"
    before_result = store.read_artifact(task, "result")
    before_topology = store.read_artifact(task, "topology")

    invalid, expected = _invalid_move(manifest, valid)
    with pytest.raises(ToolError, match="drawing_route_conflict") as caught:
        mcp_server.extract(task, invalid)

    detail = str(caught.value)
    assert all(value in detail for value in expected.values())
    assert store.read_artifact(task, "result") == before_result
    assert store.read_artifact(task, "topology") == before_topology


def test_stale_route_correction_keeps_old_feedback_through_extract(tmp_path, monkeypatch):
    store, _ = _workspace(tmp_path, monkeypatch)
    task = tools.discover(store, "array.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"decision": "extract", "roles": ["wiring"],
                                            "reason": "two visible string paths"}})
    config = _two_route_config()
    tools.extract(store, task, config)
    manifest = store.read_artifact(task, "manifest")
    route_id = manifest["routes"][0]["route_id"]
    changes = [
        _route_change("expired-route", ["P1-Q0", "P1-Q1"]),
        _route_change(route_id, ["P1-Q0", "expired-module"]),
    ]

    result = tools.extract(store, task, {**config, "corrections": changes})

    assert result["status"] == "needs_correction"
    stale = [item for item in store.read_artifact(task, "issues")["issues"]
             if item["type"] == "stale_correction"]
    assert {item["route_id"] for item in stale} == {"expired-route", route_id}


def test_candidate_commit_and_delivery_reject_conflicting_move(tmp_path, monkeypatch):
    store, _ = _workspace(tmp_path, monkeypatch)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"decision": "extract", "roles": ["wiring"],
                                            "reason": "two visible string paths"}})
    config = _two_route_config()
    tools.extract(store, task, config)
    manifest = store.read_artifact(task, "manifest")
    valid = {**config, "corrections": _electrical(manifest, meta)}
    assert tools.extract(store, task, valid)["status"] == "completed"
    invalid, _ = _invalid_move(manifest, valid)

    rejected_trial = tools.trial_regions(store, task, ["P1-R1"], invalid)["trial_id"]
    with pytest.raises(ValueError, match="drawing_route_conflict"):
        tools.merge_regions(store, task, {"P1-R1": rejected_trial}, invalid)

    valid_trial = tools.trial_regions(store, task, ["P1-R1"], valid)["trial_id"]
    candidate = tools.merge_regions(store, task, {"P1-R1": valid_trial}, valid)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    assert tools.validate_candidate(store, task, candidate)["status"] == "completed"
    candidate_root = store.task_directory(task) / "candidates" / candidate
    inputs = json.loads((candidate_root / "inputs.json").read_text(encoding="utf-8"))
    inputs["config"]["corrections"] = invalid["corrections"]
    (candidate_root / "inputs.json").write_text(json.dumps(inputs), encoding="utf-8")
    before_result = store.read_artifact(task, "result")
    with pytest.raises(ValueError, match="drawing_route_conflict"):
        tools.commit_candidate(store, task, candidate)
    assert store.read_artifact(task, "result") == before_result

    saved = store.read_artifact(task, "corrections")
    store.write_artifact(task, "corrections", {"corrections": [*saved["corrections"], *invalid["corrections"][-2:]]})
    review = inspect_delivery(store, task, 2, "selected the completed station",
                              {"tool": "extract", "model": "synthetic-test", "rules": 1})
    assert review.delivery is None
    assert any(item["type"] == "replay_error" and "drawing_route_conflict" in item["detail"]
               for item in review.problems)


def test_real_pdf_reorder_rejected_and_inferred_direction_kept(tmp_path, monkeypatch):
    store, task, meta, config = _four_module_setup(tmp_path, monkeypatch)
    manifest = store.read_artifact(task, "manifest")
    route = manifest["routes"][0]
    order = route["ordered_module_ids"]
    assert len(order) == 4
    assert manifest["source"]["coordinate_frame"] == "drawing_xy"
    assert route["source_ref"]["coordinate_frame"] == "pdf_display_pt"
    assert all(module["source_ref"]["coordinate_frame"] == "pdf_display_pt"
               for module in manifest["inventory"]["modules"])

    bad_order = [order[0], order[2], order[1], order[3]]
    before = {role: store.read_artifact(task, role) for role in ("result", "topology", "corrections")}
    bad_change = {"type": "route", "region_id": "P1-R1", "route_id": route["route_id"],
                  "ordered_module_ids": bad_order, "basis": "table count suggests a reorder"}
    with pytest.raises(ToolError, match="drawing_route_conflict") as caught:
        mcp_server.extract(task, {"corrections": [bad_change]})
    detail = json.loads(str(caught.value).split("drawing_route_conflict: ", 1)[1])
    assert detail["source_ordered_module_ids"] == order
    assert detail["submitted_ordered_module_ids"] == bad_order
    assert detail["route_source_ref"]["coordinate_frame"] == "pdf_display_pt"
    assert [ref["module_id"] for ref in detail["module_source_refs"]] == order
    assert all(ref["coordinate_frame"] == "pdf_display_pt" and ref["bbox"]
               for ref in detail["module_source_refs"])
    assert {role: store.read_artifact(task, role) for role in before} == before

    with pytest.raises(ToolError, match="status"):
        mcp_server.extract(task, {"corrections": [
            {**bad_change, "ordered_module_ids": order[::-1], "status": "confirmed"}]})
    assert {role: store.read_artifact(task, role) for role in before} == before

    route_change = {"type": "route", "region_id": "P1-R1", "route_id": route["route_id"],
                    "ordered_module_ids": order[::-1], "status": "inferred",
                    "basis": "Rechecked the two string ends on the original"}
    valid = {**config, "corrections": [route_change, *_electrical(manifest, meta)]}
    assert tools.extract(store, task, valid)["status"] == "completed"
    string = store.read_artifact(task, "topology")["strings"][0]
    assert (string["status"], string["ordered_module_ids"]) == ("inferred", order[::-1])
    assert all(string["evidence_status"][field] == "inferred" for field in ("membership", "order", "edges"))
    assert all(string["evidence_status"][field] == "confirmed"
               for field in ("inverter_id", "mppt", "terminal"))
    saved = store.read_artifact(task, "corrections")["corrections"]
    assert next(item for item in saved if item["type"] == "route")["status"] == "inferred"

    direction = {"type": "route", "region_id": "P1-R1", "route_id": route["route_id"],
                 "ordered_module_ids": order, "direction_basis": "verified_polarity",
                 "source_ref": meta["source_ref"],
                 "basis": "Positive and negative blocks read on the original"}
    assert tools.extract(store, task, {"corrections": [direction]})["status"] == "completed"
    string = store.read_artifact(task, "topology")["strings"][0]
    assert (string["status"], string["ordered_module_ids"], string["direction_basis"]) == (
        "inferred", order, "verified_polarity")
    assert string["direction_evidence"]["source_ref"] == meta["source_ref"]
    assert all(string["evidence_status"][field] == "inferred" for field in ("membership", "order", "edges"))

    saved = store.read_artifact(task, "corrections")
    store.write_artifact(task, "corrections", {
        "corrections": [*saved["corrections"], {**bad_change, "status": "inferred"}]})
    review = inspect_delivery(store, task, 1, "checked the final station", {"tool": "extract", "rules": 1})
    assert review.delivery is None
    assert any(item["type"] == "replay_error" and "drawing_route_conflict" in item.get("detail", "")
               for item in review.problems)


def test_real_pdf_candidate_commit_and_delivery_preserve_inferred_route(tmp_path, monkeypatch):
    store, task, meta, config = _four_module_setup(tmp_path, monkeypatch)
    manifest = store.read_artifact(task, "manifest")
    route = manifest["routes"][0]
    order = route["ordered_module_ids"]
    route_change = {"type": "route", "region_id": "P1-R1", "route_id": route["route_id"],
                    "ordered_module_ids": order[::-1], "status": "inferred",
                    "basis": "Rechecked the original string path"}
    electrical = _electrical(manifest, meta)
    candidate_config = {**config, "corrections": [route_change, *electrical]}

    bad_change = {"type": "route", "region_id": "P1-R1", "route_id": route["route_id"],
                  "ordered_module_ids": [order[0], order[2], order[1], order[3]],
                  "status": "inferred", "basis": "table count suggests a reorder"}
    rejected_trial = tools.trial_regions(store, task, ["P1-R1"], {
        **config, "corrections": [bad_change, *electrical]})["trial_id"]
    with pytest.raises(ValueError, match="drawing_route_conflict"):
        tools.merge_regions(store, task, {"P1-R1": rejected_trial}, {
            **config, "corrections": [bad_change, *electrical]})

    trial = tools.trial_regions(store, task, ["P1-R1"], candidate_config)["trial_id"]
    candidate = tools.merge_regions(store, task, {"P1-R1": trial}, candidate_config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    assert tools.validate_candidate(store, task, candidate)["status"] == "completed"
    root = store.task_directory(task) / "candidates" / candidate
    compiled = json.loads((root / "compiled.json").read_text(encoding="utf-8"))
    compiled_string = compiled["strings"][0]
    assert (compiled_string["status"], compiled_string["ordered_module_ids"]) == (
        "inferred", order[::-1])
    assert all(compiled_string["evidence_status"][field] == "inferred"
               for field in ("membership", "order", "edges"))

    assert tools.commit_candidate(store, task, candidate)["status"] == "completed"
    string = store.read_artifact(task, "topology")["strings"][0]
    assert (string["status"], string["ordered_module_ids"]) == ("inferred", order[::-1])
    assert all(string["evidence_status"][field] == "inferred" for field in ("membership", "order", "edges"))
    review = inspect_delivery(store, task, 1, "committed the validated inferred path",
                              {"tool": "commit_candidate", "rules": 1})
    assert review.problems == []
    assert review.delivery is not None and review.delivery.status == "completed"
