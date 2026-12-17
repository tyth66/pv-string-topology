import copy
import json

import ezdxf
import pymupdf

import pv_topology.workflow.pipeline as pipeline
from pv_topology.contracts import ARTIFACT_PATHS
from pv_topology.extract.access.region import apply_region_access, read_region_access
from pv_topology.topology.compile import compile_manifest
from pv_topology.topology.merge import merge_manifests
from pv_topology.workflow.issues import json_size
from pv_topology.workflow.query import STRING_DETAIL_BUDGET, string_detail


def _ref(region_id, *, unit_id="U1", frame="drawing_xy", **extra):
    return {"source_id": "main", "unit_id": unit_id, "region_id": region_id,
            "coordinate_frame": frame, **extra}


def _modules(count):
    return [{"module_id": f"M{index}", "bbox": [index * 2, 0, index * 2 + 1, 1]}
            for index in range(1, count + 1)]


def _wiring_manifest():
    wiring_ref = _ref("W1", page=1, bbox=[0, 0, 20, 20])
    match = {"method": "margin_only_claimed_competitors", "declared_count": 2,
             "distance_to_cable": 15.0, "margin": 4.0,
             "competitors": [{"string_id": "Q1-02", "expected_count": 1,
                              "distance_to_cable": 19.0,
                              "source_ref": {"source_id": "main", "unit_id": "U1",
                                             "region_id": "W1", "layout": "Model",
                                             "coordinate_frame": "drawing_xy",
                                             "layer": "labels", "entity_handles": ["L2"]}}]}
    labels = [
        {"string_id": "Q1-01", "group_id": "Q1", "expected_count": 2,
         "label_text": "Q1-01(2)", "evidence": "Read original label Q1-01(2)",
         "source_ref": {**wiring_ref, "layout": "Model", "layer": "labels", "entity_handles": ["L1"]},
         "match_evidence": match},
        {"string_id": "Q1-02", "group_id": "Q1", "expected_count": 1,
         "label_text": "Q1-02(1)", "evidence": "Read original label Q1-02(1)",
         "source_ref": {**wiring_ref, "layout": "Model", "layer": "labels", "entity_handles": ["L2"]}},
    ]
    routes = [
        {"string_id": "Q1-01", "route_id": "R1", "status": "inferred",
         "ordered_module_ids": ["M1", "M2"], "trace_evidence": ["Cable trace"],
         "source_ref": wiring_ref},
        {"string_id": "Q1-02", "route_id": "R2", "status": "traced",
         "ordered_module_ids": ["M3"], "trace_evidence": ["Cable trace"],
         "source_ref": wiring_ref},
    ]
    return {
        "source": {"source_id": "main", "unit_id": "U1", "region_id": "W1",
                   "page": 1, "layout": "Model", "coordinate_frame": "drawing_xy", "regions": [
            {"source_id": "main", "unit_id": "U1", "region_id": "W1", "role": "wiring",
             "page": 1, "layout": "Model", "coordinate_frame": "drawing_xy",
             "offset_x_pt": 0, "page_height_pt": 792.0,
             "unrotated_to_display": [1, 0, 0, 1, 0, 0],
             "transform": [1, 0, 0, 1, 10, 20], "bounds": [0, 0, 100, 100],
             "bounds_pt": [0, 0, 100, 100], "bbox": [0, 0, 100, 100],
             "crop_xy": [0, 0, 100, 100], "physical_id": "roof-a",
             "file": "/private/book.pdf", "calibration": {"secret": "hidden"},
             "visual_hash": "ignored-hash", "source_module_count": 3},
            {"source_id": "main", "unit_id": "U1", "region_id": "T1", "role": "access",
             "page": 2, "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 100, 80],
             "offset_x_pt": 0, "page_height_pt": 792.0,
             "unrotated_to_display": [1, 0, 0, 1, 0, 0],
             "file": "/private/table.pdf", "calibration": {"title": "hidden"}},
        ]},
        "inventory": {"type": "explicit", "modules": _modules(3)},
        "labels": labels,
        "routes": routes,
        "unresolved": [],
    }


