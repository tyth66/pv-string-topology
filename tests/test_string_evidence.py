import json
from unittest.mock import patch

from pv_topology.extract.region_extraction import extract_region, fingerprint, region_settings
from pv_topology.extract.cad.strings import match_routes
from pv_topology.topology.compile import compile_manifest
from pv_topology.workflow.query import filter_topology, paged_strings, string_detail, string_records


EVIDENCE_FIELDS = ("label", "membership", "order", "edges", "inverter_id", "mppt", "terminal")
EVIDENCE_VALUES = {"confirmed", "inferred", "unresolved"}


def _module(module_id):
    return {"module_id": module_id, "bbox": [0, 0, 1, 1]}


def _ref(handle):
    return {"source_id": "main", "unit_id": "L1", "region_id": "W1", "layout": "Model",
            "coordinate_frame": "drawing_xy", "entity_handles": [handle]}


def _label(string_id, *, count=2, **extra):
    label = {"string_id": string_id, "group_id": string_id.split("-", 1)[0],
             "expected_count": count, "label_text": f"{string_id}({count})",
             "evidence": f"Read original label {string_id}", "source_ref": _ref(f"L-{string_id}")}
    label.update(extra)
    return label


def _route(string_id, ordered, **extra):
    route = {"string_id": string_id, "route_id": f"R-{string_id}", "status": "traced",
             "ordered_module_ids": list(ordered), "trace_evidence": [f"Traced path {string_id}"],
             "source_ref": _ref(f"W-{string_id}")}
    route.update(extra)
    return route


def _manifest(module_ids, labels, routes, groups=()):
    return {
        "source": {"name": "synthetic.dxf", "coordinate_frame": "drawing_xy",
                   "inverter_groups": list(groups)},
        "inventory": {"type": "explicit", "modules": [_module(mid) for mid in module_ids]},
        "labels": labels,
        "routes": routes,
        "unresolved": [],
    }


def _assert_evidence_shape(string):
    status = string["evidence_status"]
    assert tuple(status) == EVIDENCE_FIELDS
    assert set(status.values()) <= EVIDENCE_VALUES


def test_direct_evidence_records_confirmed_label_path_and_devices():
    label_one = _label("S1-01", inverter_id="INV-1", inverter_status="confirmed",
                       inverter_basis="access_table", mppt="MPPT1", mppt_status="confirmed",
                       mppt_basis="access_table", terminal="PV1", terminal_status="confirmed",
                       terminal_basis="access_table")
    label_two = _label("S1-02", count=1, inverter_id="INV-1", inverter_status="confirmed",
                       inverter_basis="access_table", mppt="MPPT1", mppt_status="confirmed",
                       mppt_basis="access_table", terminal="PV2", terminal_status="confirmed",
                       terminal_basis="access_table")
    manifest = _manifest(
        ["M1", "M2", "M3"],
        [label_one, label_two],
        [_route("S1-01", ["M1", "M2"]), _route("S1-02", ["M3"])],
    )

    topology = compile_manifest(manifest)
    strings = {item["string_id"]: item for item in topology["strings"]}
    expected = {field: "confirmed" for field in EVIDENCE_FIELDS}
    for string in strings.values():
        _assert_evidence_shape(string)
        assert string["evidence_status"] == expected
        assert string["label_status"] is None
        assert "label_match_evidence" not in string
    assert strings["S1-01"]["edges"] == [["M1", "M2"]]
    assert strings["S1-02"]["edges"] == []
    assert strings["S1-02"]["evidence_status"]["edges"] == "confirmed"


