import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ezdxf
import pymupdf
from PIL import Image

import minimal_pipeline as pipeline


def wiring_pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        doc.save(path)


def two_page_pdf(path):
    with pymupdf.open() as doc:
        page = doc.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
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


def view_and_classify(task, units):
    for unit_id, item in units.items():
        pipeline.view_unit(task, unit_id)
        item.setdefault("reason", "synthetic drawing review")
    return pipeline.classify_units(task, units)


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.saved = (pipeline.WORKSPACE, pipeline.RUNS)
        pipeline.WORKSPACE = self.root
        pipeline.RUNS = self.root / "runs"

    def tearDown(self):
        pipeline.WORKSPACE, pipeline.RUNS = self.saved
        self.temp.cleanup()

    def test_pdf_extraction_writes_topology(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        view_and_classify(found["task_id"], {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = pipeline.extract(found["task_id"], wiring_config())
        self.assertEqual(result["status"], "needs_correction")
        self.assertGreater(result["open_issues"], 0)
        topology = pipeline.read_artifact(found["task_id"], "topology")
        self.assertEqual(topology["summary"]["module_count"], 2)
        self.assertEqual(topology["summary"]["string_count"], 1)
        string = topology["strings"][0]
        self.assertEqual(string["string_id"], "Q1-01")
        self.assertEqual(len(string["ordered_module_ids"]), 2)
        self.assertEqual(string["edges"], [[string["ordered_module_ids"][0], string["ordered_module_ids"][1]]])
        self.assertNotIn("sha256", topology["source"])

    def test_manual_manifest_skips_extraction(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        view_and_classify(found["task_id"], {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(found["task_id"], {"mode": "manual_pdf", "manifest": manual_manifest()})
        topology = pipeline.read_artifact(found["task_id"], "topology")
        self.assertEqual(topology["summary"]["assigned_module_count"], 2)
        self.assertEqual(topology["strings"][0]["module_count"], 2)
        self.assertEqual(pipeline.read_artifact(found["task_id"], "result")["status"], "needs_correction")

    def test_grid_manifest_uses_station_merger_and_keeps_gaps(self):
        from test_minimal_compile import gap_manifest

        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = pipeline.extract(task, {"mode": "manual_pdf", "manifest": gap_manifest()})
        self.assertEqual(result["merge"]["duplicate_routes"], 0)
        string, = pipeline.read_artifact(task, "topology")["strings"]
        self.assertEqual(string["missing_module_ids"], ["R01C03"])
        self.assertEqual(string["edges"], [["R01C01", "R01C02"]])

    def test_cad_extraction_orders_members(self):
        wiring_dxf(self.root / "probe.dxf")
        found = pipeline.discover("probe.dxf")
        view_and_classify(found["task_id"], {"L1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(found["task_id"], cad_config())
        topology = pipeline.read_artifact(found["task_id"], "topology")
        self.assertEqual(topology["summary"]["module_count"], 2)
        string = topology["strings"][0]
        self.assertEqual(string["string_id"], "A-01")
        self.assertEqual(len(string["ordered_module_ids"]), 2)
        self.assertEqual(len(string["edges"]), 1)

    def test_units_can_be_classified_and_viewed(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        self.assertEqual([unit["unit_id"] for unit in found["units"]], ["P1"])
        data, meta = pipeline.view_unit(task, "P1")
        self.assertTrue(data.startswith(b"\x89PNG"))
        self.assertEqual(meta["page"], 1)
        summary = pipeline.classify_units(task, {
            "P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}})
        self.assertEqual(summary["extract"], 1)
        ledger = pipeline.read_artifact(task, "units")
        self.assertEqual(ledger["decisions"]["P1"]["decision"], "extract")

    def test_units_drive_pdf_extraction(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["status"], "needs_correction")
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        self.assertEqual(result["topology_summary"]["series_edge_count"], 1)

    def test_units_drive_cad_extraction(self):
        wiring_dxf(self.root / "probe.dxf")
        found = pipeline.discover("probe.dxf")
        task = found["task_id"]
        view_and_classify(task, {"L1": {"roles": ["wiring"], "decision": "extract"}})
        config = cad_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "p"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["units"], ["L1"])
        self.assertEqual(result["unit_results"]["L1"]["status"], "done")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        self.assertEqual(result["topology_summary"]["string_count"], 1)
        self.assertEqual(result["topology_summary"]["series_edge_count"], 1)

    def test_unit_manual_labels_replace_native_text(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                        "labels": [{"id": "A-01", "bbox": [34, 35, 60, 42], "count": 2}]}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["status"], "needs_correction")
        topology = pipeline.read_artifact(task, "topology")
        self.assertEqual(topology["strings"][0]["string_id"], "A-01")
        self.assertEqual(topology["strings"][0]["label_text"], "A-01")
        self.assertEqual(topology["strings"][0]["group_id"], "A")
        self.assertEqual(topology["summary"]["strings_with_inverter"], 1)

    def test_unlabeled_routes_get_label_candidates(self):
        unlabeled_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["label_candidates"], 1)
        candidates = pipeline.read_artifact(task, "labels")
        self.assertEqual(len(candidates["P1"]), 1)
        self.assertEqual(len(candidates["P1"][0]["bbox"]), 4)
        self.assertTrue(candidates["P1"][0]["route_id"])

    def test_partial_unit_failure_is_reported(self):
        two_page_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        view_and_classify(task, {
            "P1": {"roles": ["wiring"], "decision": "extract"},
            "P2": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")
        self.assertEqual(result["unit_results"]["P2"]["status"], "failed")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        topology = pipeline.read_artifact(task, "topology")
        self.assertTrue(any(item.get("reason") == "unit_failed" for item in topology["unresolved"]))
        failure, = [item for item in topology["unresolved"] if item["type"] == "unit_failed"]
        with self.assertRaisesRegex(ValueError, "evidence question"):
            pipeline.extract(task, {"corrections": [
                {"type": "unresolved", "issue_id": failure["issue_id"], "reason": "empty sheet",
                 "checked_refs": [{"unit_id": "P2"}]}]})
        self.assertEqual(pipeline.read_artifact(task, "result")["status"], "failed")

    def test_reference_access_is_classified_and_read_separately(self):
        wiring_pdf(self.root / "book.pdf")
        wiring_dxf(self.root / "table.dxf")
        found = pipeline.discover("book.pdf", {"table": "table.dxf"})
        task = found["task_id"]
        self.assertEqual(found["units"][1]["source_ref"]["source_id"], "table")
        view_and_classify(task, {"ref1-L1": {"roles": ["access"], "decision": "reference",
                                             "access": {"access_table_layer": "01"}}})
        table = {"region_id": "ref1-L1-R1", "rows": [{"row_id": "ref1-L1-R1-INV1-INV1-01", "string_id": "INV1-01",
                                                     "group_id": "INV1"}]}
        with patch("region_extraction.read_region_access", return_value=table) as read, patch.object(
                pipeline, "apply_region_access") as join:
            pipeline.extract(task, wiring_config())
        drawing, region = read.call_args.args
        self.assertEqual(drawing, self.root / "table.dxf")
        self.assertEqual(region["layout"], "Model")
        self.assertEqual(region["access"]["access_table_layer"], "01")
        join.assert_called_once()

    def test_pdf_units_merge_access_specs(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring", "access"], "decision": "extract",
                                        "access": {"title": "直流配置表", "data_x_bounds_pt": [0, 10]}}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        with self.assertRaisesRegex(ValueError, "P1-R2.*row_tolerance_pt"):
            pipeline.extract(task, config)
        self.assertFalse((pipeline.RUNS / task / "regions").exists())
        config["calibration"] = {"access_tables": [{"page": 1, "row_tolerance_pt": 1, "column_tolerance_pt": 3}]}
        table = {"region_id": "P1-R2", "rows": [{"row_id": "P1-R2-Q1-Q1-01", "string_id": "Q1-01",
                                                "group_id": "Q1"}]}
        with patch("region_extraction.read_region_access", return_value=table) as read, patch.object(
                pipeline, "apply_region_access") as join:
            result = pipeline.extract(task, config)
        self.assertEqual(read.call_args.args[1]["page"], 1)
        self.assertEqual(read.call_args.args[1]["access"]["title"], "直流配置表")
        self.assertEqual(len(join.call_args.args[0]["routes"]), 1)
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["duplicates"], [])
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")

    def test_overview_counts_prompt_review_without_dropping_independent_roofs(self):
        with pymupdf.open() as document:
            for number, count in enumerate((4, 2, 2), 1):
                page = document.new_page(width=200, height=100)
                for index in range(count):
                    left = 20 + index * 26
                    page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((15, 45), (20 + count * 26, 45), color=(0, .5, 0), width=.65)
                page.insert_text((24, 41), f"Q{number}-01({count})", fontsize=8)
            document.save(self.root / "roofs.pdf")
        task = pipeline.discover("roofs.pdf")["task_id"]
        summary = view_and_classify(task, {unit: {"decision": "extract", "roles": ["wiring"]}
                                           for unit in ("P1", "P2", "P3")})
        self.assertEqual(summary["overlap_review"], {"overview": "P1", "outline_counts": {"P1": 4, "P2": 2, "P3": 2}})
        self.assertEqual(summary["duplicate_of"], {})
        self.assertEqual(pipeline.extract(task)["topology_summary"]["module_count"], 8)
        reference = pipeline.classify_units(task, {"P1": {"decision": "reference", "roles": ["drawing"]}})
        self.assertEqual(reference["overlap_review"], summary["overlap_review"])
        self.assertEqual(reference["wiring_units"], ["P2", "P3"])
        self.assertEqual(reference["duplicate_of"], {})
        self.assertEqual(pipeline.extract(task)["topology_summary"]["module_count"], 4)
        duplicate = pipeline.classify_units(task, {"P1": {"duplicate_of": "P2"}})
        self.assertNotIn("overlap_review", duplicate)
        reviewed = pipeline.classify_units(task, {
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
        task = pipeline.discover("book.pdf")["task_id"]
        config = wiring_config()
        config["scope"]["regions"][0]["pages"] = [1, 2]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"},
                                 "P2": {"roles": ["wiring"], "decision": "extract"}})
        result = pipeline.extract(task, config)
        manifest = pipeline.read_artifact(task, "manifest")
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
        task = pipeline.discover("book.pdf")["task_id"]
        summary = view_and_classify(task, {unit: {"roles": ["wiring"], "decision": "extract"} for unit in ("P1", "P2")})
        self.assertEqual(summary["scan_review"], ["P2"])
        result = pipeline.extract(task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P2"])
        self.assertEqual(list(result["region_results"]), ["P1-R1"])
        issues = pipeline.read_artifact(task, "issues")["issues"]
        issue, = [entry for entry in issues if entry["type"] == "unclassified"]
        self.assertIn("raster_wiring", issue["description"])
        self.assertFalse(issue["can_defer"])
        pipeline.classify_units(task, {"P2": {"roles": ["system"], "decision": "reference",
                                              "reason": "connection diagram"}})
        reviewed = pipeline.extract(task)
        self.assertEqual(reviewed["pending_units"], [])
        self.assertTrue(reviewed["region_results"]["P1-R1"]["reused"])
        pipeline.classify_units(task, {"P2": {"roles": ["wiring"], "decision": "extract",
                                              "reason": "scanned array"}})
        scan = {"raster_wiring": {"component_bounds_pt": [20, 30, 95, 65], "component_size_pt": [[18, 22], [8, 12]],
                                  "ink_threshold": 240, "port_bounds_pt": [100, 10, 130, 70], "port_max_gap_pt": 1,
                                  "port_ink_threshold": 160, "port_arm_min_pt": 2, "port_min_height_pt": 6,
                                  "port_text_offsets_pt": [1, 10]},
                "label": {"style": "outlined_text", "id_pattern": "(Q1-01)", "raster_outline_bounds_pt": [0, 0, 20, 20],
                          "glyph_height_pt": [4, 10], "baseline_tolerance_pt": 1, "character_gap_pt": 2}}
        configured = pipeline.extract(task, {"parameters": {"scan": scan}, "unit_parameters": {"P2": "scan"},
                                             "calibration": {"glyph_distance": 0.1}})
        self.assertEqual(configured["pending_units"], [])
        self.assertEqual(configured["region_results"]["P2-R1"]["modules"], 2)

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
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {unit: {"roles": ["wiring"], "decision": "extract"} for unit in ("P1", "P2")})
        result = pipeline.extract(task)
        review = result["region_results"]["P2-R1"]
        self.assertEqual(review["status"], "needs_correction")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        marked, = review["outline_review"]
        self.assertEqual(marked["source_ref"]["bbox"], [90, 40, 110, 50])
        with self.assertRaisesRegex(ValueError, "P2-R1.*seqnos"):
            pipeline.extract(task, {"outline_reviews": {"P2-R1": [{"seqnos": [999], "reason": "wrong"}]}})
        exclusions = [{"seqnos": marked["source_ref"]["seqnos"], "reason": "roof opening"}]
        corrected = pipeline.extract(task, {"outline_reviews": {"P2-R1": exclusions}})
        self.assertTrue(corrected["region_results"]["P1-R1"]["reused"])
        self.assertEqual(corrected["region_results"]["P2-R1"]["modules"], 2)
        options = corrected["region_results"]["P2-R1"]["parameters"]
        self.assertEqual(options["module"].pop("exclude_outlines"), exclusions)
        self.assertEqual(options, review["parameters"])
        self.assertTrue(pipeline.extract(task)["region_results"]["P2-R1"]["reused"])

    def test_automatic_outlines_without_routes_require_calibration(self):
        with pymupdf.open() as document:
            page = document.new_page(width=140, height=90)
            for left in (32, 60):
                page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4))
            page.draw_rect((10, 10, 120, 80), color=(0, 0, 1))
            page.draw_line((25, 20), (84, 20), color=(0, .5, 0))
            document.save(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = pipeline.extract(task)
        self.assertEqual(result["region_results"]["P1-R1"]["status"], "needs_correction")
        record = pipeline.read_json(pipeline.RUNS / task / "regions/P1-R1/extraction.json")
        self.assertEqual(len(record["manifest"]["inventory"]["modules"]), 2)
        self.assertFalse(pipeline.extract(task)["region_results"]["P1-R1"]["reused"])

    def test_partial_scope_cannot_claim_delivery(self):
        two_page_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        first = pipeline.extract(task)
        self.assertEqual(first["status"], "needs_classification")
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        result = pipeline.extract(task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P2"])
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        view_and_classify(task, {"P2": {"decision": "ignore", "roles": [], "reason": "blank"}})
        with self.assertRaisesRegex(ValueError, "not been produced"):
            pipeline.read_artifact(task, "result")
        resumed = pipeline.extract(task)
        self.assertEqual(resumed["status"], "needs_correction")
        self.assertTrue(resumed["region_results"]["P1-R1"]["reused"])

    def test_explicit_scope_and_classification_have_the_same_station_result(self):
        wiring_pdf(self.root / "book.pdf")
        explicit = pipeline.discover("book.pdf")["task_id"]
        classified = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(explicit, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(explicit, wiring_config())
        view_and_classify(classified, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(classified, {"parameters": wiring_config()["parameters"]})
        for role in ("manifest", "topology", "issues"):
            self.assertEqual(pipeline.read_artifact(explicit, role), pipeline.read_artifact(classified, role))

    def test_equal_scores_with_different_geometry_need_review(self):
        with pymupdf.open() as document:
            page = document.new_page(width=140, height=90)
            for offset, shade in ((0, .4), (60, .8)):
                for left in (12, 38):
                    page.draw_rect((left + offset, 40, left + offset + 20, 50), color=(shade,) * 3, width=.4)
            page.draw_line((10, 45), (121, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
            document.save(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"decision": "extract", "roles": ["wiring"]}})
        result = pipeline.extract(task)
        self.assertEqual(result["status"], "needs_correction")
        problem, = [entry for entry in pipeline.read_artifact(task, "issues")["issues"]
                    if entry["type"] == "ambiguous_calibration"]
        first, second = problem["candidates"]
        self.assertEqual(first["score"], second["score"])
        self.assertNotEqual(first["sample_paths"], second["sample_paths"])
        self.assertEqual(problem["source_ref"]["unit_id"], "P1")

    def test_label_electrical_and_evidence_review_reuse_original_route(self):
        unlabeled_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(task, wiring_config())
        issues = pipeline.read_artifact(task, "issues")["issues"]
        missing, = [item for item in issues if item["type"] == "missing_label"]
        target = {key: missing[key] for key in ("region_id", "route_id")}
        view = missing["source_ref"]
        image, meta = pipeline.view_unit(task, view["unit_id"], view["bbox"], overlay=True)
        self.assertTrue(meta["overlay"])
        self.assertTrue(image.startswith(b"\x89PNG"))
        with patch("region_extraction.prepare_pdf", side_effect=AssertionError("geometry rerun")):
            result = pipeline.extract(task, {"corrections": [
                {**target, "type": "label", "string_id": "INV-A-03", "count": 2, "bbox": [35, 36, 65, 40]}]})
            self.assertEqual(result["label_candidates"], 0)
            self.assertTrue(result["region_results"]["P1-R1"]["reused"])
            remaining = pipeline.read_artifact(task, "issues")["issues"]
            self.assertTrue(remaining)
            self.assertFalse({"missing_label", "no_labels"} & {item["type"] for item in remaining})
            deferred = [{"type": "unresolved", "issue_id": item["issue_id"], "reason": "No table on sheet",
                         "checked_refs": [{"unit_id": "P1"}]} for item in remaining]
            self.assertEqual(pipeline.extract(task, {"corrections": deferred})["status"], "completed_with_unresolved")
            final = pipeline.extract(task, {"corrections": [
                {**target, "type": "electrical", "inverter_id": "INV-A", "mppt": "MPPT1",
                 "terminal": "PV1", "basis": "Explicit connection shown on drawing"}]})
        self.assertEqual(final["status"], "completed")
        self.assertEqual(final["relations"]["mppt"]["confirmed"], 1)
        self.assertEqual(pipeline.read_artifact(task, "topology")["strings"][0]["string_id"], "INV-A-03")

    def test_misspelled_inverter_rejects_entire_batch_even_with_mppt(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(task, wiring_config())
        before = pipeline.read_artifact(task, "topology")
        route = before["strings"][0]["route_id"]
        change = {"type": "electrical", "region_id": "P1-R1", "route_id": route, "basis": "System diagram"}
        for fields in ({}, {"mppt": "MPPT1"}):
            with self.subTest(fields=fields):
                with self.assertRaisesRegex(ValueError, rf"corrections\[1\].*{route}.*inverter.*inverter_id"):
                    pipeline.extract(task, {"corrections": [
                        {**change, "terminal": "PV1"}, {**change, "inverter": "Q1", **fields}]})
                self.assertEqual(pipeline.read_artifact(task, "corrections")["corrections"], [])
                self.assertEqual(pipeline.read_artifact(task, "topology"), before)

    def test_incorrect_route_id_is_not_applied(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(task, wiring_config())
        change = {"type": "label", "region_id": "P1-R1", "route_id": "old", "string_id": "X-3", "bbox": [1, 2, 3, 4]}
        pipeline.extract(task, {"corrections": [change]})
        stale, = [item for item in pipeline.read_artifact(task, "issues")["issues"] if item["type"] == "stale_correction"]
        self.assertFalse(stale["can_defer"])
        self.assertEqual(pipeline.read_artifact(task, "topology")["strings"][0]["string_id"], "Q1-01")
        pipeline.extract(task, {"corrections": [{**change, "remove": True}]})
        self.assertEqual(pipeline.read_artifact(task, "corrections")["corrections"], [])

    def test_module_check_uses_saved_design_and_corrected_string_counts(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "Roof wiring"}})
        totals = {"module_count": 2, "source_ref": {"page": 1}}
        initial = pipeline.extract(task, {"declared_totals": totals})
        self.assertEqual(initial["module_check"], {"design": 2, "inventory": 2, "assigned": 2,
                                                   "string_total": 2, "consistent": True})
        string, = pipeline.read_artifact(task, "topology")["strings"]
        change = {"type": "label", "region_id": string["region_id"], "route_id": string["route_id"],
                  "string_id": string["string_id"], "bbox": string["source_ref"]["bbox"], "count": 3}
        corrected = pipeline.extract(task, {"corrections": [change]})
        self.assertEqual(corrected["module_check"], {"design": 2, "inventory": 2, "assigned": 2,
                                                     "string_total": 3, "consistent": False})
        mismatch, = [item for item in pipeline.read_artifact(task, "issues")["issues"]
                     if item["type"] == "count_mismatch"]
        self.assertEqual(mismatch["source_ref"]["unit_id"], "P1")

    def test_module_check_does_not_sum_missing_counts(self):
        unlabeled_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        initial = pipeline.extract(task, wiring_config())
        self.assertIsNone(initial["module_check"]["string_total"])
        self.assertIsNone(initial["module_check"]["consistent"])
        result = pipeline.extract(task, {"declared_totals": {"module_count": 3, "source_ref": {"page": 1}}})
        self.assertFalse(result["module_check"]["consistent"])
        mismatch, = [item for item in pipeline.read_artifact(task, "issues")["issues"]
                     if item["type"] == "declared_total_mismatch"]
        self.assertEqual(mismatch["source_ref"]["page"], 1)

    def test_unknown_parameters_preserve_previous_plan_settings_and_result(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        totals = {"module_count": 2, "source_ref": {"page": 1}}
        result = pipeline.extract(task, {"declared_totals": totals})
        self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)
        directory = pipeline.RUNS / task
        previous = {path: path.read_bytes() for path in directory.rglob("*.json")}
        for config in ({"by_role": {"wiring": "view"}}, {"unit_parameters": {"P1": "view"}},
                       {"scope": {"regions": [{"page": 1, "parameters": "view"}]}}):
            with self.subTest(config=config):
                with self.assertRaisesRegex(ValueError, "Unknown parameters group 'view'.*P1-R1"):
                    pipeline.extract(task, config)
                self.assertEqual({path: path.read_bytes() for path in directory.rglob("*.json")}, previous)
        configured = pipeline.extract(task, {"by_role": {"wiring": "view"},
                                             "parameters": wiring_config()["parameters"]})
        self.assertEqual(configured["units"], ["P1"])

    def test_clear_saved_invalid_role_restores_automatic_measurement(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        settings = pipeline.RUNS / task / "settings.json"
        totals = {"module_count": 2, "source_ref": {"page": 1}}
        pipeline.write_json(settings, {"declared_totals": totals, "by_role": {"wiring": "view"}})
        with self.assertRaisesRegex(ValueError, "Unknown parameters group 'view'"):
            pipeline.extract(task)
        result = pipeline.extract(task, {"by_role": {}})
        self.assertEqual(result["topology_summary"]["assigned_module_count"], 2)
        self.assertEqual(pipeline.read_json(settings), {"declared_totals": totals, "by_role": {}})

    def test_automatic_parameters_for_pdf_and_cad(self):
        for file_name, fixture, unit_id in (("book.pdf", wiring_pdf, "P1"), ("plan.dxf", wiring_dxf, "L1")):
            with self.subTest(name=file_name):
                fixture(self.root / file_name)
                task = pipeline.discover(file_name)["task_id"]
                view_and_classify(task, {unit_id: {"roles": ["wiring"], "decision": "extract"}})
                result = pipeline.extract(task)
                self.assertEqual(result["topology_summary"]["assigned_module_count"], 2, result)
                self.assertEqual(result["topology_summary"]["series_edge_count"], 1)

    def test_source_replaced_invalidates_geometry(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.extract(task, wiring_config())
        unlabeled_pdf(self.root / "book.pdf")
        result = pipeline.extract(task)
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
        found = pipeline.discover("book.pdf", {"table": "table.dxf"})
        task = found["task_id"]
        view_and_classify(task, {
            "P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"},
            "ref1-L1": {"decision": "reference", "roles": ["access"], "reason": "table",
                        "access": {"access_table_layer": "grid", "inverter_group": ["Q1=INV"]}},
            "ref1-L2": {"decision": "ignore", "roles": [], "reason": "empty paper space"}})
        result = pipeline.extract(task, wiring_config())
        self.assertEqual(result["relations"]["inverter"], {"confirmed": 1})
        row, = pipeline.read_artifact(task, "manifest")["access_rows"]
        self.assertEqual(row["mppt"], "MPPT1")
        self.assertEqual(row["source_id"], "table")
        result = pipeline.extract(task, {"corrections": [
            {"type": "access_row", "region_id": row["region_id"], "row_id": row["row_id"],
             "mppt": "MPPT3", "terminal": "PV1", "basis": "Read the original table cell"}]})
        self.assertTrue(all(entry["reused"] for entry in result["region_results"].values()))
        self.assertEqual(result["status"], "completed", pipeline.read_artifact(task, "issues"))
        self.assertEqual(pipeline.read_artifact(task, "manifest")["access_rows"][0]["original"]["mppt"], "MPPT1")
        row, = pipeline.read_artifact(task, "topology")["electrical_topology"]["string_connections"]
        self.assertEqual((row["inverter_id"], row["mppt"], row["terminal"]), ("INV", "MPPT3", "PV1"))

    def test_table_only_does_not_invent_a_path_or_members(self):
        from test_region_access import access_table_dxf

        access_table_dxf(self.root / "table.dxf")
        task = pipeline.discover("table.dxf")["task_id"]
        view_and_classify(task, {
            "L1": {"roles": ["access"], "decision": "reference", "reason": "table",
                   "access": {"access_table_layer": "grid", "access_text_layer": ["counts"],
                              "inverter_group": ["INV1=INV"]}},
            "L2": {"decision": "ignore", "roles": [], "reason": "empty"}})
        result = pipeline.extract(task)
        self.assertEqual(result["status"], "needs_correction")
        string, = pipeline.read_artifact(task, "topology")["strings"]
        self.assertEqual((string["string_id"], string["declared_module_count"]), ("INV1-01", 2))
        self.assertEqual(string["member_ids"], [])
        self.assertEqual(string["edges"], [])
        kinds = {item["type"] for item in pipeline.read_artifact(task, "issues")["issues"]}
        self.assertIn("missing_route", kinds)
        self.assertNotIn("count_mismatch", kinds)

    def test_access_table_without_matching_header_needs_correction(self):
        access_table_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["access"], "decision": "extract", "reason": "access table",
                                        "access": access_config(title="直流组串接入表")}})
        result = pipeline.extract(task)
        region = result["region_results"]["P1-R1"]
        self.assertEqual(region["status"], "needs_correction")
        self.assertIn("Check the header", region["error"])
        record = pipeline.read_json(pipeline.RUNS / task / "regions/P1-R1/extraction.json")
        self.assertEqual(record["status"], "needs_correction")
        self.assertEqual(record["table"]["rows"], [])
        evidence, = [item for item in record["table"]["unresolved"] if item.get("configured_title")]
        self.assertEqual(evidence["configured_title"], "直流组串接入表")
        self.assertEqual(evidence["source_ref"]["page"], 1)
        problem, = [item for item in pipeline.read_artifact(task, "issues")["issues"]
                    if item["type"] == "no_calibration"]
        self.assertEqual(problem["region_id"], "P1-R1")
        self.assertIn("Check the header", problem["description"])

    def test_access_table_header_from_the_page_parses_rows(self):
        access_table_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"roles": ["access"], "decision": "extract", "reason": "access table",
                                        "access": access_config()}})
        result = pipeline.extract(task)
        self.assertEqual(result["region_results"]["P1-R1"]["status"], "done")
        record = pipeline.read_json(pipeline.RUNS / task / "regions/P1-R1/extraction.json")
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
        task = pipeline.discover("book.pdf")["task_id"]
        view_and_classify(task, {"P1": {"decision": "extract", "regions": [
            {"role": "wiring", "region_id": "north", "bounds": [0, 0, 140, 90]}]}})
        pipeline.extract(task)
        self.assertIn("unexplained_array", {entry["type"] for entry in pipeline.read_artifact(task, "issues")["issues"]})
        pipeline.classify_units(task, {"P1": {"regions": [
            {"role": "wiring", "region_id": "south", "bounds": [0, 90, 140, 180]}]}})
        result = pipeline.extract(task)
        self.assertEqual(result["topology_summary"]["module_count"], 4)
        self.assertIsNone(result["module_check"]["string_total"])
        self.assertNotIn("unexplained_array", {entry["type"] for entry in pipeline.read_artifact(task, "issues")["issues"]})
        missing, = pipeline.read_artifact(task, "labels")["P1"]
        self.assertEqual(missing["region_id"], "south")
        result = pipeline.extract(task, {"corrections": [
            {"type": "label", "region_id": "south", "route_id": missing["route_id"], "string_id": "Q1-02",
             "bbox": [34, 124, 65, 131], "count": 3}]})
        self.assertTrue(all(entry["reused"] for entry in result["region_results"].values()))
        strings = pipeline.read_artifact(task, "topology")["strings"]
        self.assertEqual({entry["label_text"] for entry in strings}, {"Q1-01(2)", "Q1-02"})
        self.assertIn("count_mismatch", {entry["type"] for entry in pipeline.read_artifact(task, "issues")["issues"]})
        north, = [entry for entry in strings if entry["region_id"] == "north"]
        balanced = pipeline.extract(task, {"declared_totals": {"module_count": 4, "source_ref": {"page": 1}},
                                            "corrections": [{"type": "label", "region_id": "north",
                                                             "route_id": north["route_id"], "string_id": "Q1-01",
                                                             "bbox": north["source_ref"]["bbox"], "count": 1}]})
        self.assertEqual(balanced["module_check"]["string_total"], 4)
        self.assertFalse(balanced["module_check"]["consistent"])
        pipeline.classify_units(task, {"P1": {"regions": [
            {"role": "wiring", "region_id": "south", "bounds": [0, 91, 140, 178]}]}})
        result = pipeline.extract(task)
        self.assertTrue(result["region_results"]["north"]["reused"])
        self.assertFalse(result["region_results"]["south"]["reused"])

    def test_classifying_before_viewing_stays_pending(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        pipeline.classify_units(task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                             "reason": "module array"}})
        pipeline.view_unit(task, "P1")
        result = pipeline.extract(task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P1"])
        self.assertEqual(result["topology_summary"]["module_count"], 0)

    def test_scope_alone_cannot_extract_before_viewing(self):
        two_page_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        result = pipeline.extract(task, wiring_config())
        self.assertEqual(result["status"], "needs_classification")
        self.assertEqual(result["pending_units"], ["P1", "P2"])
        self.assertEqual(result["topology_summary"]["module_count"], 0)

    def test_resubmitting_after_viewing_activates_the_decision(self):
        wiring_pdf(self.root / "book.pdf")
        task = pipeline.discover("book.pdf")["task_id"]
        pipeline.classify_units(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        pipeline.view_unit(task, "P1")
        pipeline.classify_units(task, {"P1": {"reason": "module array seen on the drawing"}})
        result = pipeline.extract(task, wiring_config())
        self.assertEqual(result["status"], "needs_correction")
        self.assertEqual(result["pending_units"], [])
        self.assertEqual(result["topology_summary"]["module_count"], 2)

    def test_read_artifact_rejects_unknown_role(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        with self.assertRaises(ValueError):
            pipeline.read_artifact(found["task_id"], "audit")

    def test_bitmap_input_is_rejected(self):
        Image.new("RGB", (8, 8), "white").save(self.root / "scan.png")
        with self.assertRaisesRegex(ValueError, "Unsupported drawing format"):
            pipeline.discover("scan.png")


if __name__ == "__main__":
    unittest.main()
