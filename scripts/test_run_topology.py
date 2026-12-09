"""Exercise the public task CLI and verify its delivery contract."""

import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest

import ezdxf
from PIL import Image
import pymupdf

from inspect_source import source_info
from test_compile_topology import sample


class TaskCLI:
    def __init__(self, test, root, drawing, **values):
        self.test = test
        self.root = root / "unified-result"
        self.path = root / "task.json"
        self.task = {"schema_version": "2.0", "source": {"path": drawing.name},
                     "output_dir": self.root.name, **values}

    def call(self, action, code=0, *options):
        self.path.write_text(json.dumps(self.task), encoding="utf-8")
        entry = Path(__file__).with_name("run_topology.py")
        process = subprocess.run([sys.executable, str(entry), action, str(self.path), *options],
                                 cwd=self.root.parent.parent, capture_output=True, text=True)
        self.test.assertEqual(process.returncode, code, process.stdout + process.stderr)
        result = json.loads(process.stdout)
        if action != "audit":
            self.test.assertEqual(result, json.loads((self.root / "result.json").read_text()))
        for item in result["artifacts"].values():
            path = self.root / item["path"]
            self.test.assertEqual(item["sha256"], source_info(path)["sha256"])
        return result

    def path_for(self, result, role):
        return self.root / result["artifacts"][role]["path"]

    def load(self, result, role):
        return json.loads(self.path_for(result, role).read_text())