def _access_table(rows):
    page_ref = _ref("T1", page=2, frame="pdf_display_pt", bbox=[0, 0, 100, 80])
    return {"kind": "page", "page": 2, "source_id": "main", "region_id": "T1",
            "source_ref": page_ref, "rows": rows, "inverters": [],
            "mppt_inventory": [], "unresolved": []}


def _access_row(row_id, string_id, group_id, mppt, terminal, count, *, bbox):
    page_ref = _ref("T1", page=2, frame="pdf_display_pt", bbox=[0, 0, 100, 80])
    mppt_ref = {**page_ref, "bbox": [bbox, 10, bbox + 10, 15], "file": "/private/cell.pdf"}
    terminal_ref = {**page_ref, "bbox": [bbox, 16, bbox + 10, 21]}
    count_ref = {**page_ref, "bbox": [bbox, 22, bbox + 10, 27], "file": "/private/count.pdf"}
    return {"row_id": row_id, "string_id": string_id, "group_id": group_id,
            "inverter_id": "INV-1", "mppt": mppt, "terminal": terminal, "count": count,
            "source_ref": page_ref, "mppt_source_ref": mppt_ref,
            "terminal_source_ref": terminal_ref, "count_source_ref": count_ref}


def _manifest_with_access():
    manifest = _wiring_manifest()
    apply_region_access(manifest, [_access_table([
        _access_row("T1-Q1-Q1-01", "Q1-01", "Q1", "MPPT1", "PV01", 2, bbox=10),
        _access_row("T1-Q1-Q1-02", "Q1-02", "Q1", "MPPT2", "PV02", 1, bbox=30),
    ])])
    return manifest


def test_source_regions_keep_only_coordinate_conversion_and_region_fields():
    manifest = _wiring_manifest()
    manifest["source"]["regions"].append({"file": "/private/only.pdf", "calibration": {"x": 1}})
    topology = compile_manifest(manifest)
    regions = topology["source"]["regions"]
    assert [item["region_id"] for item in regions] == ["W1", "T1"]
    assert regions[0]["offset_x_pt"] == 0
    assert regions[0]["physical_id"] == "roof-a"
    assert regions[0]["unrotated_to_display"] == [1, 0, 0, 1, 0, 0]
    assert regions[0]["bounds_pt"] == [0, 0, 100, 100]
    assert regions[1]["bbox"] == [0, 0, 100, 80]
    for item in regions:
        assert "file" not in item
        assert "calibration" not in item
        assert "visual_hash" not in item
        assert "source_module_count" not in item

    without = _wiring_manifest()
    without["source"]["regions"] = [{"file": "/private/only.pdf"}]
    assert "regions" not in compile_manifest(without)["source"]


def test_unique_access_row_attaches_mppt_terminal_and_count_cell_locations():
    manifest = _manifest_with_access()
    label = next(item for item in manifest["labels"] if item["string_id"] == "Q1-01")
    claim = label["electrical_assignment"]["claims"][0]
    label["electrical_assignment"]["claims"].append(dict(claim))
    topology = compile_manifest(manifest)
    connection = next(item for item in topology["electrical_topology"]["string_connections"]
                      if item["string_id"] == "Q1-01")
    assert connection["mppt"] == "MPPT1" and connection["mppt_status"] == "confirmed"
    assert connection["mppt_basis"] == "access_table"
    assert connection["terminal"] == "PV01" and connection["terminal_status"] == "confirmed"
    assert connection["mppt_source_ref"] == {
        "source_id": "main", "unit_id": "U1", "region_id": "T1", "page": 2,
        "coordinate_frame": "pdf_display_pt", "bbox": [10, 10, 20, 15]}
    assert connection["terminal_source_ref"] == {
        "source_id": "main", "unit_id": "U1", "region_id": "T1", "page": 2,
        "coordinate_frame": "pdf_display_pt", "bbox": [10, 16, 20, 21]}
    assert connection["count_source_ref"] == {
        "source_id": "main", "unit_id": "U1", "region_id": "T1", "page": 2,
        "coordinate_frame": "pdf_display_pt", "bbox": [10, 22, 20, 27]}
    assert "file" not in connection["mppt_source_ref"]
    assert "file" not in connection["count_source_ref"]
    assert connection["inverter_id"] == "INV-1"
    assert "inverter_source_ref" not in connection
    string = next(item for item in topology["strings"] if item["string_id"] == "Q1-01")
    assert string["declared_module_count"] == 2
    assert string["evidence_status"]["label"] == "inferred"
    assert string["label_match_evidence"] == manifest["labels"][0]["match_evidence"]
    labels = {item["string_id"]: item for item in manifest["labels"]}
    assert "mppt_source_ref" not in labels["Q1-01"]
    # The original row retains its own human/raw fields; topology carries only filtered locations.
    assert manifest["access_rows"][0]["mppt_source_ref"]["file"] == "/private/cell.pdf"