def test_inferred_and_unresolved_fields_do_not_downgrade_other_fields():
    direct_inferred_route = _label(
        "S1-01",
        mppt="MPPT1", mppt_status="inferred", mppt_basis="Remaining access-table row",
        terminal="PV1", terminal_status="confirmed", terminal_basis="access_table",
    )
    inferred_label = _label(
        "S2-01", status="inferred", basis="Matched adjacent same-sheet string",
        evidence="Matched adjacent same-sheet string",
    )
    missing_label = {"string_id": "S3-01", "group_id": "S3", "source_ref": _ref("L-S3-01"),
                     "inverter_id": "INV-3", "inverter_status": "confirmed",
                     "inverter_basis": "access_table", "mppt": "MPPT3",
                     "mppt_status": "conflict", "mppt_basis": "access_table_conflict",
                     "terminal": "PV3", "terminal_status": "confirmed",
                     "terminal_basis": "access_table"}
    manifest = _manifest(
        ["M1", "M2", "M3", "M4", "M5"],
        [direct_inferred_route, inferred_label, missing_label],
        [
            _route("S1-01", ["M1", "M2"], status="inferred"),
            _route("S2-01", ["M3", "M4"]),
            _route("S3-01", ["M5"]),
        ],
        groups=[{"group_id": "S1", "inverter_id": "INV-1"}],
    )

    strings = {item["string_id"]: item for item in compile_manifest(manifest)["strings"]}
    assert strings["S1-01"]["evidence_status"] == {
        "label": "confirmed", "membership": "inferred", "order": "inferred", "edges": "inferred",
        "inverter_id": "inferred", "mppt": "inferred", "terminal": "confirmed",
    }
    assert strings["S1-01"]["status"] == "inferred"
    assert strings["S2-01"]["evidence_status"] == {
        "label": "inferred", "membership": "confirmed", "order": "confirmed", "edges": "confirmed",
        "inverter_id": "unresolved", "mppt": "unresolved", "terminal": "unresolved",
    }
    assert strings["S2-01"]["label_status"] == "inferred"
    assert strings["S2-01"]["label_evidence"] == "Matched adjacent same-sheet string"
    assert strings["S3-01"]["evidence_status"] == {
        "label": "unresolved", "membership": "confirmed", "order": "confirmed", "edges": "confirmed",
        "inverter_id": "confirmed", "mppt": "unresolved", "terminal": "confirmed",
    }
    assert strings["S3-01"]["label_text"] is None
    assert strings["S3-01"]["label_status"] is None


def test_recorded_label_match_evidence_marks_label_association_inferred():
    match = {"method": "unique_bbox_declared_count", "declared_count": 2,
             "candidates": [{"distance_pt": 4.2, "member_count": 2}]}
    manifest = _manifest(
        ["M1", "M2"],
        [_label("S1-01", match_evidence=match)],
        [_route("S1-01", ["M1", "M2"], status="inferred")],
    )
    string, = compile_manifest(manifest)["strings"]
    assert string["label_status"] is None
    assert string["label_text"] == "S1-01(2)"
    assert string["label_evidence"] == "Read original label S1-01"
    assert string["status"] == "inferred"
    assert string["label_match_evidence"] == match
    assert string["evidence_status"] == {
        "label": "inferred", "membership": "inferred", "order": "inferred", "edges": "inferred",
        "inverter_id": "unresolved", "mppt": "unresolved", "terminal": "unresolved",
    }
    assert manifest["labels"][0]["match_evidence"] == match