class TaskContractTests(unittest.TestCase):
    def test_discovery_and_binding(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "plan.pdf"
            with pymupdf.open() as doc:
                for page in range(2):
                    doc.new_page().insert_text((15, 30), f"Drawing {page + 1}")
                doc.save(drawing)
            task = TaskCLI(self, root, drawing)
            found = task.call("discover")
            self.assertEqual(found["sources"]["main"]["sha256"], source_info(drawing)["sha256"])
            self.assertEqual(len(task.load(found, "discovery")["pages"]), 2)
            self.assertIn("scope_template", found["artifacts"])
            incomplete = task.call("extract", 2)
            self.assertEqual(incomplete["next_action"]["action"], "extract")
            self.assertEqual(incomplete["next_action"]["fields"], ["scope.regions"])
            self.assertEqual(task.call("discover")["artifacts"], found["artifacts"])
            other = root / "other.pdf"
            other.write_bytes(drawing.read_bytes())
            task.task["source"]["path"] = other.name
            bad = task.call("discover", 1)
            self.assertEqual(bad["diagnostics"][0]["code"], "source_changed")
            self.assertFalse(bad["artifacts"])

    def test_pdf_source_can_publish_a_manual_manifest(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "plan.pdf"
            with pymupdf.open() as doc:
                for page in range(2):
                    doc.new_page(width=100, height=100).insert_text((15, 30), f"Drawing {page + 1}")
                doc.save(drawing)
            task = TaskCLI(self, root, drawing,
                           extraction={"mode": "manual_pdf", "manifest": "manual.json",
                                       "expected_counts": {"module_count": 5}})
            inventory = task.call("discover")
            self.assertEqual(len(task.load(inventory, "discovery")["pages"]), 2)
            manual = sample()
            manual["source"] = {key: value for key, value in manual["source"].items() if key != "image_size_px"}
            manual["source"].update(name=drawing.name, coordinate_frame="drawing_xy",
                                    sha256=inventory["sources"]["main"]["sha256"])
            manual["labels"][0]["source_ref"] = {"source_id": "main", "page": 2,
                                                 "coordinate_frame": "pdf_display_pt", "bbox": [10, 12, 45, 40]}
            (root / "manual.json").write_text(json.dumps(manual))
            task.task["scope"] = {"regions": [{"pages": [1, 2], "decision": "reference", "reason": "Drawing notes",
                "evidence": {"labels": "unchecked", "series_wiring": "unchecked", "string_access": "unchecked"}}]}
            self.assertEqual(task.call("finalize", 2)["diagnostics"][0]["code"], "draft_required")
            self.assertEqual(task.call("extract")["status"], "needs_review")
            delivery = task.call("finalize")
            self.assertEqual(delivery["status"], "completed_with_unresolved")
            gates = task.load(delivery, "report")["coverage"]["gates"]
            self.assertEqual(gates["source_count"]["status"], "pass")
            self.assertEqual(gates["independent_holdout"]["status"], "not_checked")
            ref = task.load(delivery, "topology")["labels"][0]["source_ref"]
            self.assertEqual((ref["source_id"], ref["page"]), ("main", 2))
            task.task["extraction"] = {"mode": "pdf"}
            self.assertEqual(task.call("audit", 0, "--publication", delivery["publication_id"])["status"],
                             "completed_with_unresolved")

    def test_scope_routes_label_only_pdf_to_manual_without_preparing_geometry(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "label-only.pdf"
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).insert_text((15, 30), "String A-1")
                doc.new_page(width=100, height=100).insert_text((15, 30), "Drawing notes")
                doc.save(drawing)
            region = {"pages": [1], "decision": "extract", "reason": "Label beside a leader",
                      "evidence": {"labels": "present", "series_wiring": "absent", "string_access": "unchecked"},
                      "source_refs": [{"page": 1, "bbox": [10, 10, 80, 40]}]}
            task = TaskCLI(self, root, drawing, scope={"regions": [
                region, {"pages": [2], "decision": "exclude", "reason": "Notes"},
            ]})
            task.call("discover")
            self.assertEqual(task.call("extract", 2)["diagnostics"][0]["code"], "review_scope")
            region["decision"] = "reference"
            assessed = task.call("extract", 2)
            self.assertEqual(assessed["next_action"]["action"], "extract")
            report = task.load(assessed, "preflight_report")
            self.assertFalse(report["scope_assessment"]["has_vector_regions"])
            self.assertNotIn("calibration_candidates", report)
            self.assertEqual(task.call("extract", 2)["diagnostics"][0]["code"], "no_vector_regions")
            self.assertFalse((task.root / "work" / "engine" / "work" / "preflight").exists())

    def test_scope_returns_batch_measurements_before_extraction_configuration(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "book.pdf"
            with pymupdf.open() as doc:
                for _ in range(2):
                    page = doc.new_page(width=200, height=120)
                    page.draw_rect((30, 35, 50, 45), color=(0, 0, 1))
                    for start, end in [((60, 35), (80, 35)), ((80, 35), (80, 45)),
                                       ((80, 45), (60, 45)), ((60, 45), (60, 35))]:
                        page.draw_line(start, end, color=(0, 0, 1))
                    page.draw_line((15, 40), (100, 40), color=(0, .5, 0), width=.5)
                    page.insert_text((18, 60), "A1-01")
                doc.new_page(width=200, height=120).insert_text((15, 20), "Drawing notes")
                doc.save(drawing)
            task = TaskCLI(self, root, drawing, scope={"regions": [
                {"pages": [1, 2], "decision": "extract", "reason": "Wiring shown",
                 "evidence": {"labels": "present", "series_wiring": "present", "string_access": "unchecked"},
                 "source_refs": [{"page": page, "bbox": [10, 30, 105, 65]} for page in (1, 2)]},
                {"pages": [3], "decision": "exclude", "reason": "Notes"},
            ]})
            task.call("discover")
            result = task.call("extract", 2)
            preflight_report = task.load(result, "preflight_report")
            assessment = preflight_report["scope_assessment"]
            report = preflight_report["calibration_candidates"]
            self.assertEqual([region["page"] for region in report["regions"]], [1, 2])
            self.assertEqual(report["matching_measurement_groups"],
                             [[{"page": 1, "scope_region_index": 0}, {"page": 2, "scope_region_index": 0}]])
            region = report["regions"][0]
            self.assertEqual([r["measurement"] for r in report["regions"]], ["measured", "measured"])
            self.assertEqual(region["outline_candidates"][0]["size_pt"], [10, 20])
            self.assertEqual(region["outline_candidates"][0]["parameters"],
                             {"size_pt": [10, 20], "stroke": [0, 0, 1]})
            self.assertEqual(region["segmented_outline_candidates"][0]["size_pt"], [10, 20])
            self.assertEqual(region["native_label_candidates"][0]["label_text"], "A1-01")
            self.assertIn(.5, [candidate["width_pt"] for candidate in region["stroke_candidates"]])
            self.assertFalse((task.root / "work/engine/work/preflight").exists())

            crop = [45, 25, 105, 75]
            combined = task.task["scope"]["regions"][0]
            task.task["scope"]["regions"][:1] = [{**combined, "pages": [1], "bounds_pt": crop},
                                                 {**combined, "pages": [2]}]
            task.task["extraction"] = {"mode": "pdf", "calibration": {"glyph_distance": .08},
                                       "parameters": {"roof": {
                 "module": {"stroke": [0, 0, 1], "size_pt": [10, 20], "size_tolerance_pt": .01},
                 "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]], "width_range": [.49, .51],
                           "min_span": 10, "join_tolerance": .05},
                 "label": {"style": "native_text", "id_pattern": r"([A-Z]\d+-\d+)",
                           "match_distance_pt": 25, "match_margin_pt": 1}}}}
            for region in task.task["scope"]["regions"][:2]:
                region["parameters"] = "roof"
            incomplete = task.call("extract", 2)
            self.assertTrue(any("Page 1: unreviewed area" in item["message"] for item in incomplete["diagnostics"]))
            self.assertEqual(incomplete["next_action"]["action"], "extract")
            self.assertNotIn("preflight_report", incomplete["artifacts"])

            task.task["scope"]["regions"].append({"pages": [1], "decision": "exclude", "remainder": True,
                                                  "reason": "Other drawing area"})
            preflight = task.call("extract", 2)
            prepared_report = task.load(preflight, "preflight_report")
            refined = prepared_report["calibration_candidates"]
            self.assertEqual([(r["page"], r["measurement"]) for r in refined["regions"]],
                             [(1, "measured"), (2, "reused")])
            self.assertEqual(refined["regions"][1]["outline_candidates"], report["regions"][1]["outline_candidates"])
            report = prepared_report
            self.assertEqual([(region["page"], region["holdout_status"]) for region in report["regions"]],
                             [(1, "required"), (2, "required")])
            boundary = report["regions"][0]["boundary_gaps"]
            outside, = boundary["label_candidates_outside_crop"]
            self.assertEqual(outside["label_text"], "A1-01")
            self.assertFalse(outside["already_detected"])
            clipped, = boundary["cable_candidates_clipped_by_crop"]
            self.assertEqual(clipped["bbox_pt"], [15, 40, 100, 40])
            cached = task.load(task.call("extract", 2), "preflight_report")["calibration_candidates"]
            self.assertEqual([r["measurement"] for r in cached["regions"]], ["reused", "reused"])

            task.task["scope"]["regions"][1]["decision"] = "reference"
            changed = task.call("extract", 2)
            self.assertEqual(changed["next_action"]["action"], "extract")
            changed_report = task.load(changed, "preflight_report")
            self.assertNotEqual(changed_report["scope_assessment"]["page_scope_sha256"], assessment["page_scope_sha256"])
            self.assertEqual([r["page"] for r in changed_report["calibration_candidates"]["regions"]], [1])


    def test_image_publication_revisions_and_audit(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "plan.png"
            Image.new("RGB", (100, 100), "white").save(drawing)
            manifest_file = root / "image.json"
            task = TaskCLI(self, root, drawing, extraction={"mode": "manual_image", "manifest": manifest_file.name})
            found = task.call("discover")
            self.assertEqual(task.load(found, "discovery")["image_size_px"], [100, 100])
            manifest = sample()
            manifest["source"]["sha256"] = found["sources"]["main"]["sha256"]
            manifest["labels"][0]["source_ref"] = {"source_id": "main", "coordinate_frame": "image_px",
                                                   "bbox": [1, 51, 15, 60]}
            manifest_file.write_text(json.dumps(manifest))
            first = task.call("extract")
            self.assertEqual(first["status"], "needs_review")
            self.assertIsNone(first["publication_id"])
            self.assertFalse((task.root / "publications").exists())
            self.assertEqual(first["next_action"]["action"], "finalize")
            queue = task.load(first, "review_queue")
            self.assertEqual(queue["failed_gates"]["electrical"]["status"], "fail")
            missing, = queue["missing_evidence_groups"]
            self.assertEqual(missing["string_ids"], ["A-01", "B-01"])
            self.assertEqual(missing["example_refs"][0]["source_id"], "main")
            topology = task.load(first, "draft_topology")
            self.assertEqual(topology["labels"][0]["declared_module_count"], 3)
            self.assertEqual(topology["labels"][0]["source_ref"]["source_id"], "main")
            reused = task.call("extract")
            self.assertIn("draft_reused", [item["code"] for item in reused["diagnostics"]])

            receipt_path = task.root / "work" / "draft.json"
            receipt = json.loads(receipt_path.read_text())
            self.assertNotIn("draft_inputs", queue)
            queue["draft_inputs"] = receipt.pop("draft_inputs")
            receipt_path.write_text(json.dumps(receipt))
            task.path_for(reused, "review_queue").write_text(json.dumps(queue))

            finished = task.call("finalize")
            self.assertIn("draft_reused", [item["code"] for item in finished["diagnostics"]])
            self.assertEqual(finished["status"], "completed_with_unresolved")
            self.assertIsNone(finished["next_action"])
            self.assertEqual(set(finished["artifacts"]), {"topology", "report"})
            publication = task.path_for(finished, "topology").parent
            self.assertEqual({path.name for path in publication.iterdir() if path.is_file()},
                             {"topology.json", "report.json"})
            self.assertEqual(task.load(finished, "topology"), topology)
            report = task.load(finished, "report")
            self.assertEqual(report["coverage"]["gates"]["independent_holdout"]["status"], "not_checked")
            self.assertEqual(report["audit"]["recomputed_status"], "review_required")
            self.assertEqual(task.call("finalize")["publication_id"], finished["publication_id"])
            manifest["labels"][0]["source_ref"]["source_id"] = "unregistered"
            manifest_file.write_text(json.dumps(manifest))
            failed = task.call("finalize", 1)
            self.assertFalse(failed["artifacts"])
            self.assertIsNone(failed["publication_id"])
            named = task.call("audit", 0, "--publication", finished["publication_id"])
            self.assertEqual(named["status"], "completed_with_unresolved")
            self.assertEqual(named["publication_id"], finished["publication_id"])
            self.assertEqual(json.loads((task.root / "result.json").read_text()), failed)

            manifest["labels"][0]["source_ref"]["source_id"] = "main"
            manifest["labels"][0]["source_ref"]["bbox"] = [2, 51, 15, 60]
            manifest_file.write_text(json.dumps(manifest))
            second = task.call("finalize")
            self.assertNotEqual(finished["publication_id"], second["publication_id"])
            self.assertTrue(task.path_for(finished, "topology").is_file())
            task.path_for(second, "report").write_text("{}")
            audit = task.call("finalize", 1)
            self.assertEqual(audit["status"], "failed")
            self.assertIn("report", audit["diagnostics"][0]["message"])
            self.assertNotIn("topology", audit["artifacts"])


    def test_cad_repeated_extract_requires_the_digest_of_the_reviewed_proposal(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            drawing = root / "cables.dxf"
            doc = ezdxf.new()
            model = doc.modelspace()
            for number, y in enumerate((0, 260, 520), 1):
                panels = [model.add_lwpolyline([(x, y), (x + 100, y), (x + 100, y + 180), (x, y + 180)],
                                               close=True, dxfattribs={"layer": "modules"}) for x in (0, 170, 340)]
                if number < 3:
                    wire = model.add_lwpolyline([(10, y + 90), (430, y + 90)], dxfattribs={"layer": "cables"})
                label = model.add_text(f"A1-0{number}(3)", dxfattribs={"layer": "labels",
                                      "insert": (120, min(y + 115, 375)), "height": 10})
                if number == 1:
                    holdout = {"string_id": "A1-01", "label_ref": cad_ref(label), "route_ref": cad_ref(wire),
                               "ordered_module_refs": [cad_ref(panel) for panel in panels],
                               "inverter_id": "A1", "mppt": "MPPT1"}
            for y in (0, 10, 20):
                model.add_line((600, y), (630, y), dxfattribs={"layer": "grid"})
            for x in (610, 620):
                model.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
            header = model.add_text("A1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (615, 25)})
            for number, y in enumerate((15, 5), 1):
                port = model.add_text(f"MPPT{number}", dxfattribs={"layer": "grid", "insert": (604, y)})
                row = model.add_text(f"A1-0{number}", dxfattribs={"layer": "grid", "insert": (614, y)})
                model.add_text("3块/串", dxfattribs={"layer": "counts", "insert": (624, y)})
                if number == 1:
                    holdout["access_ref"] = cad_ref(header, row, port)
            doc.saveas(drawing)
            bounds = [-2, -2, 500, 710]
            task = TaskCLI(self, root, drawing, scope={"regions": [
                {"layout": "Model", "bounds": bounds, "decision": "extract", "reason": "Wiring", "parameters": "roof",
                 "evidence": {"labels": "present", "series_wiring": "present", "string_access": "unchecked"},
                 "source_refs": [holdout["route_ref"]]},
                {"layout": "Model", "remainder": True, "decision": "reference", "reason": "Table",
                 "evidence": {"labels": "present", "series_wiring": "absent", "string_access": "present"},
                 "source_refs": [holdout["access_ref"]]},
                {"layout": "Layout1", "decision": "exclude", "reason": "Empty"},
            ]}, holdouts={"calibration_string_ids": ["A1-02"], "samples": [holdout]},
                extraction={"mode": "cad_polyline", "parameters": {"roof": {"module_layer": "modules", "wire_layer": "cables", "label_layer": ["labels"],
                            "label_margin": 4}},
                            "access": {"table_layer": "grid", "text_layer": ["counts"], "inverter_groups": {"A1": "A1"}}})
            task.call("discover")
            first = task.call("extract")
            report = task.load(first, "preflight_report")
            cad_candidates, = report["calibration_candidates"]["regions"]
            self.assertEqual(cad_candidates["measurement_scope"], "layout")
            self.assertEqual(cad_candidates["outline_candidates"][0]["layer"], "modules")
            self.assertEqual(report["preparation"], "generated")
            self.assertEqual(task.load(first, "holdout_plan")["registration"]["method"], "before_extraction")
            self.assertEqual(task.load(first, "geometry_preparation")["origin"], "preflight")
            proposal, = task.load(first, "cable_proposals")["proposals"]
            acceptance = {"proposal_sha256": "0" * 64, "handles": [proposal["source_line_handle"]]}
            task.task["review"] = {"cable_acceptance": acceptance}
            rejected = task.call("extract", 1)
            self.assertEqual(rejected["diagnostics"][0]["code"], "proposal_changed")
            self.assertNotIn("topology", rejected["artifacts"])
            acceptance["proposal_sha256"] = first["artifacts"]["cable_proposals"]["sha256"]
            task.task["review"]["source_issues"] = [{
                "description": "The source does not uniquely assign the remaining printed string.",
                "candidate_string_ids": ["A1-02", "A1-03"],
                "source_refs": [cad_ref(label)],
            }]
            draft = task.call("extract")
            self.assertEqual(draft["status"], "needs_review")
            accepted_hash = acceptance["proposal_sha256"]
            acceptance["proposal_sha256"] = "0" * 64
            rejected = task.call("finalize", 1)
            self.assertEqual(rejected["diagnostics"][0]["code"], "proposal_changed")
            self.assertIsNone(rejected["publication_id"])
            acceptance["proposal_sha256"] = accepted_hash
            accepted = task.call("finalize")
            self.assertEqual(accepted["status"], "completed_with_unresolved")
            self.assertIsNone(accepted["next_action"])
            topology = task.load(accepted, "topology")
            rows = {row["string_id"]: row for row in topology["strings"]}
            self.assertEqual(len(rows["A1-02"]["ordered_module_ids"]), 3)
            index, = [i for i, issue in enumerate(topology["unresolved"])
                      if issue["message"] == task.task["review"]["source_issues"][0]["description"]]
            self.assertEqual(topology["unresolved"][index]["candidate_string_ids"], ["A1-02", "A1-03"])
            self.assertEqual(topology["unresolved"][index]["source_refs"][0]["entity_handles"], [label.dxf.handle])
            self.assertEqual(task.load(draft, "review_queue")["source_issues"][index]["string_ids"],
                             ["A1-02", "A1-03"])


def cad_ref(*entities):
    return {"layout": "Model", "entity_handles": [entity.dxf.handle for entity in entities]}


if __name__ == "__main__":
    unittest.main()