def test_access_locators_skip_corrected_fields_and_preserve_inferred_status():
    manifest = _wiring_manifest()
    rows = [
        {**_access_row("T1-Q1-Q1-01", "Q1-01", "Q1", "MPPT2", "PV01", 2, bbox=10),
         "corrected": {"mppt": "MPPT2"}, "correction_status": "confirmed"},
        {**_access_row("T1-Q1-Q1-02", "Q1-02", "Q1", "MPPT2", "PV02", 1, bbox=30),
         "corrected": {"count": 1}, "correction_status": "confirmed"},
    ]
    manifest["inventory"]["modules"] = _modules(6)
    manifest["labels"].append({
        "string_id": "Q1-03", "group_id": "Q1", "expected_count": 2,
        "label_text": "Q1-03(2)", "evidence": "Read original label Q1-03(2)",
        "source_ref": _ref("W1", page=1, bbox=[0, 0, 20, 20])})
    manifest["routes"][0]["ordered_module_ids"] = ["M1", "M2"]
    manifest["routes"][1]["ordered_module_ids"] = ["M3"]
    manifest["routes"].append({"string_id": "Q1-03", "route_id": "R3", "status": "inferred",
                               "ordered_module_ids": ["M4", "M5"],
                               "trace_evidence": ["Cable trace"],
                               "source_ref": _ref("W1", page=1, bbox=[0, 0, 20, 20])})
    rows.append({
        **_access_row("T1-Q1-Q1-03", "Q1-03", "Q1", "MPPT3", "PV03", 2, bbox=50),
        "corrected": {"string_id": "Q1-03"}, "correction_status": "inferred",
    })
    apply_region_access(manifest, [_access_table(rows)])
    topology = compile_manifest(manifest)
    connections = {item["string_id"]: item
                   for item in topology["electrical_topology"]["string_connections"]}
    strings = {item["string_id"]: item for item in topology["strings"]}

    corrected_mppt = connections["Q1-01"]
    assert "mppt_source_ref" not in corrected_mppt
    assert corrected_mppt["terminal_source_ref"]["bbox"] == [10, 16, 20, 21]
    assert corrected_mppt["count_source_ref"]["bbox"] == [10, 22, 20, 27]

    corrected_count = connections["Q1-02"]
    assert corrected_count["mppt_source_ref"]["bbox"] == [30, 10, 40, 15]
    assert corrected_count["terminal_source_ref"]["bbox"] == [30, 16, 40, 21]
    assert "count_source_ref" not in corrected_count

    inferred = connections["Q1-03"]
    assert inferred["mppt_status"] == "inferred"
    assert inferred["terminal_status"] == "inferred"
    assert inferred["mppt_basis"] == "access_row_inferred"
    assert inferred["mppt_source_ref"]["bbox"] == [50, 10, 60, 15]
    assert inferred["terminal_source_ref"]["bbox"] == [50, 16, 60, 21]
    assert inferred["count_source_ref"]["bbox"] == [50, 22, 60, 27]
    assert strings["Q1-03"]["evidence_status"]["mppt"] == "inferred"
    assert strings["Q1-03"]["evidence_status"]["terminal"] == "inferred"