def test_cad_margin_only_binding_reaches_string_with_competitor_locations():
    from shapely.geometry import LineString, Point, box

    modules = [("A", box(0, -5, 10, 5)), ("B", box(20, -5, 30, 5)), ("C", box(35, 28, 45, 38))]
    wires = [("P", LineString([(-5, 0), (45, 0)])), ("Q", LineString([(40, 25), (40, 35)]))]

    def reference(handle):
        return {"source_id": "main", "unit_id": "L1", "region_id": "W1", "layout": "Model",
                "coordinate_frame": "drawing_xy", "layer": "labels", "entity_handles": [handle]}

    labels = [
        (Point(0, 15), {"string_id": "A-01", "group_id": "A", "expected_count": 2,
                        "label_text": "A-01(2)", "evidence": "Read original label A-01(2)",
                        "source_ref": reference("L-A01")}),
        (Point(40, 19), {"string_id": "B-01", "group_id": "B", "expected_count": 1,
                         "label_text": "B-01(1)", "evidence": "Read original label B-01(1)",
                         "source_ref": reference("L-B01")}),
    ]
    issues = []
    routes = match_routes(modules, wires, [], labels, None, issues,
                          label_distance=100, label_margin=5)
    assert issues == []
    routed = {route["string_id"]: route for route in routes}
    assert routed["A-01"]["status"] == "inferred"
    assert routed["B-01"]["status"] == "traced"
    evidence = labels[0][1]["match_evidence"]
    assert evidence == {
        "method": "margin_only_claimed_competitors", "declared_count": 2,
        "distance_to_cable": 15.0, "margin": 4.0,
        "competitors": [{"string_id": "B-01", "expected_count": 1,
                         "distance_to_cable": 19.0, "source_ref": reference("L-B01")}],
    }
    assert "match_evidence" not in labels[1][1]

    manifest = {
        "source": {"coordinate_frame": "drawing_xy"},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": module_id, "bbox": list(polygon.bounds)} for module_id, polygon in modules]},
        "labels": [label for _, label in labels],
        "routes": routes,
        "unresolved": issues,
    }
    topology = compile_manifest(manifest)
    strings = {item["string_id"]: item for item in topology["strings"]}
    inferred = strings["A-01"]
    assert inferred["status"] == "inferred"
    assert inferred["label_status"] is None
    assert inferred["evidence_status"]["label"] == "inferred"
    assert inferred["evidence_status"]["membership"] == "inferred"
    assert inferred["label_match_evidence"] == evidence
    assert strings["B-01"]["evidence_status"]["label"] == "confirmed"
    assert strings["B-01"]["label_status"] is None
    assert "label_match_evidence" not in strings["B-01"]

    detail = string_detail(topology, "topology", "A-01", None)
    assert detail["strings"][0]["label_match_evidence"] == evidence
    assert "label_match_evidence" not in string_detail(
        topology, "topology", "B-01", None)["strings"][0]


def test_cad_wiring_cache_invalidates_old_unstructured_binding_only(tmp_path):
    drawing = tmp_path / "model.dxf"
    drawing.write_text("", encoding="utf-8")
    region = {"source_id": "main", "unit_id": "L1", "region_id": "W1", "role": "wiring",
              "layout": "Model", "bounds": [0, 0, 20, 20]}
    geometry = {key: value for key, value in region.items()
                if key not in ("physical_id", "transform", "reason")}
    old_key = fingerprint(["digest", geometry, {"options": None}, "regional-calibration-v6"])
    old = {
        "status": "done", "key": old_key,
        "parameters": {"mode": "cad_polyline", "module_layer": "modules",
                       "wire_layer": "cables", "label_layer": ["labels"]},
        "manifest": {"inventory": {"type": "explicit", "modules": []},
                     "routes": [], "labels": [], "source": {}, "unresolved": []},
        "region": region,
    }
    cached = tmp_path / "cache" / "regions" / "W1" / "extraction.json"
    cached.parent.mkdir(parents=True)
    cached.write_text(json.dumps(old), encoding="utf-8")
    selected = {
        "status": "done", "parameters": old["parameters"], "manifest": old["manifest"],
    }
    with patch("pv_topology.extract.region_extraction._select", return_value=selected) as select:
        first = extract_region(tmp_path / "cache", drawing, region, {}, "digest",
                               cache_root=tmp_path / "cache", use_cache=True)
        assert first["reused"] is False
        assert first["key"] == fingerprint(["digest", geometry, {"options": None},
                                            "cad-regional-calibration-v7"])
        assert select.call_count == 1
        second = extract_region(tmp_path / "cache", drawing, region, {}, "digest",
                                cache_root=tmp_path / "cache", use_cache=True)
        assert second["reused"] is True
        assert select.call_count == 1

    pdf = tmp_path / "book.pdf"
    pdf.write_text("", encoding="utf-8")
    pdf_wiring = {**region, "page": 1}
    pdf_wiring.pop("layout")
    pdf_geometry = {key: value for key, value in pdf_wiring.items()
                    if key not in ("physical_id", "transform", "reason")}
    assert region_settings(pdf, pdf_wiring, {"calibration": {}, "glyph_map": {}}, "digest")[0] == fingerprint(
        ["digest", pdf_geometry, {"options": None, "calibration": {}, "glyph_map": {}},
         "pdf-regional-calibration-v8"])
    access_page = {**pdf_wiring, "role": "access"}
    access_geometry = {key: value for key, value in access_page.items()
                       if key not in ("physical_id", "transform", "reason")}
    assert region_settings(pdf, access_page, {}, "digest")[0] == fingerprint(
        ["digest", access_geometry, {}, "regional-calibration-v6"])
    access_layout = {**region, "role": "access"}
    access_layout_geometry = {key: value for key, value in access_layout.items()
                              if key not in ("physical_id", "transform", "reason")}
    assert region_settings(drawing, access_layout, {}, "digest")[0] == fingerprint(
        ["digest", access_layout_geometry, {}, "access-table-source-v2"])


