import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ezdxf
import pymupdf
from PIL import Image

from pv_topology import tools
from pv_topology.tools.evidence import _nonoverlay_view_matches, _validate_evidence
from pv_topology.topology.compile import read_json, write_json


def wiring_pdf(path, *, code="Q1-01"):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), f"{code}(2)", fontsize=8)
        page.insert_text((19, 47), "+", fontsize=8)
        page.insert_text((86, 47), "-", fontsize=8)
        doc.save(path)


def two_page_pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        page.insert_text((19, 47), "+", fontsize=8)
        page.insert_text((86, 47), "-", fontsize=8)
        doc.new_page(width=140, height=90)
        doc.save(path)


def unlabeled_pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        doc.save(path)


def wiring_config():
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


def access_table_pdf(path, title="逆变器接入表格", group="UNIT4", mppt="MPPT7"):
    with pymupdf.open() as document:
        page = document.new_page(width=220, height=200)
        for text, x, y in [(title, 5, 10), (group, 12, 20), ("MPPT编号", 5, 35), ("MPPT端子编号", 5, 47),
                           ("组串编号", 5, 58), ("组串块数", 5, 69), (mppt, 55, 35), ("2", 55, 47),
                           ("11", 55, 58), ("12", 55, 69)]:
            page.insert_text((x, y), text, fontsize=6, fontname="china-s")
        cell = next(word for word in page.get_text("words") if word[4] == mppt)
        centre = (cell[1] + cell[3]) / 2
        for x in (cell[0] - 3, cell[2] + 3):
            page.draw_rect(pymupdf.Rect(x, centre - 2, x + 0.2, centre + 2), fill=(0, 0, 0), color=None)
        document.save(path)


def access_config(**extra):
    return {"row_tolerance_pt": 6, "column_tolerance_pt": 8, "inverter_id_pattern": r"UNIT[0-9]+", **extra}


def manual_manifest():
    return {
        "source": {"name": "manual.pdf", "coordinate_frame": "drawing_xy",
                   "inverter_groups": [{"group_id": "A", "inverter_id": "INV-A"}]},
        "inventory": {"type": "explicit", "modules": [
            {"module_id": "M1", "bbox": [0, 0, 10, 4]},
            {"module_id": "M2", "bbox": [20, 0, 30, 4]},
        ]},
        "labels": [{"string_id": "A-01", "group_id": "A", "expected_count": 2,
                    "label_text": "A-01(2)", "electrical_assignment": {"mppt": "MPPT1"}}],
        "routes": [{"string_id": "A-01", "status": "traced",
                    "ordered_module_ids": ["M1", "M2"]}],
        "unresolved": [],
    }


def wiring_dxf(path):
    doc = ezdxf.new()
    model = doc.modelspace()
    for x in (0, 10):
        model.add_lwpolyline([(x, 0), (x + 8, 0), (x + 8, 4), (x, 4)], close=True, dxfattribs={"layer": "MOD"})
    model.add_lwpolyline([(2, 2), (16, 2)], dxfattribs={"layer": "WIRE"})
    model.add_text("A-01(2)", dxfattribs={"layer": "TXT", "insert": (4, 6), "height": 1.5})
    doc.saveas(path)


def cad_config():
    return {"mode": "cad_polyline",
            "scope": {"regions": [{"layout": "Model", "bounds": [-2, -2, 20, 10], "parameters": "p"}]},
            "parameters": {"p": {"module_layer": "MOD", "wire_layer": "WIRE", "label_layer": ["TXT"]}}}