def test_access_locator_requires_explicit_unique_row_and_valid_cell_evidence():
    row = _access_row("T1-Q1-Q1-01", "Q1-01", "Q1", "MPPT1", "PV01", 2, bbox=10)
    manifest = _wiring_manifest()
    manifest["inventory"]["modules"] = _modules(2)
    manifest["routes"] = manifest["routes"][:1]
    manifest["labels"] = manifest["labels"][:1]
    manifest["labels"][0].update({"mppt": "MPPT1", "mppt_status": "confirmed",
                                   "mppt_basis": "access_table", "terminal": "PV01",
                                   "terminal_status": "confirmed", "terminal_basis": "access_table",
                                   "electrical_assignment": {"status": "confirmed", "claims": [
                                       {"mppt": "MPPT1", "terminal": "PV01", "source_ref": row["source_ref"]}]}})
    manifest["access_rows"] = [row]
    connection = compile_manifest(manifest)["electrical_topology"]["string_connections"][0]
    assert "mppt_source_ref" not in connection
    assert "terminal_source_ref" not in connection
    assert "count_source_ref" not in connection

    # A unique claim still cannot attach a wrong basis or a value that disagrees with the row.
    unsafe = copy.deepcopy(manifest)
    unsafe["labels"][0]["electrical_assignment"]["claims"][0]["row_id"] = row["row_id"]
    unsafe["labels"][0]["mppt_basis"] = "drawing"
    unsafe["labels"][0]["terminal"] = "PV99"
    connection = compile_manifest(unsafe)["electrical_topology"]["string_connections"][0]
    assert "mppt_source_ref" not in connection
    assert "terminal_source_ref" not in connection

    file_only = copy.deepcopy(manifest)
    file_only["labels"][0]["electrical_assignment"]["claims"][0]["row_id"] = row["row_id"]
    file_only["access_rows"][0]["terminal_source_ref"] = {"file": "/private/cell.pdf"}
    file_only["labels"][0]["mppt_status"] = "unresolved"
    connection = compile_manifest(file_only)["electrical_topology"]["string_connections"][0]
    assert "mppt_source_ref" not in connection
    assert "terminal_source_ref" not in connection

    # A count disagreement clears the declared count and cannot keep a count-cell locator.
    count_conflict = _wiring_manifest()
    count_conflict["inventory"]["modules"] = _modules(2)
    count_conflict["routes"] = count_conflict["routes"][:1]
    count_conflict["labels"] = count_conflict["labels"][:1]
    apply_region_access(count_conflict, [_access_table([
        _access_row("T1-Q1-Q1-01", "Q1-01", "Q1", "MPPT1", "PV01", 3, bbox=10)])])
    topology = compile_manifest(count_conflict)
    connection = topology["electrical_topology"]["string_connections"][0]
    assert topology["strings"][0]["declared_module_count"] is None
    assert "count_source_ref" not in connection
    assert connection["mppt_source_ref"]["region_id"] == "T1"

    # Two labels claiming one row cannot both inherit its cells.
    shared = _wiring_manifest()
    shared["labels"].append({"string_id": "Q1-01@P2-1", "group_id": "Q1",
                             "expected_count": 2, "label_text": "Q1-01(2)",
                             "evidence": "Repeated view",
                             "source_ref": _ref("W1", page=1, bbox=[0, 0, 20, 20])})
    apply_region_access(shared, [_access_table([row])])
    topology = compile_manifest(shared)
    assert all("mppt_source_ref" not in item and "terminal_source_ref" not in item
               for item in topology["electrical_topology"]["string_connections"])

    # Two row IDs claimed by one label, or duplicate access_rows with the same row_id, are ambiguous.
    two_rows = _manifest_with_access()
    first_label = next(item for item in two_rows["labels"] if item["string_id"] == "Q1-01")
    first_label["electrical_assignment"]["claims"].append(
        {**first_label["electrical_assignment"]["claims"][0], "row_id": "T1-Q1-Q1-02"})
    connection = next(item for item in compile_manifest(two_rows)["electrical_topology"]["string_connections"]
                      if item["string_id"] == "Q1-01")
    assert "mppt_source_ref" not in connection
    assert "terminal_source_ref" not in connection
    for connection in compile_manifest(two_rows)["electrical_topology"]["string_connections"]:
        assert "mppt_source_ref" not in connection

    duplicated = _manifest_with_access()
    duplicated["access_rows"].append(dict(duplicated["access_rows"][0]))
    connection = next(item for item in compile_manifest(duplicated)["electrical_topology"]["string_connections"]
                      if item["string_id"] == "Q1-01")
    assert "mppt_source_ref" not in connection