def test_pdf_wiring_cache_ignores_v7_without_changing_cad_domain(tmp_path):
    pdf = tmp_path / "book.pdf"
    pdf.write_text("", encoding="utf-8")
    region = {"source_id": "main", "unit_id": "P1", "region_id": "P1", "role": "wiring",
              "page": 1, "bounds": [0, 0, 20, 20]}
    geometry = {key: value for key, value in region.items()
                if key not in ("physical_id", "transform", "reason")}
    config = {"calibration": {}, "glyph_map": {}}
    settings = {"options": None, "calibration": {}, "glyph_map": {}}
    manifest = {"inventory": {"type": "explicit", "modules": []}, "routes": [],
                "labels": [], "source": {}, "unresolved": []}
    old = {"status": "done", "parameters": {}, "manifest": manifest,
           "region": region, "glyph_review": {},
           "key": fingerprint(["digest", geometry, settings, "pdf-regional-calibration-v7"])}
    cached = tmp_path / "cache" / "regions" / "P1" / "extraction.json"
    cached.parent.mkdir(parents=True)
    cached.write_text(json.dumps(old), encoding="utf-8")
    selected = {"status": "done", "parameters": {"mode": "pdf"},
                "manifest": manifest, "glyph_review": {}}
    with patch("pv_topology.extract.region_extraction._select", return_value=selected) as select:
        first = extract_region(tmp_path / "cache", pdf, region, config, "digest",
                               cache_root=tmp_path / "cache", use_cache=True)
        assert first["reused"] is False
        assert first["key"] == fingerprint(["digest", geometry, settings, "pdf-regional-calibration-v8"])
        assert select.call_count == 1
        second = extract_region(tmp_path / "cache", pdf, region, config, "digest",
                                cache_root=tmp_path / "cache", use_cache=True)
        assert second["reused"] is True
        assert select.call_count == 1
    cad = tmp_path / "model.dxf"
    assert region_settings(cad, region, {}, "digest")[0] == fingerprint(
        ["digest", geometry, {"options": None}, "cad-regional-calibration-v7"])


def test_terminal_conflict_copies_final_connection_status_per_field():
    labels = [
        _label("S1-01", inverter_id="INV-1", inverter_status="confirmed", inverter_basis="access_table",
               mppt="MPPT1", mppt_status="confirmed", mppt_basis="access_table",
               terminal="PV1", terminal_status="confirmed", terminal_basis="access_table"),
        _label("S1-02", inverter_id="INV-1", inverter_status="confirmed", inverter_basis="access_table",
               mppt="MPPT1", mppt_status="confirmed", mppt_basis="access_table",
               terminal="PV1", terminal_status="confirmed", terminal_basis="access_table"),
    ]
    manifest = _manifest(
        ["M1", "M2", "M3", "M4"], labels,
        [_route("S1-01", ["M1", "M2"]), _route("S1-02", ["M3", "M4"])],
    )

    topology = compile_manifest(manifest)
    connections = {item["string_id"]: item
                   for item in topology["electrical_topology"]["string_connections"]}
    for string in topology["strings"]:
        connection = connections[string["string_id"]]
        assert connection["terminal"] is None
        assert connection["terminal_status"] == "unresolved"
        assert connection["terminal_basis"] == "terminal_conflict"
        assert connection["terminal_candidate"] == "PV1"
        assert string["evidence_status"] == {
            "label": "confirmed", "membership": "confirmed", "order": "confirmed", "edges": "confirmed",
            "inverter_id": "confirmed", "mppt": "confirmed", "terminal": "unresolved",
        }
    assert all(label["terminal_status"] == "confirmed" for label in manifest["labels"])


