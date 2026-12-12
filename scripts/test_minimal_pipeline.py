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
        result = pipeline.extract(found["task_id"], wiring_config())
        self.assertEqual(result["status"], "done")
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
        pipeline.extract(found["task_id"], {"mode": "manual_pdf", "manifest": manual_manifest()})
        topology = pipeline.read_artifact(found["task_id"], "topology")
        self.assertEqual(topology["summary"]["assigned_module_count"], 2)
        self.assertEqual(topology["strings"][0]["module_count"], 2)
        self.assertEqual(pipeline.read_artifact(found["task_id"], "result")["status"], "done")

    def test_cad_extraction_orders_members(self):
        wiring_dxf(self.root / "probe.dxf")
        found = pipeline.discover("probe.dxf")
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
        pipeline.classify_units(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        self.assertEqual(result["topology_summary"]["series_edge_count"], 1)

    def test_units_drive_cad_extraction(self):
        wiring_dxf(self.root / "probe.dxf")
        found = pipeline.discover("probe.dxf")
        task = found["task_id"]
        pipeline.classify_units(task, {"L1": {"roles": ["wiring"], "decision": "extract"}})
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
        pipeline.classify_units(task, {"P1": {"roles": ["wiring"], "decision": "extract",
                                             "labels": [{"id": "A-01", "bbox": [34, 35, 60, 42], "count": 2}]}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["status"], "done")
        topology = pipeline.read_artifact(task, "topology")
        self.assertEqual(topology["strings"][0]["string_id"], "A-01")
        self.assertEqual(topology["strings"][0]["label_text"], "A-01")
        self.assertEqual(topology["strings"][0]["group_id"], "A")
        self.assertEqual(topology["summary"]["strings_with_inverter"], 1)

    def test_unlabeled_routes_get_label_candidates(self):
        unlabeled_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        pipeline.classify_units(task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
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
        pipeline.classify_units(task, {
            "P1": {"roles": ["wiring"], "decision": "extract"},
            "P2": {"roles": ["wiring"], "decision": "extract"}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        result = pipeline.extract(task, config)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["units"], ["P1"])
        self.assertEqual(result["unit_results"]["P1"]["status"], "done")
        self.assertEqual(result["unit_results"]["P2"]["status"], "failed")
        self.assertEqual(result["topology_summary"]["module_count"], 2)
        topology = pipeline.read_artifact(task, "topology")
        self.assertTrue(any(item.get("reason") == "unit_failed" for item in topology["unresolved"]))

    def test_access_specs_are_read_from_unit_decisions(self):
        ledger = {"units": [{"unit_id": "P2", "source_ref": {"page": 2}},
                            {"unit_id": "L1", "source_ref": {"layout": "Model"}}],
                  "decisions": {"P2": {"roles": ["access"], "access": {"title": "直流配置表"}},
                                "L1": {"roles": ["access"], "access": {"access_table_layer": "01"}}}}
        specs = pipeline._access_specs(ledger)
        self.assertEqual(specs[0]["page"], 2)
        self.assertEqual(specs[0]["spec"]["title"], "直流配置表")
        self.assertEqual(specs[1]["layout"], "Model")

    def test_pdf_units_merge_access_specs(self):
        wiring_pdf(self.root / "book.pdf")
        found = pipeline.discover("book.pdf")
        task = found["task_id"]
        pipeline.classify_units(task, {"P1": {"roles": ["wiring", "access"], "decision": "extract",
                                             "access": {"title": "直流配置表", "data_x_bounds_pt": [0, 10]}}})
        config = wiring_config()
        config.pop("scope")
        config["by_role"] = {"wiring": "view"}
        directory = pipeline._task_directory(task)
        source = Path(pipeline.read_json(directory / "task.json")["source"])
        def fake_prepare(source, calibration, prepared_dir, quiet=True):
            prepared_dir.mkdir(parents=True)
            (prepared_dir / "prepared.json").write_text("{}")

        with patch.object(pipeline, "prepare_pdf", side_effect=fake_prepare) as prepare, patch.object(
                pipeline, "build_pdf_manifest", return_value={
                    "inventory": {"modules": [{"module_id": "M1", "bbox": [0, 0, 1, 1]}]},
                    "labels": [], "routes": [], "unresolved": [], "source": {}}):
            manifest, units, duplicates, unit_results = pipeline._pdf_manifest_from_units(source, config, directory)
        calibration = prepare.call_args[0][1]
        self.assertEqual(calibration["access_tables"][0]["page"], 1)
        self.assertEqual(calibration["access_tables"][0]["title"], "直流配置表")
        self.assertEqual(units, ["P1"])
        self.assertEqual(duplicates, [])
        self.assertEqual(unit_results["P1"]["status"], "done")

    def test_merge_strings_dedupes_and_flags_continuations(self):
        manifest = {"labels": [{"string_id": "A", "expected_count": 2}, {"string_id": "A"}],
                    "routes": [{"string_id": "A", "ordered_module_ids": ["M1", "M2"]},
                               {"string_id": "A", "ordered_module_ids": ["M1", "M2"]},
                               {"string_id": "A", "ordered_module_ids": ["M3", "M4"]}],
                    "inventory": {"modules": []}, "unresolved": [], "source": {}}
        merge = pipeline._merge_strings(manifest)
        self.assertEqual(merge["duplicate_routes"], 1)
        self.assertEqual(merge["continuations"], 1)
        self.assertEqual([route["string_id"] for route in manifest["routes"]], ["A", "A@3"])
        self.assertEqual([label["string_id"] for label in manifest["labels"]], ["A", "A@3"])
        self.assertEqual(manifest["source"]["unit_merge"]["continuations"][0]["renamed_to"], "A@3")
        self.assertEqual(len(manifest["unresolved"]), 1)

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