def test_terminal_conflict_keeps_independent_mppt_and_count_locations():
    manifest = _wiring_manifest()
    rows = [
        _access_row("T1-Q1-Q1-01", "Q1-01", "Q1", "MPPT1", "PV01", 2, bbox=10),
        _access_row("T1-Q1-Q1-02", "Q1-02", "Q1", "MPPT2", "PV01", 1, bbox=30),
    ]
    apply_region_access(manifest, [_access_table(rows)])
    topology = compile_manifest(manifest)
    for connection in topology["electrical_topology"]["string_connections"]:
        assert connection["terminal"] is None
        assert connection["terminal_status"] == "unresolved"
        assert connection["terminal_basis"] == "terminal_conflict"
        assert "terminal_source_ref" not in connection
        assert connection["mppt_source_ref"]["region_id"] == "T1"
        assert connection["count_source_ref"]["region_id"] == "T1"


def test_cad_access_table_round_trip_keeps_drawing_handles_in_connection_locators(tmp_path):
    drawing = tmp_path / "table.dxf"
    document = ezdxf.new()
    layout = document.modelspace()
    for y in (0, 10, 20):
        layout.add_line((10, y), (30, y), dxfattribs={"layer": "grid"})
    for x in (10, 20):
        layout.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
    layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (15, 25)})
    layout.add_text("MPPT1", dxfattribs={"layer": "grid", "insert": (12, 15)})
    layout.add_text("INV1-01", dxfattribs={"layer": "grid", "insert": (14, 15)})
    layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (18, 15)})
    document.saveas(drawing)
    region = {"source_id": "main", "region_id": "T1", "layout": "Model",
              "bounds": [-5, -5, 40, 30],
              "access": {"access_table_layer": "grid", "access_text_layer": ["counts"],
                         "access_line_tolerance": 0.05, "inverter_group": {"INV1": "INV-7"}}}
    table = read_region_access(drawing, region)
    manifest = {
        "source": {"coordinate_frame": "drawing_xy", "regions": [
            {"source_id": "main", "region_id": "T1", "role": "access", "layout": "Model",
             "coordinate_frame": "drawing_xy", "bbox": [-5, -5, 40, 30]}]},
        "inventory": {"type": "explicit", "modules": _modules(2)},
        "labels": [{"string_id": "INV1-01", "group_id": "INV1", "expected_count": 2,
                    "label_text": "INV1-01(2)", "evidence": "Read original label INV1-01(2)",
                    "source_ref": _ref("W1", page=1, bbox=[0, 0, 20, 20])}],
        "routes": [{"string_id": "INV1-01", "route_id": "R1", "status": "traced",
                    "ordered_module_ids": ["M1", "M2"], "trace_evidence": ["Cable trace"],
                    "source_ref": _ref("W1", page=1, bbox=[0, 0, 20, 20])}],
        "unresolved": [],
    }
    apply_region_access(manifest, [table])
    connection = compile_manifest(manifest)["electrical_topology"]["string_connections"][0]
    assert connection["mppt_source_ref"]["layer"] == "grid"
    assert connection["mppt_source_ref"]["coordinate_frame"] == "drawing_xy"
    assert connection["mppt_source_ref"]["entity_handles"]
    assert connection["count_source_ref"]["layer"] == "counts"
    assert connection["count_source_ref"]["entity_handles"]
    assert "file" not in connection["mppt_source_ref"]