def view_and_classify(store, task, units):
    views = {}
    for unit_id, item in units.items():
        tools.view_unit(store, task, unit_id)
        views[unit_id] = tools.read_artifact(store, task, "units")["views"][-1]["source_ref"]
        item.setdefault("reason", "synthetic drawing review")
    summary = tools.classify_units(store, task, units)
    summary["view_refs"] = views
    return summary


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = tools.TaskStore(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_pdf_extraction_writes_topology(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        view_and_classify(self.store, found["task_id"], {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = tools.extract(self.store, found["task_id"], wiring_config())
        self.assertEqual(result["status"], "needs_correction")
        self.assertGreater(result["open_issues"], 0)
        topology = tools.read_artifact(self.store, found["task_id"], "topology")
        self.assertEqual(topology["summary"]["module_count"], 2)
        self.assertEqual(topology["summary"]["string_count"], 1)
        string = topology["strings"][0]
        self.assertEqual(string["string_id"], "Q1-01")
        self.assertEqual(len(string["ordered_module_ids"]), 2)
        self.assertEqual(string["edges"], [[string["ordered_module_ids"][0], string["ordered_module_ids"][1]]])
        self.assertNotIn("sha256", topology["source"])
        manifest = tools.read_artifact(self.store, found["task_id"], "manifest")
        region = read_json(
            self.store.runs / found["task_id"] / "regions/P1-R1/extraction.json")["manifest"]
        region_module = region["inventory"]["modules"][0]
        manifest_module = manifest["inventory"]["modules"][0]
        topology_module = next(iter(topology["modules"].values()))
        height = tools.read_artifact(self.store, found["task_id"], "discovery")["pages"][0]["bounds_pt"][3]
        xs, ys = zip(*(point[:2] for point in topology_module["polygon"]))
        self.assertEqual(
            (region["source"].get("coordinate_frame"), manifest["source"].get("coordinate_frame"),
             topology["source"].get("coordinate_frame")),
            ("drawing_xy", "drawing_xy", "drawing_xy"))
        self.assertEqual(
            (region_module["source_ref"].get("coordinate_frame"),
             manifest_module["source_ref"].get("coordinate_frame"),
             topology_module["source_ref"].get("coordinate_frame")),
            ("pdf_display_pt", "pdf_display_pt", "pdf_display_pt"))
        self.assertEqual(topology_module["source_ref"]["bbox"],
                         [min(xs), height - max(ys), max(xs), height - min(ys)])

    def test_manual_manifest_skips_extraction(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        view_and_classify(self.store, found["task_id"], {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, found["task_id"], {"mode": "manual_pdf", "manifest": manual_manifest()})
        topology = tools.read_artifact(self.store, found["task_id"], "topology")
        self.assertEqual(topology["summary"]["assigned_module_count"], 2)
        self.assertEqual(topology["strings"][0]["module_count"], 2)
        self.assertEqual(tools.read_artifact(self.store, found["task_id"], "result")["status"], "needs_correction")

    def test_grid_manifest_uses_station_merger_and_keeps_gaps(self):
        from test_minimal_compile import gap_manifest

        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": gap_manifest()})
        self.assertEqual(result["merge"]["duplicate_routes"], 0)
        string, = tools.read_artifact(self.store, task, "topology")["strings"]
        self.assertEqual(string["missing_module_ids"], ["R01C03"])
        self.assertEqual(string["edges"], [["R01C01", "R01C02"]])

    def test_cad_extraction_orders_members(self):
        wiring_dxf(self.root / "probe.dxf")
        found = tools.discover(self.store, "probe.dxf")
        view_and_classify(self.store, found["task_id"], {"L1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, found["task_id"], cad_config())
        topology = tools.read_artifact(self.store, found["task_id"], "topology")
        self.assertEqual(topology["summary"]["module_count"], 2)
        string = topology["strings"][0]
        self.assertEqual(string["string_id"], "A-01")
        self.assertEqual(len(string["ordered_module_ids"]), 2)
        self.assertEqual(len(string["edges"]), 1)
        manifest = tools.read_artifact(self.store, found["task_id"], "manifest")
        module = next(iter(topology["modules"].values()))
        self.assertEqual(
            (manifest["source"].get("coordinate_frame"), topology["source"].get("coordinate_frame"),
             module["source_ref"].get("coordinate_frame")),
            ("drawing_xy", "drawing_xy", "drawing_xy"))

    def test_units_can_be_classified_and_viewed(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        task = found["task_id"]
        self.assertEqual([unit["unit_id"] for unit in found["units"]], ["P1"])
        data, meta = tools.view_unit(self.store, task, "P1")
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertEqual(meta["page"], 1)
        view, = tools.read_artifact(self.store, task, "units")["views"]
        self.assertEqual(view, {"unit_id": "P1", "source_ref": meta["source_ref"],
                                "full": True, "overlay": False})
        summary = tools.classify_units(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}})
        self.assertEqual(summary["extract"], 1)
        ledger = tools.read_artifact(self.store, task, "units")
        self.assertEqual(ledger["decisions"]["P1"]["decision"], "extract")

    def test_cad_crop_receipt_and_ledger_keep_actual_bounds_precision(self):
        wiring_dxf(self.root / "plan.dxf")
        task = tools.discover(self.store, "plan.dxf")["task_id"]
        bounds = [0.123456, -0.654321, 10.987654, 4.321098]
        _, meta = tools.view_unit(self.store, task, "L1", bbox=bounds)
        self.assertEqual(meta["bounds"], bounds)
        self.assertEqual(meta["source_ref"]["bbox"], bounds)
        ledger = tools.read_artifact(self.store, task, "units")
        self.assertEqual(ledger["views"][-1]["source_ref"]["bbox"], bounds)
        self.assertTrue(_nonoverlay_view_matches(ledger, meta["source_ref"]))

    def test_partial_or_overlay_views_do_not_classify_unit(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        tools.classify_units(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                              "reason": "module array"}})
        tools.view_unit(self.store, task, "P1", bbox=[0, 0, 1, 1])
        local, = tools.read_artifact(self.store, task, "units")["views"]
        self.assertFalse(local["full"])
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["pending_units"], ["P1"])

        tools.view_unit(self.store, task, "P1", overlay=True)
        overlay = tools.read_artifact(self.store, task, "units")["views"][-1]
        self.assertTrue(overlay["overlay"])
        self.assertTrue(overlay["full"])
        tools.classify_units(self.store, task, {"P1": {"reason": "overlay inspected"}})
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["pending_units"], ["P1"])

        tools.view_unit(self.store, task, "P1")
        tools.classify_units(self.store, task, {"P1": {"reason": "full original inspected"}})
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["pending_units"], [])

    def test_units_drive_pdf_extraction(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        task = found["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = tools.extract(self.store, task, config)
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["status"], "needs_correction")
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        self.assertEqual(result["topology_summary"]["series_edge_count"], 1)

    def test_units_drive_cad_extraction(self):
        wiring_dxf(self.root / "probe.dxf")
        found = tools.discover(self.store, "probe.dxf")
        task = found["task_id"]
        view_and_classify(self.store, task, {"L1": {"roles": ["wiring"], "decision": "extract"}})
        config = cad_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "p"}
        result = tools.extract(self.store, task, config)
        self.assertEqual(result["units"], ["L1"])
        self.assertEqual(result["unit_results"]["L1"]["status"], "done")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        self.assertEqual(result["topology_summary"]["string_count"], 1)
        self.assertEqual(result["topology_summary"]["series_edge_count"], 1)

    def test_unit_manual_labels_replace_native_text(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        task = found["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                        "labels": [{"id": "A-01", "bbox": [34, 35, 60, 42], "count": 2}]}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = tools.extract(self.store, task, config)
        self.assertEqual(result["status"], "needs_correction")
        topology = tools.read_artifact(self.store, task, "topology")
        self.assertEqual(topology["strings"][0]["string_id"], "A-01")
        self.assertEqual(topology["strings"][0]["label_text"], "A-01")
        self.assertEqual(topology["strings"][0]["group_id"], "A")
        self.assertEqual(topology["summary"]["strings_with_inverter"], 0)
        self.assertEqual(topology["relations"]["string_connections"][0]["inverter"]["status"], "unresolved")

    def test_unlabeled_routes_get_label_candidates(self):
        unlabeled_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        task = found["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = tools.extract(self.store, task, config)
        self.assertEqual(result["label_candidates"], 1)
        candidates = tools.read_artifact(self.store, task, "labels")
        self.assertEqual(len(candidates["P1"]), 1)
        self.assertEqual(len(candidates["P1"][0]["bbox"]), 4)
        self.assertTrue(candidates["P1"][0]["route_id"])

    def test_partial_unit_failure_is_reported(self):
        two_page_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        task = found["task_id"]
        view_and_classify(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract"},
            "P2": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = tools.extract(self.store, task, config)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")
        self.assertEqual(result["unit_results"]["P2"]["status"], "failed")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        topology = tools.read_artifact(self.store, task, "topology")
        self.assertTrue(any(item.get("reason") == "unit_failed" for item in topology["unresolved"]))
        failure, = [item for item in topology["unresolved"] if item["type"] == "unit_failed"]
        with self.assertRaisesRegex(ValueError, "evidence question"):
            tools.extract(self.store, task, {"corrections": [
                {"type": "unresolved", "issue_id": failure["issue_id"], "reason": "empty sheet",
                 "checked_refs": [{"unit_id": "P2"}]}]})
        self.assertEqual(tools.read_artifact(self.store, task, "result")["status"], "failed")

    def test_reference_access_is_classified_and_read_separately(self):
        wiring_pdf(self.root / "book.pdf")
        wiring_dxf(self.root / "table.dxf")
        found = tools.discover(self.store, "book.pdf", {"table": "table.dxf"})
        task = found["task_id"]
        self.assertEqual(found["units"][1]["source_ref"]["source_id"], "table")
        view_and_classify(self.store, task, {"ref1-L1": {"roles": ["access"], "decision": "reference",
                                             "access": {"access_table_layer": "01"}}})
        table = {"region_id": "ref1-L1-R1", "rows": [{"row_id": "ref1-L1-R1-INV1-INV1-01", "string_id": "INV1-01",
                                                     "group_id": "INV1"}]}
        with patch("pv_topology.extract.region_extraction.read_region_access", return_value=table) as read, patch("pv_topology.extract.access.region.apply_region_access") as join:
            tools.extract(self.store, task, wiring_config(), join=join)
        drawing, region = read.call_args.args
        self.assertEqual(drawing, self.root / "table.dxf")
        self.assertEqual(region["layout"], "Model")
        self.assertEqual(region["access"]["access_table_layer"], "01")
        join.assert_called_once()

    def test_access_region_result_exposes_nonblocking_table_bounds_review(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        task = found["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring", "access"], "decision": "extract",
                                        "access": {"title": "直流配置表", "data_x_bounds_pt": [0, 10]}}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        config["calibration"] = {"access_tables": [{"page": 1, "row_tolerance_pt": 1, "column_tolerance_pt": 3}]}
        review = [{"group_id": "UNIT4", "table_bounds": [0, -2, 50, 20],
                   "selected_bounds": [0, 0, 50, 20],
                   "description": "Table bounds extend beyond the selected access region; review the table scope."}]
        table = {"region_id": "P1-R2", "rows": [], "table_bounds_review": review}
        with patch("pv_topology.extract.region_extraction.read_region_access", return_value=table), patch("pv_topology.extract.access.region.apply_region_access") as join:
            result = tools.extract(self.store, task, config, join=join)
        self.assertEqual(result["region_results"]["P1-R2"]["table_bounds_review"], review)
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        self.assertFalse(any(item["type"] == "table_bounds_review" for item in issues))

    def test_pdf_units_merge_access_specs(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        task = found["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring", "access"], "decision": "extract",
                                        "access": {"title": "直流配置表", "data_x_bounds_pt": [0, 10]}}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        with self.assertRaisesRegex(ValueError, "P1-R2.*row_tolerance_pt"):
            tools.extract(self.store, task, config)
        self.assertFalse((self.store.runs / task / "regions").exists())
        config["calibration"] = {"access_tables": [{"page": 1, "row_tolerance_pt": 1, "column_tolerance_pt": 3}]}
        table = {"region_id": "P1-R2", "rows": [{"row_id": "P1-R2-Q1-Q1-01", "string_id": "Q1-01",
                                                "group_id": "Q1"}]}
        with patch("pv_topology.extract.region_extraction.read_region_access", return_value=table) as read, patch("pv_topology.extract.access.region.apply_region_access") as join:
            result = tools.extract(self.store, task, config, join=join)
        self.assertEqual(read.call_args.args[1]["page"], 1)
        self.assertEqual(read.call_args.args[1]["access"]["title"], "直流配置表")
        self.assertEqual(len(join.call_args.args[0]["routes"]), 1)
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["duplicates"], [])
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")

    def test_overview_counts_prompt_review_without_dropping_independent_roofs(self):
        with pymupdf.open() as document:
            for number, count in enumerate((24, 12, 12), 1):
                page = document.new_page(width=680, height=100)
                for index in range(count):
                    left = 20 + index * 26
                    page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((15, 45), (20 + count * 26, 45), color=(0, .5, 0), width=.65)
                page.insert_text((24, 41), f"A-{number:02d}({count})", fontsize=8)
            document.save(self.root / "roofs.pdf")
        task = tools.discover(self.store, "roofs.pdf")["task_id"]
        summary = view_and_classify(self.store, task, {unit: {"decision": "extract", "roles": ["wiring"]}
                                           for unit in ("P1", "P2", "P3")})
        self.assertEqual(summary["overlap_review"], {"overview": "P1", "outline_counts": {"P1": 24, "P2": 12, "P3": 12}})
        self.assertEqual(summary["duplicate_of"], {})
        self.assertEqual(tools.extract(self.store, task)["topology_summary"]["module_count"], 48)
        reference = tools.classify_units(self.store, task, {"P1": {"decision": "reference", "roles": ["drawing"]}})
        self.assertEqual(reference["overlap_review"], summary["overlap_review"])
        self.assertEqual(reference["wiring_units"], ["P2", "P3"])
        self.assertEqual(reference["duplicate_of"], {})
        self.assertEqual(tools.extract(self.store, task)["topology_summary"]["module_count"], 24)
        duplicate = tools.classify_units(self.store, task, {"P1": {"duplicate_of": "P2"}})
        self.assertNotIn("overlap_review", duplicate)
        reviewed = tools.classify_units(self.store, task, {
            "P1": {"decision": "extract", "roles": ["wiring"], "duplicate_of": None},
            "P2": {"decision": "reference", "duplicate_of": "P1"},
            "P3": {"decision": "reference", "duplicate_of": "P1"}})
        self.assertNotIn("overlap_review", reviewed)
        self.assertEqual(reviewed["wiring_units"], ["P1"])

    def test_duplicate_sheet_keeps_both_sources_but_one_circuit(self):
        wiring_pdf(self.root / "one.pdf")
        with pymupdf.open(self.root / "one.pdf") as document:
            document.fullcopy_page(0)
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        config = wiring_config()
        config["scope"]["regions"][0]["pages"] = [1, 2]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"},
                                 "P2": {"roles": ["wiring"], "decision": "extract"}})
        result = tools.extract(self.store, task, config)
        manifest = tools.read_artifact(self.store, task, "manifest")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        self.assertEqual(result["topology_summary"]["string_count"], 1)
        self.assertEqual(result["merge"]["duplicate_routes"], 1)
        self.assertEqual(result["module_check"]["string_total"], 2)
        self.assertEqual(len(manifest["source"]["regions"]), 2)

    def test_scanned_sheet_requires_review_or_raster_parameters(self):
        wiring_pdf(self.root / "vector.pdf")
        with pymupdf.open(self.root / "vector.pdf") as document:
            pixmap = document[0].get_pixmap(matrix=pymupdf.Matrix(4, 4))
            page = document.new_page(width=140, height=90)
            page.insert_image(page.rect, pixmap=pixmap)
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        summary = view_and_classify(self.store, task, {unit: {"roles": ["wiring"], "decision": "extract"} for unit in ("P1", "P2")})
        self.assertEqual(summary["scan_review"], ["P2"])
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P2"])
        self.assertEqual(list(result["region_results"]), ["P1-R1"])
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        issue, = [entry for entry in issues if entry["type"] == "unclassified"]
        self.assertIn("raster_wiring", issue["description"])
        self.assertFalse(issue["can_defer"])
        tools.classify_units(self.store, task, {"P2": {"roles": ["system"], "decision": "reference",
                                              "reason": "connection diagram"}})
        reviewed = tools.extract(self.store, task)
        self.assertEqual(reviewed["pending_units"], [])
        self.assertTrue(reviewed["region_results"]["P1-R1"]["reused"])
        tools.classify_units(self.store, task, {"P2": {"roles": ["wiring"], "decision": "extract",
                                              "reason": "scanned array"}})
        scan = {"raster_wiring": {"component_bounds_pt": [20, 30, 95, 65], "component_size_pt": [[18, 22], [8, 12]],
                                  "ink_threshold": 240, "port_bounds_pt": [100, 10, 130, 70], "port_max_gap_pt": 1,
                                  "port_ink_threshold": 160, "port_arm_min_pt": 2, "port_min_height_pt": 6,
                                  "port_text_offsets_pt": [1, 10]},
                "label": {"style": "outlined_text", "id_pattern": "(Q1-01)", "raster_outline_bounds_pt": [0, 0, 20, 20],
                          "glyph_height_pt": [4, 10], "baseline_tolerance_pt": 1, "character_gap_pt": 2}}
        configured = tools.extract(self.store, task, {"parameters": {"scan": scan}, "unit_parameters": {"P2": "scan"},
                                             "calibration": {"glyph_distance": 0.1}})
        self.assertEqual(configured["pending_units"], [])
        self.assertEqual(configured["region_results"]["P2-R1"]["modules"], 2)

    def test_crosshatched_opening_exclusion_needs_both_geometry_and_printed_count(self):
        for name, opening, printed, accepted in (("match", True, 2, True), ("count", True, 3, False),
                                                 ("shape", False, 2, False)):
            with self.subTest(name=name), pymupdf.open() as doc:
                page = doc.new_page(width=140, height=90)
                for x in (32, 60, 90, 90):
                    page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
                for x in range(91, 109):
                    page.draw_line((x, 42), (x + 1, 43))
                    page.draw_line((x, 46), (x + 1, 45))
                page.draw_rect((90.25, 40.25, 109.75, 49.75))
                if opening:
                    page.draw_rect((92, 42, 98, 48), fill=(1, 1, 1))
                page.draw_line((25, 45), (115, 45), color=(0, .5, 0), width=.65)
                page.insert_text((34, 41), f"Q1-01({printed})", fontsize=8)
                doc.save(self.root / f"{name}.pdf")
                task = tools.discover(self.store, f"{name}.pdf")["task_id"]
                view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
                result = tools.extract(self.store, task)
                region = result["region_results"]["P1-R1"]
                if not accepted:
                    self.assertEqual(region["status"], "needs_correction")
                    self.assertEqual(len(region["outline_review"]), 1)
                    continue
                self.assertEqual(region["status"], "done")
                self.assertEqual(region["modules"], 2)
                excluded, = region["parameters"]["module"]["exclude_outlines"]
                self.assertEqual(len(excluded["seqnos"]), 2)
                self.assertEqual(excluded["source_ref"]["bbox"], [90, 40, 110, 50])
                manifest = self.store.read_artifact(task, "manifest")
                self.assertEqual(len(manifest["routes"][0]["ordered_module_ids"]), 2)
                self.assertTrue(tools.extract(self.store, task)["region_results"]["P1-R1"]["reused"])

    def test_marked_outline_stays_out_of_totals_until_reviewed(self):
        wiring_pdf(self.root / "source.pdf")
        with pymupdf.open(self.root / "source.pdf") as document:
            document.fullcopy_page(0)
            page = document[1]
            page.draw_rect((90, 40, 110, 50), color=(.4, .4, .4))
            for left in range(91, 109):
                page.draw_line((left, 42), (left + 1, 43))
                page.draw_line((left, 46), (left + 1, 45))
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {unit: {"roles": ["wiring"], "decision": "extract"} for unit in ("P1", "P2")})
        result = tools.extract(self.store, task)
        review = result["region_results"]["P2-R1"]
        self.assertEqual(review["status"], "needs_correction")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        marked, = review["outline_review"]
        self.assertEqual(marked["source_ref"]["bbox"], [90, 40, 110, 50])
        previous = {path: path.read_bytes() for path in (self.store.runs / task).rglob("*.json")}
        with self.assertRaisesRegex(ValueError, "P2-R1.*seqnos"):
            tools.extract(self.store, task, {"unit_bounds": {"P1": [1, 1, 50, 50]},
                                    "outline_reviews": {"P2-R1": [{"seqnos": [999], "reason": "wrong"}]}})
        self.assertEqual({path: path.read_bytes() for path in (self.store.runs / task).rglob("*.json")},
                         previous)
        exclusions = [{"seqnos": marked["source_ref"]["seqnos"], "reason": "roof opening"}]
        corrected = tools.extract(self.store, task, {"outline_reviews": {"P2-R1": exclusions}})
        self.assertTrue(corrected["region_results"]["P1-R1"]["reused"])
        self.assertEqual(corrected["region_results"]["P2-R1"]["modules"], 2)
        options = corrected["region_results"]["P2-R1"]["parameters"]
        self.assertEqual(options["module"].pop("exclude_outlines"), exclusions)
        self.assertEqual(options, review["parameters"])
        self.assertTrue(tools.extract(self.store, task)["region_results"]["P2-R1"]["reused"])

    def test_automatic_outlines_without_routes_require_calibration(self):
        with pymupdf.open() as document:
            page = document.new_page(width=140, height=90)
            for left in (32, 60):
                page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4))
            page.draw_rect((10, 10, 120, 80), color=(0, 0, 1))
            page.draw_line((25, 20), (84, 20), color=(0, .5, 0))
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = tools.extract(self.store, task)
        self.assertEqual(result["region_results"]["P1-R1"]["status"], "needs_correction")
        record = read_json(self.store.runs / task / "regions/P1-R1/extraction.json")
        self.assertEqual(len(record["manifest"]["inventory"]["modules"]), 2)
        self.assertFalse(tools.extract(self.store, task)["region_results"]["P1-R1"]["reused"])

    def test_partial_scope_cannot_claim_delivery(self):
        two_page_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        first = tools.extract(self.store, task)
        self.assertEqual(first["status"], "needs_classification")
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P2"])
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        view_and_classify(self.store, task, {"P2": {"decision": "ignore", "roles": [], "reason": "blank"}})
        with self.assertRaisesRegex(ValueError, "not been produced"):
            tools.read_artifact(self.store, task, "result")
        resumed = tools.extract(self.store, task)
        self.assertEqual(resumed["status"], "needs_correction")
        self.assertTrue(resumed["region_results"]["P1-R1"]["reused"])

    def test_explicit_scope_and_classification_have_the_same_station_result(self):
        wiring_pdf(self.root / "book.pdf")
        explicit = tools.discover(self.store, "book.pdf")["task_id"]
        classified = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, explicit, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, explicit, wiring_config())
        view_and_classify(self.store, classified, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, classified, {"parameters": wiring_config()["parameters"]})
        for role in ("manifest", "topology", "issues"):
            self.assertEqual(tools.read_artifact(self.store, explicit, role), tools.read_artifact(self.store, classified, role))

    def test_equal_scores_with_different_geometry_need_review(self):
        with pymupdf.open() as document:
            page = document.new_page(width=140, height=90)
            for offset, shade in ((0, .4), (60, .8)):
                for left in (12, 38):
                    page.draw_rect((left + offset, 40, left + offset + 20, 50), color=(shade,) * 3, width=.4)
            page.draw_line((10, 45), (121, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"decision": "extract", "roles": ["wiring"]}})
        result = tools.extract(self.store, task)
        self.assertEqual(result["status"], "needs_correction")
        problem, = [entry for entry in tools.read_artifact(self.store, task, "issues")["issues"]
                    if entry["type"] == "ambiguous_calibration"]
        first, second = problem["candidates"]
        self.assertEqual(first["score"], second["score"])
        self.assertNotEqual(first["sample_paths"], second["sample_paths"])
        self.assertEqual(problem["source_ref"]["unit_id"], "P1")

    def test_label_electrical_and_evidence_review_reuse_original_route(self):
        unlabeled_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        tools.extract(self.store, task, wiring_config())
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        missing, = [item for item in issues if item["type"] == "missing_label"]
        target = {key: missing[key] for key in ("region_id", "route_id")}
        view = missing["source_ref"]
        image, meta = tools.view_unit(self.store, task, view["unit_id"], view["bbox"], overlay=True)
        self.assertTrue(meta["overlay"])
        self.assertTrue(image.startswith(b"\x89PNG"))
        with patch("pv_topology.extract.region_extraction.prepare_pdf", side_effect=AssertionError("geometry rerun")):
            result = tools.extract(self.store, task, {"corrections": [
                {**target, "type": "label", "string_id": "INV-A-03", "count": 2, "bbox": [35, 36, 65, 40]}]})
            self.assertEqual(result["label_candidates"], 0)
            self.assertTrue(result["region_results"]["P1-R1"]["reused"])
            remaining = tools.read_artifact(self.store, task, "issues")["issues"]
            self.assertTrue(remaining)
            self.assertFalse({"missing_label", "no_labels"} & {item["type"] for item in remaining})
            deferred = [{"type": "unresolved", "issue_id": item["issue_id"], "reason": "No table on sheet",
                         "checked_refs": [views["P1"]]} for item in remaining]
            self.assertEqual(tools.extract(self.store, task, {"corrections": deferred})["status"], "completed_with_unresolved")
            final = tools.extract(self.store, task, {"corrections": [
                {**target, "type": "electrical", "inverter_id": "INV-A", "mppt": "MPPT1",
                 "terminal": "PV1", "basis": "Explicit connection shown on drawing",
                 "source_ref": views["P1"]}]})
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["relations"]["mppt"]["confirmed"], 1)
        self.assertEqual(tools.read_artifact(self.store, task, "topology")["strings"][0]["string_id"], "INV-A-03")

    def test_evidence_must_reference_a_full_viewed_unit(self):
        unlabeled_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        tools.extract(self.store, task, wiring_config())
        issue = next(item for item in tools.read_artifact(self.store, task, "issues")["issues"] if item["can_defer"])
        deferred = {"type": "unresolved", "issue_id": issue["issue_id"], "reason": "No readable table",
                    "checked_refs": [{"unit_id": "P999"}]}
        with self.assertRaisesRegex(ValueError, "checked_refs.*P999"):
            tools.extract(self.store, task, {"corrections": [deferred]})
        result = tools.extract(self.store, task, {"corrections": [
            {**deferred, "checked_refs": [views["P1"]]}]})
        self.assertEqual(result["status"], "needs_correction")

    def test_unresolved_evidence_is_recorded_and_tied_to_issue_source(self):
        def unit(page):
            return {"unit_id": f"P{page}", "source_ref": {"source_id": "main", "page": page}}

        def view(page, bbox):
            return {"unit_id": f"P{page}", "full": bbox == [0, 0, 140, 90], "overlay": False,
                    "source_ref": {"source_id": "main", "unit_id": f"P{page}", "page": page,
                                   "coordinate_frame": "pdf_display_pt", "bbox": bbox}}

        p1, p2 = view(1, [0, 0, 140, 90]), view(2, [0, 0, 140, 90])
        p2_crop = view(2, [20, 20, 50, 50])
        ledger = {"units": [unit(1), unit(2)], "views": [p1, p2, p2_crop],
                  "regions": [{"unit_id": "P1", "region_id": "P1-R1"},
                              {"unit_id": "P2", "region_id": "P2-R1"}]}
        issue = {"source_ref": p2_crop["source_ref"]}
        with self.assertRaisesRegex(ValueError, "issue source"):
            _validate_evidence(ledger, {"type": "unresolved",
                                                 "checked_refs": [p1["source_ref"]]}, issue)
        with self.assertRaisesRegex(ValueError, "non-overlay"):
            _validate_evidence(ledger, {"type": "unresolved", "checked_refs": [
                {**p2["source_ref"], "bbox": [0, 0, 10, 10]}]}, issue)
        _validate_evidence(ledger, {"type": "unresolved", "checked_refs": [
            p1["source_ref"], p2_crop["source_ref"]]}, issue)
        with self.assertRaisesRegex(ValueError, "non-overlay"):
            _validate_evidence(ledger, {"type": "unresolved", "checked_refs": [
                {**p1["source_ref"], "region_id": "P2-R1"}]}, issue)
        with self.assertRaisesRegex(ValueError, "non-overlay"):
            _validate_evidence(ledger, {"type": "unresolved", "checked_refs": [
                {**{key: value for key, value in p1["source_ref"].items() if key != "unit_id"},
                 "region_id": "P2-R1"}]}, issue)

    def test_rejected_view_reference_hints_stored_nonoverlay_and_keeps_strict_checks(self):
        full = {"source_id": "main", "unit_id": "L1", "layout": "Model",
                "coordinate_frame": "drawing_xy",
                "bbox": [597350.54, -2063036.89, 4549436.13, -785565.99]}
        crop = {**full, "bbox": [960915.64, -1579084.09, 1212607.84, -1393033.44]}
        ledger = {"units": [{"unit_id": "L1", "source_ref": {"source_id": "main", "layout": "Model"}}],
                  "views": [{"unit_id": "L1", "source_ref": full, "full": True, "overlay": False},
                            {"unit_id": "L1", "source_ref": crop, "full": False, "overlay": False}],
                  "regions": []}
        issue = {"issue_id": "wiring-all-test", "source_ref": {
            **crop, "region_id": "wiring-all",
            "bbox": [1014136.158243, -1495051.845706, 1017680.755458, -1474279.329018]}}
        full_precision = {**crop, "bbox": [960915.640706, -1579084.093702,
                                          1212607.836345, -1393033.437347]}

        with self.assertRaises(ValueError) as caught:
            _validate_evidence(
                ledger, {"type": "unresolved", "checked_refs": [full_precision]}, issue)
        message = str(caught.exception)
        self.assertIn("checked_refs[0] for issue wiring-all-test", message)
        self.assertIn(str(crop), message)
        self.assertNotIn(str(full), message)
        _validate_evidence(ledger, {"type": "unresolved", "checked_refs": [crop]}, issue)

        wrong_source = {**crop, "source_id": "ref1"}
        with self.assertRaises(ValueError) as caught:
            _validate_evidence(
                ledger, {"type": "unresolved", "checked_refs": [wrong_source]}, issue)
        self.assertNotIn("Stored non-overlay source_ref", str(caught.exception))

        wrong_frame = {**crop, "coordinate_frame": "other_frame"}
        with self.assertRaises(ValueError) as caught:
            _validate_evidence(
                ledger, {"type": "unresolved", "checked_refs": [wrong_frame]}, issue)
        self.assertNotIn("Stored non-overlay source_ref", str(caught.exception))

        overlay_ledger = {**ledger, "views": [{**ledger["views"][1], "overlay": True}]}
        with self.assertRaises(ValueError) as caught:
            _validate_evidence(
                overlay_ledger, {"type": "unresolved", "checked_refs": [crop]}, issue)
        self.assertNotIn("Stored non-overlay source_ref", str(caught.exception))

    def test_confirmed_electrical_requires_original_view_reference(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        tools.extract(self.store, task, wiring_config())
        route = tools.read_artifact(self.store, task, "topology")["strings"][0]["route_id"]
        change = {"type": "electrical", "region_id": "P1-R1", "route_id": route, "inverter_id": "INV-A",
                  "mppt": "MPPT1", "terminal": "PV1", "basis": "System diagram"}
        with self.assertRaisesRegex(ValueError, "source_ref"):
            tools.extract(self.store, task, {"corrections": [change]})
        _, overlay = tools.view_unit(self.store, task, "P1", bbox=[35, 36, 65, 40], overlay=True)
        with self.assertRaisesRegex(ValueError, "source_ref.*view"):
            tools.extract(self.store, task, {"corrections": [{**change, "source_ref": overlay["source_ref"]}]})
        result = tools.extract(self.store, task, {"corrections": [{**change, "source_ref": views["P1"]}]})
        self.assertEqual(result["relations"]["mppt"]["confirmed"], 1)

    def test_route_polarity_claim_needs_a_viewed_original_pair(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        tools.extract(self.store, task, wiring_config())
        string = tools.read_artifact(self.store, task, "topology")["strings"][0]
        change = {"type": "route", "region_id": "P1-R1", "route_id": string["route_id"],
                  "basis": "Positive and negative blocks at the two cable ends",
                  "ordered_module_ids": string["ordered_module_ids"], "direction_basis": "verified_polarity"}
        with self.assertRaisesRegex(ValueError, "source_ref"):
            tools.extract(self.store, task, {"corrections": [change]})
        with self.assertRaisesRegex(ValueError, "direction_basis"):
            tools.extract(self.store, task, {"corrections": [{**change, "direction_basis": "assumed_positive",
                                                     "source_ref": views["P1"]}]})
        _, overlay = tools.view_unit(self.store, task, "P1", bbox=[35, 36, 65, 40], overlay=True)
        with self.assertRaisesRegex(ValueError, "source_ref.*view"):
            tools.extract(self.store, task, {"corrections": [{**change, "source_ref": overlay["source_ref"]}]})
        result = tools.extract(self.store, task, {"corrections": [{**change, "source_ref": views["P1"]}]})
        self.assertNotIn("polarity", result["topology_summary"])
        route = tools.read_artifact(self.store, task, "manifest")["routes"][0]
        self.assertEqual(route["direction_evidence"]["source_ref"]["unit_id"], "P1")
        self.assertNotIn("direction_basis", tools.read_artifact(self.store, task, "topology")["strings"][0])

    def test_confirmed_electrical_accepts_other_page_crop_reference(self):
        two_page_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract"},
            "P2": {"roles": [], "decision": "ignore", "reason": "system page"}})
        tools.extract(self.store, task, wiring_config())
        route = tools.read_artifact(self.store, task, "topology")["strings"][0]["route_id"]
        _, crop = tools.view_unit(self.store, task, "P2", bbox=[0, 0, 20, 20])
        result = tools.extract(self.store, task, {"corrections": [
            {"type": "electrical", "region_id": "P1-R1", "route_id": route,
             "inverter_id": "INV-A", "mppt": "MPPT1", "terminal": "PV1",
             "basis": "Equipment frame on the system page", "source_ref": crop["source_ref"]}]})
        self.assertEqual(result["relations"]["mppt"]["confirmed"], 1)

    def test_confirmed_electrical_accepts_reference_source_crop(self):
        two_page_pdf(self.root / "book.pdf")
        wiring_pdf(self.root / "system.pdf")
        task = tools.discover(self.store, "book.pdf", {"system": "system.pdf"})["task_id"]
        view_and_classify(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract"},
            "P2": {"roles": [], "decision": "ignore", "reason": "blank sheet"},
            "ref1-P1": {"roles": ["system"], "decision": "reference", "reason": "system page"}})
        tools.extract(self.store, task, wiring_config())
        route = tools.read_artifact(self.store, task, "topology")["strings"][0]["route_id"]
        _, crop = tools.view_unit(self.store, task, "ref1-P1", bbox=[25, 35, 85, 55])
        result = tools.extract(self.store, task, {"corrections": [
            {"type": "electrical", "region_id": "P1-R1", "route_id": route,
             "inverter_id": "INV-A", "mppt": "MPPT1", "terminal": "PV1",
             "basis": "Equipment frame on the reference system page", "source_ref": crop["source_ref"]}]})
        self.assertEqual(result["relations"]["mppt"]["confirmed"], 1)

    def test_declared_totals_use_viewed_original_reference(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        with self.assertRaisesRegex(ValueError, "source_ref"):
            tools.extract(self.store, task, {"declared_totals": {"module_count": 2}})
        fabricated = {**views["P1"], "bbox": [0, 0, 140, 20]}
        with self.assertRaisesRegex(ValueError, "source_ref.*view_unit"):
            tools.extract(self.store, task, {"declared_totals": {"module_count": 2,
                                                       "source_ref": fabricated}})
        _, local = tools.view_unit(self.store, task, "P1", bbox=[0, 0, 140, 20])
        result = tools.extract(self.store, task, {"declared_totals": {"module_count": 2,
                                                            "source_ref": local["source_ref"]}})
        self.assertTrue(result["module_check"]["consistent"])

    def test_old_string_views_do_not_override_a_stale_viewed_flag(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        tools.view_unit(self.store, task, "P1")
        tools.classify_units(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                             "reason": "module array"}})
        path = self.store.runs / task / "units.json"
        ledger = read_json(path)
        self.assertTrue(ledger["decisions"]["P1"]["viewed"])
        ledger["views"] = ["P1"]
        write_json(path, ledger)
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P1"])
        tools.view_unit(self.store, task, "P1")
        tools.classify_units(self.store, task, {"P1": {"reason": "full original inspected"}})
        self.assertEqual(tools.extract(self.store, task, wiring_config())["pending_units"], [])

    def test_legacy_quoted_view_alias_keeps_evidence_source_binding(self):
        reference = {"source_id": "main", "unit_id": "P1", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 10, 10]}
        ledger = {"units": [{"unit_id": "P1"}, {"unit_id": "P2"}], "views": [{
            "unit_id": '"P1"', "source_ref": reference, "full": True, "overlay": False}]}
        self.assertTrue(_nonoverlay_view_matches(ledger, reference))
        ledger["views"][0]["source_ref"] = {**reference, "unit_id": "P2"}
        self.assertFalse(_nonoverlay_view_matches(ledger, reference))

    def test_zero_assignment_cannot_be_closed_by_deferring_every_issue(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        manifest = manual_manifest()
        manifest["routes"] = []
        initial = tools.extract(self.store, task, {"mode": "manual_pdf", "manifest": manifest})
        self.assertEqual(initial["topology_summary"]["assigned_module_count"], 0)
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        deferred = [{"type": "unresolved", "issue_id": item["issue_id"],
                     "reason": "Full original checked; no valid path is shown",
                     "checked_refs": [views["P1"]]}
                    for item in issues if item["can_defer"]]
        self.assertTrue(deferred)
        result = tools.extract(self.store, task, {"corrections": deferred})
        self.assertEqual(result["status"], "needs_correction")
        self.assertIn("station_unassigned",
                      {item["type"] for item in tools.read_artifact(self.store, task, "issues")["issues"]})

    def test_misspelled_inverter_rejects_entire_batch_even_with_mppt(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        tools.extract(self.store, task, wiring_config())
        before = tools.read_artifact(self.store, task, "topology")
        route = before["strings"][0]["route_id"]
        change = {"type": "electrical", "region_id": "P1-R1", "route_id": route, "basis": "System diagram",
                  "source_ref": views["P1"]}
        for fields in ({}, {"mppt": "MPPT1"}):
            with self.subTest(fields=fields):
                with self.assertRaisesRegex(ValueError, rf"corrections\[1\].*{route}.*inverter.*inverter_id"):
                    tools.extract(self.store, task, {"corrections": [
                        {**change, "terminal": "PV1"}, {**change, "inverter": "Q1", **fields}]})
                self.assertEqual(tools.read_artifact(self.store, task, "corrections")["corrections"], [])
                self.assertEqual(tools.read_artifact(self.store, task, "topology"), before)

    def test_incorrect_route_id_is_not_applied(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, task, wiring_config())
        change = {"type": "label", "region_id": "P1-R1", "route_id": "old", "string_id": "X-3", "bbox": [1, 2, 3, 4]}
        tools.extract(self.store, task, {"corrections": [change]})
        stale, = [item for item in tools.read_artifact(self.store, task, "issues")["issues"] if item["type"] == "stale_correction"]
        self.assertFalse(stale["can_defer"])
        self.assertEqual(tools.read_artifact(self.store, task, "topology")["strings"][0]["string_id"], "Q1-01")
        tools.extract(self.store, task, {"corrections": [{**change, "remove": True}]})
        self.assertEqual(tools.read_artifact(self.store, task, "corrections")["corrections"], [])

    def test_module_check_uses_saved_design_and_corrected_string_counts(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                                "reason": "Roof wiring"}})["view_refs"]
        totals = {"module_count": 2, "source_ref": views["P1"]}
        initial = tools.extract(self.store, task, {"declared_totals": totals})
        self.assertEqual(initial["module_check"], {"design": 2, "inventory": 2, "assigned": 2,
                                                   "string_total": 2, "consistent": True})
        string, = tools.read_artifact(self.store, task, "topology")["strings"]
        change = {"type": "label", "region_id": string["region_id"], "route_id": string["route_id"],
                  "string_id": string["string_id"], "bbox": string["source_ref"]["bbox"], "count": 3}
        corrected = tools.extract(self.store, task, {"corrections": [change]})
        self.assertEqual(corrected["module_check"], {"design": 2, "inventory": 2, "assigned": 2,
                                                     "string_total": 3, "consistent": False})
        mismatch, = [item for item in tools.read_artifact(self.store, task, "issues")["issues"]
                     if item["type"] == "count_mismatch"]
        self.assertEqual(mismatch["source_ref"]["unit_id"], "P1")

    def test_same_number_label_correction_keeps_source_text_and_count_conflict(self):
        with pymupdf.open() as document:
            page = document.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41), "Q1-01(3)", fontsize=8)
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, task, wiring_config())
        self.assertIn("pdf_plan_count", {item["type"] for item in tools.read_artifact(self.store, task, "issues")["issues"]})
        label, = [entry for entry in tools.read_artifact(self.store, task, "manifest")["labels"]]
        self.assertEqual(label["label_text"], "Q1-01(3)")
        self.assertIsNone(label["expected_count"])
        string, = tools.read_artifact(self.store, task, "topology")["strings"]
        change = {"type": "label", "region_id": string["region_id"], "route_id": string["route_id"],
                  "string_id": string["string_id"], "bbox": string["source_ref"]["bbox"]}
        tools.extract(self.store, task, {"corrections": [change]})
        label, = [entry for entry in tools.read_artifact(self.store, task, "manifest")["labels"]]
        self.assertEqual(label["label_text"], "Q1-01(3)")
        self.assertIsNone(label["expected_count"])
        self.assertEqual([claim["count"] for claim in label["count_claims"]], [3])
        self.assertIn("pdf_plan_count", {item["type"] for item in tools.read_artifact(self.store, task, "issues")["issues"]})
        tools.extract(self.store, task, {"corrections": [{**change, "string_id": "Q1-02"}]})
        label, = [entry for entry in tools.read_artifact(self.store, task, "manifest")["labels"]]
        self.assertEqual(label["label_text"], "Q1-02")
        self.assertFalse(label.get("count_claims"))
        self.assertNotIn("pdf_plan_count", {item["type"] for item in tools.read_artifact(self.store, task, "issues")["issues"]})

    def test_module_check_does_not_sum_missing_counts(self):
        unlabeled_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        initial = tools.extract(self.store, task, wiring_config())
        self.assertIsNone(initial["module_check"]["string_total"])
        self.assertIsNone(initial["module_check"]["consistent"])
        result = tools.extract(self.store, task, {"declared_totals": {"module_count": 3, "source_ref": views["P1"]}})
        self.assertFalse(result["module_check"]["consistent"])
        mismatch, = [item for item in tools.read_artifact(self.store, task, "issues")["issues"]
                     if item["type"] == "declared_total_mismatch"]
        self.assertEqual(mismatch["source_ref"]["page"], 1)

    def test_unknown_parameters_preserve_previous_plan_settings_and_result(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        totals = {"module_count": 2, "source_ref": views["P1"]}
        result = tools.extract(self.store, task, {"declared_totals": totals})
        self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)
        directory = self.store.runs / task
        previous = {path: path.read_bytes() for path in directory.rglob("*.json")}
        for config in ({"by_role": {"wiring": "view"}}, {"unit_parameters": {"P1": "view"}},
                       {"scope": {"regions": [{"page": 1, "parameters": "view"}]}}):
            with self.subTest(config=config):
                with self.assertRaisesRegex(ValueError, "Unknown parameters group 'view'.*P1-R1"):
                    tools.extract(self.store, task, config)
                self.assertEqual({path: path.read_bytes() for path in directory.rglob("*.json")}, previous)
        configured = tools.extract(self.store, task, {"by_role": {"wiring": "view"},
                                             "parameters": wiring_config()["parameters"]})
        self.assertEqual(configured["units"], ["P1"])

    def test_non_object_parameter_group_rejected_before_writing(self):
        wiring_dxf(self.root / "plan.dxf")
        task = tools.discover(self.store, "plan.dxf")["task_id"]
        view_and_classify(self.store, task, {"L1": {"roles": ["wiring"], "decision": "extract"}})
        result = tools.extract(self.store, task)
        self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)
        directory = self.store.runs / task
        previous = {path: path.read_bytes() for path in directory.rglob("*.json")}
        with self.assertRaisesRegex(ValueError, r"config\.parameters\.label_layer must be an object"):
            tools.extract(self.store, task, {"parameters": {"label_layer": ["01", "0直流电缆"]}})
        self.assertEqual({path: path.read_bytes() for path in directory.rglob("*.json")}, previous)

    def test_pdf_parameter_group_missing_required_keys_is_rejected(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = tools.extract(self.store, task)
        self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)
        directory = self.store.runs / task
        previous = {path: path.read_bytes() for path in directory.rglob("*.json")}
        roof = {"label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)"}}
        with self.assertRaisesRegex(ValueError, r"config\.parameters\.roof cannot measure P1-R1.*missing.*module"):
            tools.extract(self.store, task, {"parameters": {"roof": roof}})
        self.assertEqual({path: path.read_bytes() for path in directory.rglob("*.json")}, previous)

    def test_empty_parameters_clears_saved_group_and_restores_automatic_measurement(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        settings = self.store.runs / task / "settings.json"
        bad = {"roof": {"label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)"}}}
        write_json(settings, {"parameters": bad})
        with self.assertRaisesRegex(ValueError, r"config\.parameters\.roof cannot measure P1-R1"):
            tools.extract(self.store, task)
        result = tools.extract(self.store, task, {"parameters": {}})
        self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)
        self.assertEqual(read_json(settings), {"parameters": {}})

    def test_empty_parameter_group_reuses_automatic_measurement(self):
        for file_name, fixture, unit_id in (("book.pdf", wiring_pdf, "P1"), ("plan.dxf", wiring_dxf, "L1")):
            with self.subTest(name=file_name):
                fixture(self.root / file_name)
                task = tools.discover(self.store, file_name)["task_id"]
                view_and_classify(self.store, task, {unit_id: {"roles": ["wiring"], "decision": "extract"}})
                result = tools.extract(self.store, task, {"parameters": {"auto": {}}})
                self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)

    def test_invalid_access_plan_does_not_persist_and_empty_retry_recovers(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, task, wiring_config())
        directory = self.store.runs / task
        previous = {path: path.read_bytes() for path in directory.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "P1-R2.*row_tolerance_pt"):
            tools.extract(self.store, task, {"calibration": {"access_tables": [{"page": 1, "title": "直流配置表"}]}})
        self.assertEqual({path: path.read_bytes() for path in directory.rglob("*.json")}, previous)

        resumed = tools.extract(self.store, task)
        self.assertEqual(resumed["status"], "needs_correction")
        self.assertEqual(resumed["region_results"]["P1-R1"]["status"], "done")

        table = {"region_id": "P1-R2", "rows": [{"row_id": "P1-R2-Q1-Q1-01", "string_id": "Q1-01",
                                                "group_id": "Q1"}]}
        with patch("pv_topology.extract.region_extraction.read_region_access", return_value=table) as read, patch("pv_topology.extract.access.region.apply_region_access") as join:
            applied = tools.extract(self.store, task, {"calibration": {"access_tables": [
                {"page": 1, "row_tolerance_pt": 1, "column_tolerance_pt": 3, "title": "直流配置表"}]}}, join=join)
        regions = tools.read_artifact(self.store, task, "units")["decisions"]["P1"]["regions"]
        self.assertEqual([(region["region_id"], region["role"]) for region in regions],
                         [("P1-R1", "wiring"), ("P1-R2", "access")])
        self.assertEqual(regions[1]["access"]["row_tolerance_pt"], 1)
        self.assertEqual(applied["region_results"]["P1-R2"]["status"], "done")
        self.assertEqual(read.call_args.args[1]["access"]["column_tolerance_pt"], 3)
        join.assert_called_once()

    def test_explicit_access_rows_require_a_viewed_source(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["access"], "decision": "extract",
                                                 "reason": "access table"}})["view_refs"]
        row = {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT1",
               "terminal": "PV02", "count": 16, "source_ref": views["P1"]}
        result = tools.extract(self.store, task, {"calibration": {"access_tables": [{"page": 1, "rows": [row]}]}})
        self.assertEqual(result["region_results"]["P1-R1"]["status"], "done")
        stored, = tools.read_artifact(self.store, task, "manifest")["access_rows"]
        self.assertEqual((stored["string_id"], stored["group_id"], stored["mppt"], stored["terminal"]),
                         ("N201 ZC01", "N201", "MPPT1", "PV02"))

        directory = self.store.runs / task
        previous = {path: path.read_bytes() for path in directory.rglob("*.json")}
        forged = ({**views["P1"], "bbox": [1, 1, 20, 20]},
                  {"page": 1, "coordinate_frame": "pdf_display_pt", "bbox": [1, 1, 20, 20]})
        for source_ref in forged:
            with self.subTest(source_ref=source_ref), self.assertRaisesRegex(
                    ValueError, "non-overlay view_unit"):
                bad = {**row, "source_ref": source_ref}
                tools.extract(self.store, task, {"calibration": {"access_tables": [{"page": 1, "rows": [bad]}]}})
        self.assertEqual({path: path.read_bytes() for path in directory.rglob("*.json")}, previous)

    def test_explicit_rows_share_one_region_source_ref(self):
        two_page_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract"},
            "P2": {"roles": ["access"], "decision": "extract", "reason": "image table"}})["view_refs"]
        columns = ["group_id", "mppt", "terminal", "string_id", "count"]
        rows = [["Q1", "MPPT1", "PV02", "Q1-01", 2],
                ["Q1", "MPPT1", "PV01", None, 0]]
        config = {**wiring_config(), "calibration": {"access_tables": [{
            "page": 2, "source_ref": views["P2"], "columns": columns, "rows": rows}]}}
        result = tools.extract(self.store, task, config)
        self.assertEqual(result["region_results"]["P2-R1"]["status"], "done")
        stored = tools.read_artifact(self.store, task, "manifest")["access_rows"]
        self.assertEqual([row["source_ref"] for row in stored], [views["P2"], views["P2"]])
        self.assertEqual([(row.get("blank"), row.get("reserved")) for row in stored],
                         [(None, None), (True, None)])
        self.assertEqual([row["string_id"] for row in stored], ["Q1-01", None])
        reasons = {item.get("reason") for item in tools.read_artifact(self.store, task, "issues")["issues"]}
        self.assertNotIn("access_row_unmatched", reasons)

        forged = {**views["P2"], "bbox": [1, 1, 20, 20]}
        with self.assertRaisesRegex(ValueError, "non-overlay view_unit"):
            tools.extract(self.store, task, {**wiring_config(), "calibration": {"access_tables": [
                {"page": 2, "source_ref": forged, "columns": columns, "rows": rows}]}})
        with self.assertRaisesRegex(ValueError, "non-overlay view_unit"):
            tools.extract(self.store, task, {**wiring_config(), "calibration": {"access_tables": [{
                "page": 2, "source_ref": views["P2"], "columns": [*columns, "source_ref"],
                "rows": [["Q1", "MPPT1", "PV02", "Q1-01", 2, forged],
                         ["Q1", "MPPT1", "PV01", None, 0, views["P2"]]]}]}})

    def test_compact_rows_keep_multiple_same_page_regions_through_extract(self):
        with pymupdf.open() as document:
            document.new_page(width=140, height=90)
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {
            "P1": {"roles": ["access"], "decision": "extract", "reason": "two image tables"}})["view_refs"]
        columns = ["group_id", "mppt", "terminal", "string_id", "count"]

        def region(region_id, rows):
            return {"region_id": region_id, "role": "access", "bounds": views["P1"]["bbox"],
                    "access": {"source_ref": views["P1"], "columns": columns, "rows": rows}}

        tools.classify_units(self.store, task, {"P1": {"regions": [region("tbl-1", [
            ["Q1", "MPPT1", "PV01", None, 0],
            ["Q1", "MPPT1", "PV02", "Q1-01", 16],
            ["Q1", "MPPT1", "PV04", "Q1-02", 16]])]}})
        tools.classify_units(self.store, task, {"P1": {"regions": [region("tbl-2", [
            ["Q2", "MPPT2", "PV03", None, 0]])]}})
        stored_regions = tools.read_artifact(self.store, task, "units")["decisions"]["P1"]["regions"]
        self.assertEqual([entry["region_id"] for entry in stored_regions], ["tbl-1", "tbl-2"])

        result = tools.extract(self.store, task)
        self.assertEqual(result["region_results"]["tbl-1"]["status"], "done")
        self.assertEqual(result["region_results"]["tbl-2"]["status"], "done")
        stored = tools.read_artifact(self.store, task, "manifest")["access_rows"]
        self.assertEqual([(row["region_id"], row["string_id"], row["mppt"], row["terminal"],
                           row.get("blank"), row.get("reserved")) for row in stored],
                         [("tbl-1", None, "MPPT1", "PV01", True, None),
                          ("tbl-1", "Q1-01", "MPPT1", "PV02", None, None),
                          ("tbl-1", "Q1-02", "MPPT1", "PV04", None, None),
                          ("tbl-2", None, "MPPT2", "PV03", True, None)])
        self.assertEqual([row["source_ref"] for row in stored], [views["P1"]] * 4)
        tools.classify_units(self.store, task, {"P1": {"regions": [region("tbl-1", [
            ["Q1", "MPPT1", "PV02", "Q1-01", 16]])]}})
        replaced = {entry["region_id"]: entry["access"]["rows"]
                    for entry in tools.read_artifact(self.store, task, "units")["decisions"]["P1"]["regions"]}
        self.assertEqual(list(replaced), ["tbl-1", "tbl-2"])
        self.assertEqual(replaced["tbl-1"], [["Q1", "MPPT1", "PV02", "Q1-01", 16]])
        self.assertEqual(replaced["tbl-2"], [["Q2", "MPPT2", "PV03", None, 0]])

    def test_covering_table_source_ref_saves_recomputes_and_matches_strings(self):
        two_page_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        tools.view_unit(self.store, task, "P1")
        _, p2_view = tools.view_unit(self.store, task, "P2")
        columns = ["group_id", "mppt", "terminal", "string_id", "count"]
        bounds = [20, 10, 120, 80]

        def region(rows, source_ref):
            return {"region_id": "P2-table", "role": "access", "bounds": bounds,
                    "access": {"source_ref": source_ref, "columns": columns, "rows": rows}}

        rows = [["Q1", "MPPT1", "PV01", None, 0],
                ["Q1", "MPPT1", "PV02", "Q1-01", 2]]
        summary = tools.classify_units(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract", "reason": "wiring"},
            "P2": {"decision": "extract", "reason": "access table",
                   "regions": [region(rows, p2_view["source_ref"])]}})
        self.assertNotIn("access_review", summary)
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["region_results"]["P2-table"]["status"], "done")
        stored = tools.read_artifact(self.store, task, "manifest")["access_rows"]
        self.assertEqual([(row["string_id"], row.get("blank"), row.get("reserved")) for row in stored],
                         [(None, True, None), ("Q1-01", None, None)])
        self.assertEqual([row["source_ref"] for row in stored], [p2_view["source_ref"]] * 2)
        label = next(item for item in tools.read_artifact(self.store, task, "manifest")["labels"]
                     if item["string_id"] == "Q1-01")
        self.assertEqual((label["mppt"], label["terminal"], label["electrical_assignment"]["status"]),
                         ("MPPT1", "PV02", "confirmed"))

        same = tools.classify_units(self.store, task, {"P2": {"regions": [region(rows, p2_view["source_ref"])]}})
        self.assertFalse(same["result_invalidated"])
        reused = tools.extract(self.store, task, wiring_config())
        self.assertTrue(reused["region_results"]["P2-table"]["reused"])
        self.assertEqual(len(tools.read_artifact(self.store, task, "manifest")["access_rows"]), 2)

        updated = [*rows, ["Q1", "MPPT1", "PV03", None, 0]]
        changed = tools.classify_units(self.store, task, {"P2": {"regions": [region(updated, p2_view["source_ref"])]}})
        self.assertTrue(changed["result_invalidated"])
        recomputed = tools.extract(self.store, task, wiring_config())
        self.assertFalse(recomputed["region_results"]["P2-table"]["reused"])
        stored = tools.read_artifact(self.store, task, "manifest")["access_rows"]
        self.assertEqual(len(stored), 3)
        self.assertEqual([row["terminal"] for row in stored], ["PV01", "PV02", "PV03"])

    def test_table_source_ref_classify_feedback_matches_extract_rejections(self):
        two_page_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        tools.view_unit(self.store, task, "P1")
        _, full = tools.view_unit(self.store, task, "P2")
        _, large = tools.view_unit(self.store, task, "P2", bbox=[10, 5, 130, 85])
        _, inside = tools.view_unit(self.store, task, "P2", bbox=[30, 15, 110, 75])
        _, partial = tools.view_unit(self.store, task, "P2", bbox=[100, 10, 135, 80])
        _, disjoint = tools.view_unit(self.store, task, "P2", bbox=[125, 10, 138, 80])
        unviewed = {**full["source_ref"], "bbox": [22, 12, 118, 78]}
        columns = ["group_id", "mppt", "terminal", "string_id", "count"]
        row = ["Q1", "MPPT1", "PV01", "Q1-01", 2]

        def classify(source_ref, row_ref=None):
            fields, values = columns, row
            if row_ref is not None:
                fields = [*columns, "source_ref"]
                values = [*row, row_ref]
            region = {"region_id": "P2-table", "role": "access", "bounds": [20, 10, 120, 80],
                      "access": {"source_ref": source_ref, "columns": fields, "rows": [values]}}
            return tools.classify_units(self.store, task, {
                "P1": {"roles": ["wiring"], "decision": "extract", "reason": "wiring"},
                "P2": {"decision": "extract", "reason": "access table", "regions": [region]}})

        for source_ref in (full["source_ref"], large["source_ref"], inside["source_ref"]):
            with self.subTest(valid_bbox=source_ref["bbox"]):
                summary = classify(source_ref)
                self.assertNotIn("access_review", summary)
                result = tools.extract(self.store, task, wiring_config())
                self.assertEqual(result["region_results"]["P2-table"]["status"], "done")
        _, overlay = tools.view_unit(self.store, task, "P2", bbox=[24, 14, 119, 79], overlay=True)

        invalid = [
            ("partial", partial["source_ref"], None, "inside the access region bounds or fully cover"),
            ("disjoint", disjoint["source_ref"], None, "inside the access region bounds or fully cover"),
            ("unviewed", unviewed, None, "access.source_ref must match a non-overlay view_unit"),
            ("overlay", overlay["source_ref"], None, "access.source_ref must match a non-overlay view_unit"),
            ("page", {**full["source_ref"], "page": 1}, None, "page must equal"),
            ("frame", {**full["source_ref"], "coordinate_frame": "drawing_xy"}, None,
             "coordinate_frame must be 'pdf_display_pt'"),
            ("row_cover", full["source_ref"], full["source_ref"], "source_ref.bbox must stay inside"),
        ]
        for label, source_ref, row_ref, expected in invalid:
            with self.subTest(case=label):
                summary = classify(source_ref, row_ref)
                review = summary["access_review"]["P2-table"]
                self.assertIn(expected, review)
                with self.assertRaisesRegex(ValueError, expected) as caught:
                    tools.extract(self.store, task, wiring_config())
                self.assertIn(review, str(caught.exception))

    def test_clear_saved_invalid_role_restores_automatic_measurement(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})["view_refs"]
        settings = self.store.runs / task / "settings.json"
        totals = {"module_count": 2, "source_ref": views["P1"]}
        write_json(settings, {"declared_totals": totals, "by_role": {"wiring": "view"}})
        with self.assertRaisesRegex(ValueError, "Unknown parameters group 'view'"):
            tools.extract(self.store, task)
        result = tools.extract(self.store, task, {"by_role": {}})
        self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)
        self.assertEqual(read_json(settings), {"declared_totals": totals, "by_role": {}})

    def test_automatic_parameters_for_pdf_and_cad(self):
        for file_name, fixture, unit_id in (("book.pdf", wiring_pdf, "P1"), ("plan.dxf", wiring_dxf, "L1")):
            with self.subTest(name=file_name):
                fixture(self.root / file_name)
                task = tools.discover(self.store, file_name)["task_id"]
                view_and_classify(self.store, task, {unit_id: {"roles": ["wiring"], "decision": "extract"}})
                result = tools.extract(self.store, task)
                self.assertEqual(result["topology_summary"]["assigned_module_count"], 2, result)
                self.assertEqual(result["topology_summary"]["series_edge_count"], 1)

    def test_source_replaced_invalidates_geometry(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.extract(self.store, task, wiring_config())
        unlabeled_pdf(self.root / "book.pdf")
        result = tools.extract(self.store, task)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["topology_summary"]["module_count"], 0)

    def test_reference_table_can_be_corrected_without_retracing(self):
        wiring_pdf(self.root / "book.pdf")
        document = ezdxf.new()
        layout = document.modelspace()
        for height in (0, 10, 20):
            layout.add_line((10, height), (30, height), dxfattribs={"layer": "grid"})
        for offset in (10, 20):
            layout.add_line((offset, 0), (offset, 20), dxfattribs={"layer": "grid"})
        for text, position in (("Q1逆变器接入组串参数", (15, 25)), ("MPPT1", (12, 15)),
                               ("Q1-01", (14, 15)), ("2块/串", (18, 15))):
            layout.add_text(text, dxfattribs={"layer": "grid", "insert": position})
        document.saveas(self.root / "table.dxf")
        found = tools.discover(self.store, "book.pdf", {"table": "table.dxf"})
        task = found["task_id"]
        view_and_classify(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"},
            "ref1-L1": {"decision": "reference", "roles": ["access"], "reason": "table",
                        "access": {"access_table_layer": "grid", "inverter_group": ["Q1=INV"]}},
            "ref1-L2": {"decision": "ignore", "roles": [], "reason": "empty paper space"}})
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["relations"]["inverter"], {"confirmed": 1})
        row, = tools.read_artifact(self.store, task, "manifest")["access_rows"]
        self.assertEqual(row["mppt"], "MPPT1")
        self.assertEqual(row["source_id"], "table")
        result = tools.extract(self.store, task, {"corrections": [
            {"type": "access_row", "region_id": row["region_id"], "row_id": row["row_id"],
             "mppt": "MPPT3", "terminal": "PV1", "basis": "Read the original table cell"}]})
        self.assertTrue(all(entry["reused"] for entry in result["region_results"].values()))
        self.assertEqual(result["status"], "needs_correction")
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        self.assertIn("device_usage_unknown", {i["type"] for i in issues})
        self.assertEqual(tools.read_artifact(self.store, task, "manifest")["access_rows"][0]["original"]["mppt"], "MPPT1")
        row, = tools.read_artifact(self.store, task, "topology")["connection_observations"]
        self.assertEqual((row["inverter_id"], row["mppt"], row["terminal"]), ("INV", "MPPT3", "PV1"))

    def test_table_only_does_not_invent_a_path_or_members(self):
        from test_region_access import access_table_dxf

        access_table_dxf(self.root / "table.dxf")
        task = tools.discover(self.store, "table.dxf")["task_id"]
        views = view_and_classify(self.store, task, {
            "L1": {"roles": ["access"], "decision": "reference", "reason": "table",
                   "access": {"access_table_layer": "grid", "access_text_layer": ["counts"],
                              "inverter_group": ["INV1=INV"]}},
            "L2": {"decision": "ignore", "roles": [], "reason": "empty"}})["view_refs"]
        result = tools.extract(self.store, task)
        self.assertEqual(result["status"], "needs_correction")
        string, = tools.read_artifact(self.store, task, "topology")["strings"]
        self.assertEqual((string["string_id"], string["declared_module_count"]), ("INV1-01", 2))
        self.assertEqual(string["member_ids"], [])
        self.assertEqual(string["edges"], [])
        kinds = {item["type"] for item in tools.read_artifact(self.store, task, "issues")["issues"]}
        self.assertIn("missing_route", kinds)
        self.assertNotIn("count_mismatch", kinds)
        issues = tools.read_artifact(self.store, task, "issues")["issues"]
        deferred = [{"type": "unresolved", "issue_id": item["issue_id"], "reason": "Table is the only evidence",
                     "checked_refs": [views[item["source_ref"]["unit_id"]]]}
                    for item in issues if item["can_defer"]]
        result = tools.extract(self.store, task, {"corrections": deferred})
        self.assertEqual(result["status"], "completed_with_unresolved")

    def test_access_table_without_matching_header_needs_correction(self):
        access_table_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["access"], "decision": "extract", "reason": "access table",
                                        "access": access_config(title="直流组串接入表")}})
        result = tools.extract(self.store, task)
        region = result["region_results"]["P1-R1"]
        self.assertEqual(region["status"], "needs_correction")
        self.assertIn("Check the header", region["error"])
        record = read_json(self.store.runs / task / "regions/P1-R1/extraction.json")
        self.assertEqual(record["status"], "needs_correction")
        self.assertEqual(record["table"]["rows"], [])
        evidence, = [item for item in record["table"]["unresolved"] if item.get("configured_title")]
        self.assertEqual(evidence["configured_title"], "直流组串接入表")
        self.assertEqual(evidence["source_ref"]["page"], 1)
        problem, = [item for item in tools.read_artifact(self.store, task, "issues")["issues"]
                    if item["type"] == "no_calibration"]
        self.assertEqual(problem["region_id"], "P1-R1")
        self.assertIn("Check the header", problem["description"])

    def test_access_table_header_from_the_page_parses_rows(self):
        access_table_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        view_and_classify(self.store, task, {"P1": {"roles": ["access"], "decision": "extract", "reason": "access table",
                                        "access": access_config()}})
        result = tools.extract(self.store, task)
        self.assertEqual(result["region_results"]["P1-R1"]["status"], "done")
        record = read_json(self.store.runs / task / "regions/P1-R1/extraction.json")
        row, = record["table"]["rows"]
        self.assertEqual((row["string_id"], row["group_id"], row["mppt"], row["terminal"]),
                         ("UNIT4-11", "UNIT4", "MPPT7", "2"))
        self.assertFalse(any(item.get("configured_title") for item in record["table"]["unresolved"]))

    def test_distinct_regions_preserve_native_labels_and_check_new_conflicts(self):
        with pymupdf.open() as document:
            page = document.new_page(width=140, height=180)
            for offset in (0, 90):
                for left in (32, 60):
                    page.draw_rect((left, 40 + offset, left + 20, 50 + offset), color=(.4, .4, .4), width=.4)
                page.draw_line((25, 45 + offset), (84, 45 + offset), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
            document.save(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {"P1": {"decision": "extract", "regions": [
            {"role": "wiring", "region_id": "north", "bounds": [0, 0, 140, 90]}]}})["view_refs"]
        tools.extract(self.store, task)
        self.assertIn("unexplained_array", {entry["type"] for entry in tools.read_artifact(self.store, task, "issues")["issues"]})
        tools.classify_units(self.store, task, {"P1": {"regions": [
            {"role": "wiring", "region_id": "south", "bounds": [0, 90, 140, 180]}]}})
        result = tools.extract(self.store, task)
        self.assertEqual(result["topology_summary"]["module_count"], 4)
        self.assertIsNone(result["module_check"]["string_total"])
        self.assertNotIn("unexplained_array", {entry["type"] for entry in tools.read_artifact(self.store, task, "issues")["issues"]})
        missing, = tools.read_artifact(self.store, task, "labels")["P1"]
        self.assertEqual(missing["region_id"], "south")
        result = tools.extract(self.store, task, {"corrections": [
            {"type": "label", "region_id": "south", "route_id": missing["route_id"], "string_id": "Q1-02",
             "bbox": [34, 124, 65, 131], "count": 3}]})
        self.assertTrue(all(entry["reused"] for entry in result["region_results"].values()))
        strings = tools.read_artifact(self.store, task, "topology")["strings"]
        self.assertEqual({entry["label_text"] for entry in strings}, {"Q1-01(2)", "Q1-02"})
        self.assertIn("count_mismatch", {entry["type"] for entry in tools.read_artifact(self.store, task, "issues")["issues"]})
        north, = [entry for entry in strings if entry["region_id"] == "north"]
        balanced = tools.extract(self.store, task, {"declared_totals": {"module_count": 4, "source_ref": views["P1"]},
                                            "corrections": [{"type": "label", "region_id": "north",
                                                             "route_id": north["route_id"], "string_id": "Q1-01",
                                                             "bbox": north["source_ref"]["bbox"], "count": 1}]})
        self.assertEqual(balanced["module_check"]["string_total"], 4)
        self.assertFalse(balanced["module_check"]["consistent"])
        tools.classify_units(self.store, task, {"P1": {"regions": [
            {"role": "wiring", "region_id": "south", "bounds": [0, 91, 140, 178]}]}})
        result = tools.extract(self.store, task)
        self.assertTrue(result["region_results"]["north"]["reused"])
        self.assertFalse(result["region_results"]["south"]["reused"])

    def test_classifying_before_viewing_stays_pending(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        tools.classify_units(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                             "reason": "module array"}})
        tools.view_unit(self.store, task, "P1")
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P1"])
        self.assertEqual(result["pending_review"]["stale_view"]["ids"], ["P1"])
        self.assertIn("re-send classify_units", result["pending_review"]["stale_view"]["action"])
        self.assertEqual(result["topology_summary"]["module_count"], 0)

    def test_classification_replay_only_invalidates_on_effective_change(self):
        two_page_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        decisions = {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"},
                     "P2": {"roles": ["notes"], "decision": "ignore", "reason": "blank sheet"}}
        first = tools.classify_units(self.store, task, decisions)
        self.assertTrue(first["result_invalidated"])
        tools.extract(self.store, task, {"parameters": {}})
        result_file = self.store.runs / task / "result" / "result.json"
        self.assertTrue(result_file.exists())
        replay = tools.classify_units(self.store, task, decisions)
        self.assertFalse(replay["result_invalidated"])
        self.assertTrue(result_file.exists())
        tools.view_unit(self.store, task, "P1")
        after_view = tools.classify_units(self.store, task, decisions)
        self.assertTrue(after_view["result_invalidated"])
        self.assertIn("extract", after_view["next"])
        self.assertFalse(result_file.exists())
        tools.extract(self.store, task, {"parameters": {}})
        self.assertTrue(result_file.exists())
        changed = tools.classify_units(self.store, task, {"P2": {"decision": "reference", "roles": ["drawing"],
                                                        "reason": "site overview"}})
        self.assertTrue(changed["result_invalidated"])
        self.assertFalse(result_file.exists())

    def test_scope_alone_cannot_extract_before_viewing(self):
        two_page_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P1", "P2"])
        self.assertEqual(result["topology_summary"]["module_count"], 0)

    def test_resubmitting_after_viewing_activates_the_decision(self):
        wiring_pdf(self.root / "book.pdf")
        task = tools.discover(self.store, "book.pdf")["task_id"]
        tools.classify_units(self.store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        tools.view_unit(self.store, task, "P1")
        tools.classify_units(self.store, task, {"P1": {"reason": "module array seen on the drawing"}})
        result = tools.extract(self.store, task, wiring_config())
        self.assertEqual(result["status"], "needs_correction")
        self.assertEqual(result["pending_units"], [])
        self.assertEqual(result["topology_summary"]["module_count"], 2)

    def test_read_artifact_rejects_unknown_role(self):
        wiring_pdf(self.root / "book.pdf")
        found = tools.discover(self.store, "book.pdf")
        with self.assertRaises(ValueError):
            tools.read_artifact(self.store, found["task_id"], "audit")

    def test_bitmap_input_is_rejected(self):
        Image.new("RGB", (8, 8), "white").save(self.root / "scan.png")
        with self.assertRaisesRegex(ValueError, "Unsupported drawing format"):
            tools.discover(self.store, "scan.png")

    def test_inferred_access_row_correction_round_trips_through_extract(self):
        two_page_pdf(self.root / "book.pdf")
        original_bytes = (self.root / "book.pdf").read_bytes()
        task = tools.discover(self.store, "book.pdf")["task_id"]
        views = view_and_classify(self.store, task, {
            "P1": {"roles": ["wiring"], "decision": "extract", "reason": "roof wiring"},
            "P2": {"roles": ["access"], "decision": "extract", "reason": "image table"}})["view_refs"]
        crop = tools.view_unit(self.store, task, "P2", bbox=[10, 10, 100, 80])[1]["source_ref"]
        columns = ["group_id", "mppt", "terminal", "string_id", "count", "seq", "location",
                   "inverter_capacity_kw"]
        rows = [["Q1", "MPPT1", "PV02", "Q0-01", 2, 1, "Roof A", 40],
                ["Q1", "MPPT2", "PV04", None, 0, 2, "Roof A", 40]]
        initial = tools.extract(self.store, task, {
            **wiring_config(), "calibration": {"access_tables": [{
                "page": 2, "source_ref": views["P2"], "columns": columns, "rows": rows}]}})
        self.assertEqual(initial["status"], "needs_correction")
        topology = tools.read_artifact(self.store, task, "topology")
        self.assertNotIn("access_row_corrections", topology)
        stored = tools.read_artifact(self.store, task, "manifest")["access_rows"]
        target = next(row for row in stored if row["string_id"] == "Q0-01")
        blank = next(row for row in stored if row.get("blank"))
        change = {"type": "access_row", "region_id": target["region_id"], "row_id": target["row_id"],
                  "string_id": "Q1-01", "status": "inferred", "basis": "Cross-sheet roof label match",
                  "source_ref": crop}

        directory = self.store.runs / task
        before = {path: path.read_bytes() for path in directory.rglob("*.json")}
        forged = {**change, "source_ref": {**crop, "bbox": [1, 1, 20, 20]}}
        with self.assertRaisesRegex(ValueError, "access_row source_ref must match a non-overlay view_unit"):
            tools.extract(self.store, task, {"corrections": [forged]})
        self.assertEqual({path: path.read_bytes() for path in directory.rglob("*.json")}, before)

        result = tools.extract(self.store, task, {"corrections": [change]})
        self.assertTrue(all(entry["reused"] for entry in result["region_results"].values()))
        self.assertEqual(result["status"], "needs_correction")
        self.assertEqual(result["relations"], {
            "inverter": {"unresolved": 1}, "mppt": {"unresolved": 1}, "terminal": {"unresolved": 1}})
        manifest = tools.read_artifact(self.store, task, "manifest")
        corrected = next(row for row in manifest["access_rows"] if row["row_id"] == target["row_id"])
        self.assertEqual(corrected["original"]["string_id"], "Q0-01")
        self.assertEqual((corrected["original"]["seq"], corrected["original"]["location"]),
                         (1, "Roof A"))
        self.assertEqual(corrected["corrected"], {"string_id": "Q1-01"})
        self.assertEqual((corrected["correction_status"], corrected["basis"]),
                         ("inferred", change["basis"]))
        self.assertEqual((corrected["source_ref"], corrected["correction_source_ref"]),
                         (views["P2"], crop))
        self.assertFalse(any(key.endswith("_ref") for key in corrected["original"]))
        untouched = next(row for row in manifest["access_rows"] if row["row_id"] == blank["row_id"])
        self.assertEqual((untouched.get("blank"), untouched.get("reserved"), untouched["string_id"],
                          untouched.get("original")), (True, None, None, None))

        topology = tools.read_artifact(self.store, task, "topology")
        record, = topology["access_row_corrections"]
        self.assertEqual((record["row_id"], record["corrected"], record["correction_status"]),
                         (target["row_id"], {"string_id": "Q1-01"}, "inferred"))
        self.assertEqual((record["basis"], record["source_ref"], record["correction_source_ref"]),
                         (change["basis"], views["P2"], crop))
        connection, = topology["connection_observations"]
        self.assertEqual((connection["inverter_id"], connection["mppt"], connection["terminal"]),
                         ("Q1", "MPPT1", "PV02"))
        self.assertEqual((connection["inverter_status"], connection["mppt_status"],
                          connection["terminal_status"]), ("inferred", "inferred", "inferred"))
        self.assertEqual({connection["inverter_basis"], connection["mppt_basis"],
                          connection["terminal_basis"]}, {"access_row_inferred"})
        self.assertEqual(connection["access_row_correction_ids"], [target["row_id"]])

        confirmed = tools.extract(self.store, task, {"corrections": [{**change, "status": "confirmed"}]})
        self.assertTrue(all(entry["reused"] for entry in confirmed["region_results"].values()))
        self.assertEqual(confirmed["relations"], {
            "inverter": {"confirmed": 1}, "mppt": {"confirmed": 1}, "terminal": {"confirmed": 1}})
        top = tools.read_artifact(self.store, task, "topology")
        self.assertEqual(top["access_row_corrections"][0]["correction_status"], "confirmed")
        self.assertEqual((self.root / "book.pdf").read_bytes(), original_bytes)


if __name__ == "__main__":
    unittest.main()