def test_membership_only_single_member_and_conflicts_stay_field_local():
    labels = [
        _label("S-01", count=1), _label("S-02", count=1), _label("S-03"), _label("S-04"),
        _label("S-05"), _label("S-06"), _label("S-07", count=1),
    ]
    routes = [
        _route("S-01", ["M1"]),
        _route("S-02", ["M2"], status="inferred"),
        _route("S-03", [], status="membership_only", member_ids=["M3", "M4"]),
        _route("S-04", ["M5", "M7"], member_ids=["M5", "M6"]),
        _route("S-05", ["M8", "M9", "M8"]),
        _route("S-06", ["M11", "M12"]),
        _route("S-07", ["M12"]),
    ]
    routes[2].pop("ordered_module_ids")
    manifest = _manifest([f"M{index}" for index in range(1, 13)], labels, routes)
    topology = compile_manifest(manifest)
    strings = {item["string_id"]: item for item in topology["strings"]}

    assert strings["S-01"]["evidence_status"] == {
        "label": "confirmed", "membership": "confirmed", "order": "confirmed", "edges": "confirmed",
        "inverter_id": "unresolved", "mppt": "unresolved", "terminal": "unresolved",
    }
    assert strings["S-02"]["edges"] == []
    assert strings["S-02"]["evidence_status"] == {
        "label": "confirmed", "membership": "inferred", "order": "inferred", "edges": "inferred",
        "inverter_id": "unresolved", "mppt": "unresolved", "terminal": "unresolved",
    }
    assert strings["S-03"]["status"] == "membership_only"
    assert strings["S-03"]["ordered_module_ids"] is None
    assert strings["S-03"]["edges"] == []
    assert strings["S-03"]["evidence_status"] == {
        "label": "confirmed", "membership": "confirmed", "order": "unresolved", "edges": "unresolved",
        "inverter_id": "unresolved", "mppt": "unresolved", "terminal": "unresolved",
    }
    assert strings["S-04"]["member_ids"] == ["M5", "M6"]
    assert strings["S-04"]["evidence_status"]["membership"] == "confirmed"
    assert strings["S-04"]["evidence_status"]["order"] == "unresolved"
    assert strings["S-04"]["evidence_status"]["edges"] == "unresolved"
    assert "inconsistent_route_members" in {item["type"] for item in topology["unresolved"]}
    assert strings["S-05"]["evidence_status"]["membership"] == "confirmed"
    assert strings["S-05"]["evidence_status"]["order"] == "unresolved"
    assert strings["S-05"]["evidence_status"]["edges"] == "unresolved"
    assert "duplicate_member_in_route" in {item["type"] for item in topology["unresolved"]}
    for sid in ("S-06", "S-07"):
        assert strings[sid]["evidence_status"]["membership"] == "unresolved"
        assert strings[sid]["evidence_status"]["order"] == "unresolved"
        assert strings[sid]["evidence_status"]["edges"] == "unresolved"


def test_missing_path_evidence_partial_and_missing_module_stay_unresolved():
    without_evidence = _route("S1-01", ["M1", "M2"])
    without_evidence.pop("source_ref")
    without_evidence["trace_evidence"] = []
    manifest = _manifest(
        ["M1", "M2", "M3", "M4", "M5"],
        [_label("S1-01"), _label("S1-02"), _label("S1-03")],
        [
            without_evidence,
            _route("S1-02", ["M3"], status="partial"),
            _route("S1-03", ["M4", "M-MISSING", "M5"]),
        ],
    )
    strings = {item["string_id"]: item for item in compile_manifest(manifest)["strings"]}
    for sid in ("S1-01", "S1-02", "S1-03"):
        string = strings[sid]
        assert string["evidence_status"]["label"] == "confirmed"
        assert string["evidence_status"]["membership"] == "unresolved"
        assert string["evidence_status"]["order"] == "unresolved"
        assert string["evidence_status"]["edges"] == "unresolved"
    assert strings["S1-02"]["status"] == "partial"
    assert strings["S1-03"]["missing_module_ids"] == ["M-MISSING"]