def test_two_page_pdf_pipeline_keeps_regions_and_cell_locations(tmp_path, monkeypatch):
    book = tmp_path / "book.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        document.new_page(width=140, height=90)
        document.save(book)
    monkeypatch.setattr(pipeline, "WORKSPACE", tmp_path)
    monkeypatch.setattr(pipeline, "RUNS", tmp_path / "runs")
    found = pipeline.discover("book.pdf")
    task = found["task_id"]
    views = {}
    for unit_id in ("P1", "P2"):
        pipeline.view_unit(task, unit_id)
        views[unit_id] = pipeline.read_artifact(task, "units")["views"][-1]["source_ref"]
    pipeline.classify_units(task, {
        "P1": {"roles": ["wiring"], "decision": "extract", "reason": "wiring"},
        "P2": {"roles": ["access"], "decision": "extract", "reason": "access table"},
    })
    config = {
        "mode": "pdf",
        "scope": {"regions": [{"pages": [1], "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)",
                      "match_distance_pt": 12, "match_margin_pt": 2},
        }},
        "calibration": {"access_tables": [{
            "page": 2, "source_ref": views["P2"],
            "columns": ["group_id", "mppt", "terminal", "string_id", "count"],
            "rows": [["Q1", "MPPT1", "PV02", "Q1-01", 2]],
        }]},
    }
    pipeline.extract(task, config)
    topology = pipeline.read_artifact(task, "topology")
    manifest = pipeline.read_artifact(task, "manifest")
    regions = topology["source"]["regions"]
    wiring = next(item for item in regions if item["region_id"] == "P1-R1")
    assert wiring["offset_x_pt"] == 0
    assert wiring["page_height_pt"] == 90
    assert wiring["unrotated_to_display"]
    access = next(item for item in regions if item["role"] == "access")
    assert access["bbox"] == views["P2"]["bbox"]
    assert access["coordinate_frame"] == "pdf_display_pt"
    assert all("file" not in item and "calibration" not in item for item in regions)
    connection = topology["electrical_topology"]["string_connections"][0]
    assert connection["mppt"] == "MPPT1"
    assert connection["terminal"] == "PV02"
    for key in ("mppt_source_ref", "terminal_source_ref", "count_source_ref"):
        assert connection[key]["page"] == 2
        assert connection[key]["coordinate_frame"] == "pdf_display_pt"
        assert "file" not in connection[key]
    string = topology["strings"][0]
    assert string["declared_module_count"] == 2
    assert string["evidence_status"]["label"] == "confirmed"
    assert "label_match_evidence" not in string
    assert manifest["access_rows"][0]["row_id"]


def test_large_source_region_list_compacts_detail_while_keeping_used_regions():
    manifest = _manifest_with_access()
    padding = [{"source_id": "main", "unit_id": "U1", "region_id": f"extra-{index}",
                "role": "wiring", "page": 1, "coordinate_frame": "drawing_xy",
                "bounds": [index, 0, index + 100, 100],
                "bounds_pt": [index, 0, index + 100, 100]}
               for index in range(260)]
    manifest["source"]["regions"].extend(padding)
    topology = compile_manifest(manifest)
    assert json_size(topology) > STRING_DETAIL_BUDGET
    detail = string_detail(topology, "topology", "Q1-01", None)
    assert detail["source_scope"] == "string_refs"
    assert {item["region_id"] for item in detail["source"]["regions"]} == {"W1", "T1"}
    assert all("file" not in item and "calibration" not in item
               for item in detail["source"]["regions"])
    assert detail["strings"][0]["label_match_evidence"] == manifest["labels"][0]["match_evidence"]
    assert detail["strings"][0]["evidence_status"]["label"] == "inferred"
    connection = detail["electrical_topology"]["string_connections"][0]
    assert connection["mppt_source_ref"]["region_id"] == "T1"
    assert connection["terminal_source_ref"]["region_id"] == "T1"
    assert connection["count_source_ref"]["region_id"] == "T1"