def test_string_summary_and_detail_keep_identical_evidence_status():
    manifest = _manifest(
        ["M1", "M2", "M3"],
        [_label("S1-01"), _label("S2-01", status="inferred", basis="Adjacent row")],
        [_route("S1-01", ["M1", "M2"]), _route("S2-01", ["M3"], status="inferred")],
    )
    topology = compile_manifest(manifest)
    summary = string_records(topology)
    paged = paged_strings(topology, 1)["records"]
    assert len(summary) == 2
    for record, page_record in zip(summary, paged):
        sid = record["string_id"]
        expected = next(item["evidence_status"] for item in topology["strings"] if item["string_id"] == sid)
        assert record["evidence_status"] == expected
        assert page_record["evidence_status"] == expected
        assert filter_topology(topology, sid)["strings"][0]["evidence_status"] == expected
        assert string_detail(topology, "topology", sid, None)["strings"][0]["evidence_status"] == expected


def test_published_api_pages_and_download_keep_same_evidence_status():
    from test_preview_storage import _memory_storage

    labels = [
        _label("S1-01", inverter_id="INV-1", inverter_status="confirmed", inverter_basis="access_table",
               mppt="MPPT1", mppt_status="confirmed", mppt_basis="access_table",
               terminal="PV1", terminal_status="confirmed", terminal_basis="access_table"),
        _label("S2-01", inverter_id="INV-1", inverter_status="confirmed", inverter_basis="access_table",
               mppt="MPPT2", mppt_status="inferred", mppt_basis="Remaining table row",
               terminal="PV2", terminal_status="inferred", terminal_basis="Remaining table row"),
        _label("S3-01"),
    ]
    routes = [
        _route("S1-01", ["M1", "M2"]),
        _route("S2-01", ["M3"], status="inferred"),
        _route("S3-01", [], status="membership_only", member_ids=["M4"]),
    ]
    routes[2].pop("ordered_module_ids")
    manifest = _manifest(["M1", "M2", "M3", "M4"], labels, routes)
    topology = compile_manifest(manifest)
    expected = {item["string_id"]: item["evidence_status"] for item in topology["strings"]}
    delivery = {
        "version": "evidence-v1",
        "status": "completed",
        "decision": {"reason": "tested evidence status"},
        "provenance": {"tool": "test"},
        "input_hashes": {},
        "scope": {},
        "settings": {},
        "result": {"status": "completed", "topology_summary": topology["summary"]},
        "topology": topology,
        "manifest": manifest,
        "issues": {"issues": [], "open": 0, "unresolved": 0},
        "labels": manifest["labels"],
    }

    storage = _memory_storage()
    index = storage.publish("job-evidence-1", delivery)
    first = storage.result("job-evidence-1", index, page=1, page_size=2)
    second = storage.result("job-evidence-1", index, page=2, page_size=2)
    assert first["has_more"] is True and second["has_more"] is False
    records = [*first["records"], *second["records"]]
    assert [record["string_id"] for record in records] == list(expected)
    for page in (first, second):
        for record in page["records"]:
            sid = record["string_id"]
            assert record["string"]["evidence_status"] == expected[sid]
            assert record["connection"]["string_id"] == sid
        for string in page["topology"]["strings"]:
            assert string["evidence_status"] == expected[string["string_id"]]
    downloaded = json.loads(storage.download("job-evidence-1", index))
    assert downloaded["topology"] == topology
    assert {item["string_id"]: item["evidence_status"]
            for item in downloaded["topology"]["strings"]} == expected