def test_preview_and_published_pages_and_downloads_keep_sources_and_inference(tmp_path):
    from test_preview_storage import _memory_storage

    manifest = _manifest_with_access()
    topology = compile_manifest(manifest)
    expected_evidence = manifest["labels"][0]["match_evidence"]
    task_id = "a" * 32
    job_id = "job-topology-sources-1"
    root = tmp_path / job_id
    task_root = root / "runs" / task_id
    documents = {
        "result": {"status": "completed", "task_id": task_id,
                   "topology_summary": topology["summary"]},
        "topology": topology,
        "issues": {"issues": [], "open": 0, "unresolved": 0},
    }
    for role, document in documents.items():
        path = task_root / ARTIFACT_PATHS[role]
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document), encoding="utf-8")
    (root / "selection.json").write_text(json.dumps({"tool": "extract"}), encoding="utf-8")
    (root / "workspace_revision.json").write_text(json.dumps({"revision": 3}), encoding="utf-8")

    storage = _memory_storage()
    preview_index = storage.save_work(job_id, root, preview_task_id=task_id, preview_revision=3)
    preview_pages = [storage.preview(job_id, preview_index, page=page, page_size=1)
                     for page in (1, 2)]
    assert preview_pages[0]["has_more"] is True
    assert preview_pages[1]["has_more"] is False
    for page in preview_pages:
        assert {item["region_id"] for item in page["topology"]["source"]["regions"]} == {"W1", "T1"}
    assert preview_pages[0]["records"][0]["string"]["label_match_evidence"] == expected_evidence
    assert preview_pages[0]["records"][0]["connection"]["mppt_source_ref"]["region_id"] == "T1"
    assert "label_match_evidence" not in preview_pages[1]["records"][0]["string"]
    preview_download = json.loads(storage.download_preview(job_id, preview_index))
    assert preview_download["topology"]["strings"][0]["label_match_evidence"] == expected_evidence
    assert preview_download["topology"]["source"]["regions"] == topology["source"]["regions"]
    assert preview_download["topology"]["electrical_topology"]["string_connections"][0][
        "count_source_ref"]["region_id"] == "T1"

    delivery = {
        "version": "sources-v1", "status": "completed",
        "decision": {"reason": "source regression"}, "provenance": {"tool": "test"},
        "input_hashes": {}, "scope": {}, "settings": {},
        "result": {"status": "completed", "topology_summary": topology["summary"]},
        "topology": topology, "manifest": manifest,
        "issues": {"issues": [], "open": 0, "unresolved": 0},
        "labels": manifest["labels"],
    }
    published = storage.publish(job_id, delivery)
    result_pages = [storage.result(job_id, published, page=page, page_size=1) for page in (1, 2)]
    for page in result_pages:
        assert {item["region_id"] for item in page["topology"]["source"]["regions"]} == {"W1", "T1"}
    assert result_pages[0]["records"][0]["string"]["label_match_evidence"] == expected_evidence
    assert result_pages[0]["records"][0]["connection"]["terminal_source_ref"]["region_id"] == "T1"
    assert "label_match_evidence" not in result_pages[1]["records"][0]["string"]
    downloaded = json.loads(storage.download(job_id, published))
    assert downloaded["topology"] == topology


def test_merge_manifests_preserves_region_conversion_fields_for_compilation():
    first = _wiring_manifest()
    second = _wiring_manifest()
    second["source"].update(region_id="W2", page=2, unit_id="U2")
    second["source"]["regions"] = [
        {**second["source"]["regions"][0], "region_id": "W2", "unit_id": "U2", "page": 2,
         "offset_x_pt": 50, "page_height_pt": 600.0, "physical_id": "roof-b"}]
    for route in second["routes"]:
        route["source_ref"] = {**route["source_ref"], "region_id": "W2", "page": 2, "unit_id": "U2"}
    for label in second["labels"]:
        label["string_id"] += "@W2"
        label["source_ref"] = {**label["source_ref"], "region_id": "W2", "page": 2, "unit_id": "U2"}
    for route in second["routes"]:
        route["string_id"] += "@W2"
    merged, _ = merge_manifests([first, second])
    topology = compile_manifest(merged)
    regions = {item["region_id"]: item for item in topology["source"]["regions"]}
    assert set(regions) == {"W1", "W2"}
    assert regions["W1"]["offset_x_pt"] == 0
    assert regions["W2"]["offset_x_pt"] == 50
    assert regions["W2"]["page_height_pt"] == 600.0
    assert regions["W2"]["unrotated_to_display"] == [1, 0, 0, 1, 0, 0]
    assert all("file" not in item and "calibration" not in item for item in regions.values())
