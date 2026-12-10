import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import ezdxf
import pymupdf
from PIL import Image, ImageDraw

from inspect_source import source_info
from test_run_topology import TaskCLI


class WorkflowTests(unittest.TestCase):
    def test_discovery_includes_mppt_schematic_and_raster_with_text_layer(self):
        entry = Path(__file__).with_name("extract_topology.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drawing, result = root / "plan.pdf", root / "result"
            with pymupdf.open() as doc:
                doc.new_page().insert_text((40, 50), "Cover and issue date")
                doc.new_page().insert_text((40, 50), "MPPT1    MPPT2    MPPTl")
                page = doc.new_page(width=120, height=80)
                white = pymupdf.Pixmap(pymupdf.csRGB, 1, 1, b"\xff\xff\xff", False)
                page.insert_image(pymupdf.Rect(0, 0, 45, 80), pixmap=white, keep_proportion=False)
                page.insert_image(pymupdf.Rect(75, 0, 120, 80), pixmap=white, keep_proportion=False)
                page.insert_text((10, 20), "Text layer")
                doc.new_page().insert_text((40, 50), "组串平面布置图", fontname="china-s")
                doc.new_page().insert_text((40, 50), "光伏发电侧电气连接图", fontname="china-s")
                for index in range(12):
                    detail = doc.new_page()
                    detail.insert_text((40, 50), "Installation details")
                    if index == 0:
                        for x in range(50, 250, 20):
                            detail.draw_rect((x, 120, x + 12, 145))
                        detail.draw_line((50, 132), (243, 132))
                doc.save(drawing)

            run = subprocess.run([sys.executable, str(entry), str(drawing), "--out-dir", str(result)],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 2, run.stderr)
            discovery = json.loads((result / "discovery.json").read_text())
            self.assertEqual(discovery["access_page_candidates"], [2, 5])
            self.assertEqual(discovery["topology_title_page_candidates"], [4])
            self.assertEqual(discovery["topology_geometry_page_candidates"], [6])
            self.assertIn(4, discovery["topology_page_candidates"])
            self.assertEqual(discovery["visual_review_pages"], [3])
            self.assertEqual(discovery["pages"][2]["largest_image_fraction"], .375)
            self.assertEqual(discovery["pages"][2]["raster_coverage_fraction"], .75)
            self.assertEqual(discovery["page_review_sheets"], ["pages-001-016.png", "pages-017-017.png"])
            for name, height in zip(discovery["page_review_sheets"], (912, 228)):
                with Image.open(result / name) as sheet:
                    self.assertEqual(sheet.size, (1200, height))

    def test_three_cad_regions_and_reviewed_image_access(self):
        entry = Path(__file__).with_name("extract_topology.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drawing, result, profile_path = root / "multi.dxf", root / "result", root / "profile.json"
            doc = ezdxf.new()
            model, roof = doc.modelspace(), doc.layouts.new("RoofB")
            image = Image.new("RGB", (200, 150), "white")
            pen = ImageDraw.Draw(image)
            regions, decisions, recorded, samples, calibration = [], [], [], [], []
            for i, (layout, offset) in enumerate(((model, 0), (model, 200), (roof, 0)), 1):
                group = f"INV{i}"
                bounds = [offset - 2, -2, offset + 87, 122]
                regions.append({
                    "layout": layout.name, "bounds": bounds, "module_layer": "panels",
                    "module_size": [20, 40], "size_tolerance": .1, "wire_layer": "wire", "wire_color": 3,
                    "label_layer": ["labels"], "label_pattern": r"(?P<group>INV[0-9]+)-[0-9]+",
                    "join_tolerance": 1, "min_intersection": 5, "max_center_offset": 3,
                    "match_distance": 8, "match_margin": 2,
                })
                decisions.append({"layout": layout.name, "bounds": bounds, "decision": "extract", "reason": group})
                for number, y in enumerate((0, 100), 1):
                    panels = [layout.add_lwpolyline([(x, y), (x + 40, y), (x + 40, y + 20), (x, y + 20)],
                                                   close=True, dxfattribs={"layer": "panels"}).dxf.handle
                              for x in (offset, offset + 45)]
                    cable = layout.add_line((offset + 1, y + 10), (offset + 84, y + 10),
                                            dxfattribs={"layer": "wire", "color": 3})
                    sid = f"{group}-0{number}"
                    label = layout.add_text(sid, dxfattribs={"layer": "labels", "insert": (offset + 10, y + 13)})
                    locator = {"layout": layout.name, "entity_handles": [label.dxf.handle]}
                    port = f"MPPT{number}"
                    top = (len(recorded) + 1) * 18
                    pen.text((10, top), f"{sid}  {port}", fill="black")
                    ref = {"file": "access.png", "coordinate_frame": "image_px", "bbox": [8, top, 150, top + 15]}
                    recorded.append({"string_id": sid, "plan_ref": locator, "inverter_id": group, "mppt": port,
                                     "count": 2, "source_ref": ref,
                                     "association_basis": "synthetic plan and table made for the same inverter"})
                    if number == 1:
                        calibration.append(sid)
                    else:
                        samples.append({"string_id": sid, "label_ref": locator, "ordered_module_ids": panels,
                                        "route_ref": {"layout": layout.name, "entity_handles": [cable.dxf.handle]},
                                        "inverter_id": group, "mppt": port, "access_ref": dict(ref, file=str(root / "access.png"))})
            image.save(root / "access.png")
            doc.saveas(drawing)
            review = {"regions": decisions, "calibration_string_ids": calibration, "holdouts": samples[:-1]}
            profile = {"mode": "cad_segmented", "source_sha256": source_info(drawing)["sha256"],
                       "extract_regions": regions, "scope": review, "reviewed_access": recorded}

            def run(*args):
                return subprocess.run([sys.executable, str(entry), str(drawing), "--out-dir", str(result), *args],
                                      capture_output=True, text=True)

            def apply():
                profile_path.write_text(json.dumps(profile), encoding="utf-8")
                return run("--profile", str(profile_path))

            def coverage():
                return json.loads((result / "coverage.json").read_text())

            self.assertEqual(run().returncode, 2)
            rejected = apply()
            self.assertEqual(json.loads(rejected.stdout)["status"], "review_scope")
            self.assertFalse((result / "work" / "profile.json").exists())
            self.assertFalse((result / "work" / "logs" / "extract_dxf_segmented.log").exists())
            decisions.append({"layout": "Layout1", "decision": "exclude", "reason": "unused default layout"})
            missing = apply()
            self.assertEqual(missing.returncode, 2, missing.stderr or missing.stdout)
            self.assertEqual(len(missing.stdout.strip().splitlines()), 1, missing.stdout)
            self.assertIn("scope_pass", json.loads(missing.stdout))
            self.assertTrue((result / "work" / "logs" / "extract_dxf_segmented.log").is_file())
            self.assertTrue(coverage()["scope_pass"] and coverage()["dc_pass"] and coverage()["electrical_pass"])
            self.assertEqual(coverage()["observed"], {"module_count": 12, "string_count": 6})
            self.assertFalse(coverage()["holdout_pass"])
            self.assertIn("C3: no passing independent sample", " ".join(coverage()["holdout_review"]))

            review["holdouts"] = samples
            complete = apply()
            self.assertEqual(complete.returncode, 2, complete.stderr or complete.stdout)
            self.assertEqual(len(complete.stdout.strip().splitlines()), 1, complete.stdout)
            self.assertTrue(json.loads(complete.stdout)["dc_pass"])
            self.assertTrue(coverage()["holdout_pass"])
            self.assertFalse(coverage()["independent_holdout_pass"])
            self.assertIn("--register-holdouts", " ".join(coverage()["independent_holdout_review"]))
            self.assertEqual(coverage()["holdout_provenance"]["preselected_holdout_ids"],
                             [sample["string_id"] for sample in samples[:-1]])
            self.assertEqual(coverage()["holdout_provenance"]["post_review_holdout_ids"], [samples[-1]["string_id"]])
            review["calibration_string_ids"] = calibration[1:]
            self.assertEqual(apply().returncode, 2)
            self.assertEqual(coverage()["holdout_provenance"]["initial_calibration_string_ids"], calibration)
            review["holdouts"] = [*samples, {"string_id": calibration[0]}]
            self.assertEqual(apply().returncode, 2)
            self.assertIn("used for calibration", " ".join(coverage()["holdout_review"]))
            review.update(calibration_string_ids=calibration, holdouts=samples)
            topology = json.loads((result / "pv_string_topology.json").read_text())
            self.assertEqual({m["source_ref"]["layout"] for m in topology["modules"].values()}, {"Model", "RoofB"})
            self.assertEqual(coverage()["scope_basis"], "cad_candidate_layouts_and_string_anchors")
            self.assertIsNone(coverage()["source_count_pass"])
            self.assertEqual(coverage()["source_count_unchecked"], ["module_count", "string_count"])
            profile["expected"] = {"module_count": 12}
            self.assertEqual(apply().returncode, 2)
            self.assertTrue(coverage()["source_count_pass"])
            self.assertEqual(coverage()["source_count_unchecked"], ["string_count"])
            profile["expected"]["module_count"] = 13
            self.assertEqual(apply().returncode, 2)
            self.assertFalse(coverage()["source_count_pass"] or coverage()["dc_pass"])
            profile["expected"]["module_count"] = 12
            self.assertEqual(apply().returncode, 2)
            profile["expected"]["missing_count"] = None
            self.assertEqual(apply().returncode, 1)
            self.assertEqual(coverage()["expected"], {"module_count": 12})

            fingerprint = result / "work" / "extractor-fingerprint.json"
            expected_fingerprint = fingerprint.read_bytes()
            raw = result / "work" / "raw" / "extraction_manifest.json"
            previous = raw.stat().st_mtime_ns
            fingerprint.write_text('"old extractor"', encoding="utf-8")
            stale = run("--finish")
            self.assertEqual(stale.returncode, 2)
            self.assertIn("apply --profile again", stale.stderr)
            self.assertEqual(raw.stat().st_mtime_ns, previous)
            profile["expected"] = {"module_count": 12}
            refreshed = apply()
            self.assertEqual(refreshed.returncode, 2, refreshed.stderr or refreshed.stdout)
            self.assertEqual(fingerprint.read_bytes(), expected_fingerprint)
            self.assertEqual(raw.stat().st_mtime_ns, previous)

            issue = {"description": "The two drawing views declare different design capacities.",
                     "source_refs": [sample["label_ref"] for sample in samples[:2]]}
            profile["reviewed_source_issues"] = [issue]
            current_geometry = raw.stat().st_mtime_ns
            self.assertEqual(apply().returncode, 2)
            self.assertEqual(run("--finish").returncode, 2)
            self.assertEqual(raw.stat().st_mtime_ns, current_geometry)
            topology = json.loads((result / "pv_string_topology.json").read_text())
            self.assertEqual(topology["unresolved"], [issue])
            self.assertTrue(coverage()["dc_pass"] and coverage()["electrical_pass"])

    def test_segmented_dxf_joins_independent_table_and_rechecks_in_place(self):
        entry = Path(__file__).with_name("extract_topology.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drawing, table, result = root / "plan.dxf", root / "table.dxf", root / "result"
            profile_path = root / "profile.json"
            doc = ezdxf.new()
            model = doc.modelspace()
            samples = []
            for number, y in enumerate((0, 100), 1):
                panels = [model.add_lwpolyline([(x, y), (x + 40, y), (x + 40, y + 20), (x, y + 20)],
                                              close=True, dxfattribs={"layer": "panels"}).dxf.handle
                          for x in (0, 45)]
                cable = model.add_line((1, y + 10), (84, y + 10),
                                       dxfattribs={"layer": "wire", "color": 3})
                sid = f"INV7-0{number}"
                label = model.add_text(sid, dxfattribs={"layer": "labels", "insert": (10, y + 13)})
                samples.append({"string_id": sid, "ordered_module_ids": panels,
                                "label_ref": {"layout": "Model", "entity_handles": [label.dxf.handle]},
                                "route_ref": {"layout": "Model", "entity_handles": [cable.dxf.handle]},
                                "inverter_id": "INV7", "mppt": f"MPPT{number}"})
            doc.saveas(drawing)

            doc = ezdxf.new()
            sheet = doc.modelspace()
            for y in (0, 10, 20):
                sheet.add_line((0, y), (30, y), dxfattribs={"layer": "grid"})
            for x in (10, 20):
                sheet.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
            header = sheet.add_text("INV7逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (15, 25)})
            ports = []
            for number, y in enumerate((15, 5), 1):
                port = sheet.add_text(f"MPPT{number}", dxfattribs={"layer": "grid", "insert": (4, y)})
                ports.append(port)
                row = sheet.add_text(f"INV7-0{number}", dxfattribs={"layer": "grid", "insert": (14, y)})
                samples[number - 1]["access_ref"] = {"layout": "Model",
                                                     "entity_handles": [header.dxf.handle, row.dxf.handle, port.dxf.handle]}
                sheet.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (24, y)})
            doc.saveas(table)
            for sample in samples:
                sample["access_ref"].update(source_info(table))

            def run(*args):
                return subprocess.run([sys.executable, str(entry), str(drawing), "--out-dir", str(result), *args],
                                      capture_output=True, text=True)

            def apply():
                profile_path.write_text(json.dumps(profile), encoding="utf-8")
                return run("--profile", str(profile_path))

            def coverage():
                return json.loads((result / "coverage.json").read_text())

            discovered = run()
            self.assertEqual(discovered.returncode, 2, discovered.stderr)
            bounds = [-2, -2, 87, 122]
            profile = {
                "mode": "cad_segmented", "source_sha256": source_info(drawing)["sha256"],
                "extract": {"layout": "Model", "bounds": bounds, "module_layer": "panels",
                            "module_size": [20, 40], "size_tolerance": .1, "wire_layer": "wire", "wire_color": 3,
                            "label_layer": ["labels"], "label_pattern": r"(?P<group>INV[0-9]+)-[0-9]+",
                            "join_tolerance": 1, "min_intersection": 5, "max_center_offset": 3,
                            "match_distance": 8, "match_margin": 2},
                "access": {"source": "table.dxf", "table_layer": "grid", "text_layer": ["counts"],
                           "inverter_groups": {"INV7": "INV7"}},
                "scope": {"regions": [{"layout": "Model", "bounds": bounds, "decision": "extract",
                                       "reason": "both full wires and outlines in the synthetic drawing"},
                                      {"layout": "Layout1", "decision": "exclude", "reason": "unused layout"}],
                          "calibration_string_ids": ["INV7-01"], "holdouts": [samples[1]]},
            }
            samples[1]["ordered_module_refs"] = [{"layout": "Model", "entity_handles": [handle]}
                                                 for handle in samples[1].pop("ordered_module_ids")]
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            registered = run("--register-holdouts", str(profile_path))
            self.assertEqual(registered.returncode, 0, registered.stderr)
            first = apply()
            self.assertEqual(first.returncode, 0, first.stderr or first.stdout)
            initial = coverage()
            self.assertTrue(initial["scope_pass"] and initial["holdout_pass"] and initial["electrical_pass"])
            self.assertTrue(initial["independent_holdout_pass"])
            self.assertEqual(initial["holdout_provenance"]["registration"]["source_sha256"], profile["source_sha256"])
            task = TaskCLI(self, root, drawing, reference_sources={"access_table": {"path": table.name}},
                           scope={"regions": [{**profile["scope"]["regions"][0], "parameters": "wiring",
                                               "evidence": {"labels": "present", "series_wiring": "present",
                                                            "string_access": "unchecked"},
                                               "source_refs": [samples[1]["route_ref"]]},
                                              profile["scope"]["regions"][1]]},
                           holdouts={"calibration_string_ids": ["INV7-01"],
                                     "samples": [{**samples[1], "access_ref": {
                                         "source_id": "access_table", "layout": "Model",
                                         "entity_handles": samples[1]["access_ref"]["entity_handles"]}}]},
                           extraction={"mode": "cad_segmented", "parameters": {"wiring": {
                                           key: value for key, value in profile["extract"].items()
                                           if key not in ("layout", "bounds")}},
                                       "access": {**profile["access"], "source_id": "access_table"}})
            del task.task["extraction"]["access"]["source"]
            task.call("discover")
            draft = task.call("extract")
            self.assertEqual(draft["status"], "needs_review")
            self.assertEqual(task.load(draft, "coverage")["gates"]["independent_holdout"]["status"], "pass")
            topology = task.load(draft, "draft_topology")
            row = topology["electrical_topology"]["string_connections"][1]
            self.assertEqual(row["claims"][0]["source_ref"]["source_id"], "access_table")
            self.assertEqual(row["claims"][0]["source_ref"]["coordinate_frame"], "drawing_xy")
            blocked = task.call("finalize", 2)
            self.assertEqual(blocked["status"], "needs_input")
            self.assertIn("whole_book_required", [item["code"] for item in blocked["diagnostics"]])
            self.assertEqual(blocked["next_action"], {"action": "advance", "fields": ["review.whole_book.pages"]})
            self.assertIsNone(blocked["publication_id"])
            self.assertFalse((task.root / "publications").exists())
            task.task["review"] = {"source_issues": [{
                "description": "Invalid original location",
                "source_refs": [{"layout": "Model", "entity_handles": ["FFFFFFFF"]}],
            }]}
            revised = task.call("extract")
            self.assertEqual(revised["status"], "needs_review")
            self.assertNotIn("draft_reused", [item["code"] for item in revised["diagnostics"]])

            from review_workflow import audit_delivery

            self.assertEqual(audit_delivery(result)["issues"], [])
            effective_profile = result / "work" / "profile.json"
            before_review = effective_profile.read_bytes()
            try:
                invalid_scope = json.loads(before_review)
                invalid_scope["scope"]["regions"][0]["source_refs"] = [
                    {"layout": "Model", "entity_handles": ["FFFFFFFF"]}
                ]
                effective_profile.write_text(json.dumps(invalid_scope), encoding="utf-8")
                self.assertTrue(any("scope.regions[0].source_refs[0]" in issue
                                    for issue in audit_delivery(result)["issues"]))
                invalid_review = json.loads(before_review)
                invalid_review["reviewed_source_issues"] = [{
                    "description": "Source finding with a nonexistent handle",
                    "source_refs": [{"layout": "Model", "entity_handles": ["FFFFFFFF"]}],
                }]
                effective_profile.write_text(json.dumps(invalid_review), encoding="utf-8")
                self.assertTrue(any("reviewed_source_issues[1]: invalid original evidence" in issue
                                    for issue in audit_delivery(result)["issues"]))
            finally:
                effective_profile.write_bytes(before_review)
            coverage_path = result / "coverage.json"
            original_coverage = coverage_path.read_bytes()
            try:
                wrong = {**initial, "dc_pass": False, "electrical_pass": False,
                         "independent_holdout_pass": False, "status": "review_required"}
                coverage_path.write_text(json.dumps(wrong), encoding="utf-8")
                checked = audit_delivery(result)
                self.assertEqual(checked["status"], "inconsistent")
                self.assertEqual(checked["recomputed_status"], "complete")
                self.assertTrue(checked["gates"]["dc_pass"])
                self.assertTrue(checked["gates"]["electrical_pass"])
                self.assertTrue(checked["gates"]["independent_holdout_pass"])
                self.assertIn("independent_holdout_pass", checked["issues"][0])
            finally:
                coverage_path.write_bytes(original_coverage)
            profile["scope"]["holdouts"][0]["terminal"] = "PVX"
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            self.assertEqual(run("--register-holdouts", str(profile_path)).returncode, 1)
            del profile["scope"]["holdouts"][0]["terminal"]
            raw = result / "work" / "raw" / "extraction_manifest.json"
            mtime = raw.stat().st_mtime_ns
            indexed = json.loads((result / "string-review.json").read_text())["rows"]
            claim = indexed[1]["connection"]["claims"][0]
            self.assertEqual(claim["source_ref"]["file"], str(table))
            self.assertEqual(claim["source_ref"]["sha256"], source_info(table)["sha256"])

            published = [result / name for name in ("extraction_manifest.json", "pv_string_topology.json",
                                                     "validation_report.json", "coverage.json", "string-review.json",
                                                     "work/profile.json", "work/raw/extraction_manifest.json")]
            snapshot = {path: path.read_bytes() for path in published}
            profile["extract"]["match_distance"] = 9
            for invalid_groups in ("bad", [{"group_id": "INV7", "inverter_id": "INV7", "source_refs": []}]):
                with self.subTest(invalid_groups=invalid_groups):
                    profile["inverter_groups"] = invalid_groups
                    rejected = apply()
                    self.assertEqual(rejected.returncode, 1, rejected.stderr or rejected.stdout)
                    for path in published:
                        self.assertEqual(path.read_bytes(), snapshot[path], path)
                    self.assertEqual(raw.stat().st_mtime_ns, mtime)
            del profile["inverter_groups"]
            profile["extract"]["match_distance"] = 8
            receipt = result / "work" / "accepted-cables.json"
            receipt.write_text('["injected"]', encoding="utf-8")
            self.assertEqual(run("--finish").returncode, 0)
            self.assertEqual(json.loads(receipt.read_text()), [])

            profile["scope"]["regions"][0]["bounds"] = [-2, -2, 87, 50]
            cropped_scope = apply()
            self.assertEqual(cropped_scope.returncode, 2, cropped_scope.stderr)
            self.assertTrue(coverage()["dc_pass"])
            self.assertEqual(json.loads(cropped_scope.stdout)["status"], "review_scope")
            self.assertTrue(coverage()["scope_pass"])
            self.assertEqual(raw.stat().st_mtime_ns, mtime)
            profile["scope"]["regions"][0]["bounds"] = bounds

            # A swapped holdout port can preserve the four-level coverage counts.
            samples[1]["mppt"] = "MPPT1"
            result_after_wrong_sample = apply()
            self.assertEqual(result_after_wrong_sample.returncode, 2, result_after_wrong_sample.stderr)
            self.assertTrue(coverage()["electrical_pass"])
            self.assertFalse(coverage()["holdout_pass"])
            self.assertIn("mppt", coverage()["holdout_review"][0])
            self.assertEqual(raw.stat().st_mtime_ns, mtime)

            ports[1].dxf.text = "MPPT5"
            doc.saveas(table)
            stale = run("--finish")
            self.assertIn("Access-table original has changed", stale.stderr)
            samples[1]["mppt"] = "MPPT5"
            samples[1]["access_ref"].update(source_info(table))
            corrected = apply()
            self.assertEqual(corrected.returncode, 2, corrected.stderr or corrected.stdout)
            self.assertTrue(coverage()["holdout_pass"])
            self.assertFalse(coverage()["independent_holdout_pass"])
            self.assertEqual(raw.stat().st_mtime_ns, mtime)

    def test_pdf_registration_checks_original_locations_and_coverage_before_freezing(self):
        entry = Path(__file__).with_name("extract_topology.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drawing, result, scope_path = root / "plan.pdf", root / "result", root / "scope.json"
            with pymupdf.open() as doc:
                for _ in range(2):
                    page = doc.new_page(width=100, height=100)
                    page.draw_rect([5, 20, 15, 40])
                    page.draw_rect([15, 20, 25, 40])
                    page.draw_line([5, 30], [25, 30])
                doc.save(drawing)

            def run(*args):
                return subprocess.run([sys.executable, str(entry), str(drawing), "--out-dir", str(result), *args],
                                      capture_output=True, text=True)

            self.assertEqual(run("--discover").returncode, 2)
            first = {"string_id": "A-01", "label_ref": {"page": 1, "bbox": [5, 15, 25, 19]},
                     "route_ref": {"page": 1, "seqnos": [2]}, "inverter_id": "A", "mppt": "MPPT1",
                     "access_ref": {"page": 1, "bbox": [40, 40, 45, 45]},
                     "ordered_module_refs": [{"page": 1, "seqnos": [0]}, {"page": 1, "seqnos": [1]}]}
            scope = {"calibration_string_ids": ["A-02"], "holdouts": [first],
                     "regions": [{"decision": "extract", "pages": [1, 2], "bounds_pt": [0, 0, 30, 45]}],
                     "holdout_access_blocks": [{"page": 1, "bbox": [35, 35, 60, 60]},
                                               {"page": 2, "bbox": [35, 35, 60, 60]}]}
            second = {**first, "string_id": "B-01",
                      **{key: {**first[key], "page": 2} for key in ("label_ref", "route_ref", "access_ref")},
                      "ordered_module_refs": [{"page": 2, "seqnos": [0]}, {"page": 2, "seqnos": [1]}]}
            receipt = result / "work" / "holdout-plan.json"
            broken = {**first, "label_ref": {**first["label_ref"], "page": 999},
                      "ordered_module_refs": [first["ordered_module_refs"][0], {"page": 1, "bbox": [5, 20, 15, 40]}]}
            scope_path.write_text(json.dumps({**scope, "holdouts": [broken]}))
            attempted = run("--register-holdouts", str(scope_path))
            self.assertEqual(attempted.returncode, 2, attempted.stderr)
            problems = " ".join(json.loads(attempted.stdout)["holdout_review"])
            for expected in ("outside 1..2", "repeats an original component", "extraction region", "Access block 2"):
                self.assertIn(expected, problems)
            self.assertFalse(receipt.exists())
            scope["holdouts"].append(second)
            scope_path.write_text(json.dumps(scope))
            registered = run("--register-holdouts", str(scope_path))
            self.assertEqual(registered.returncode, 0, registered.stdout + registered.stderr)
            self.assertEqual(len(json.loads(receipt.read_text())["initial_holdouts"]), 2)

    def test_pdf_revises_glyphs_and_two_external_table_pages_without_retracing(self):
        entry = Path(__file__).with_name("extract_topology.py")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            drawing, table, result = root / "plan.pdf", root / "access.pdf", root / "result"
            with pymupdf.open() as doc:
                for number, y in enumerate((65, 110), 1):
                    page = doc.new_page(width=200, height=160)
                    paths = [
                        ([(x, 0), (x + 20, 0), (x + 20, 10), (x, 10), (x, 0)], False)
                        for x in (30, 60)
                    ] + [
                        ([(25, 4.5), (85, 4.5), (85, 5.5), (25, 4.5)], True),
                        ([(25, 4.5), (85, 5.5), (25, 5.5), (25, 4.5)], True),
                        ([(31, -6), (32, -5), (33, -2), (31, -2), (31, -6)], True),
                        ([(34, -6), (35, -6), (35, -2), (34, -2), (34, -6)], True),
                        ([(37, -4.2), (39, -4.2), (39, -3.8), (37, -3.8), (37, -4.2)], True),
                        ([(41, -6), (42, -6), (42, -2), (41, -2), (41, -6)] if number == 1
                         else [(41, -6), (43, -6), (42, -2), (41, -2), (41, -6)], True),
                    ]
                    for points, fill in paths:
                        page.draw_polyline([(x, y + dy) for x, dy in points], closePath=False,
                                           color=None if fill else (.4, .4, .4), fill=(0, 0, 0) if fill else None)
                doc.save(drawing)

            def write_tables(second_mppt):
                with pymupdf.open() as doc:
                    for number, mppt in enumerate(("MPPT2", second_mppt), 1):
                        page = doc.new_page(width=180, height=130)
                        for x in (75, 106):
                            page.draw_rect((x, 35, x + .4, 53), color=None, fill=(0, 0, 0))
                        for text, x, y in [
                            ("直流配置表", 8, 12), ("Q1", 25, 25), ("MPPT编号", 8, 48),
                            ("MPPT端子编号", 8, 58), ("组串编号", 8, 68), ("组串块数", 8, 78),
                            (mppt, 84, 48), (str(number), 84, 68),
                        ]:
                            if text not in ("MPPT端子编号", "组串块数"):
                                page.insert_text((x, y), text, fontname="china-s", fontsize=8)
                    doc.save(table)

            write_tables("MPPT3")
            profile_path = root / "profile.json"
            top, bottom = [20, 50, 100, 85], [20, 95, 100, 130]
            profile = {"mode": "pdf", "source_sha256": source_info(drawing)["sha256"],
                       "scope": {"regions": [
                           {"pages": [1], "bounds_pt": top, "decision": "extract", "reason": "first string"},
                           {"pages": [2], "bounds_pt": bottom, "decision": "extract", "reason": "second string"},
                           {"pages": [1, 2], "remainder": True, "decision": "exclude", "reason": "empty page margins"},
                       ]},
                       "calibration": {"glyph_distance": .1, "regions": [{
                           "page": page, "bounds_pt": bounds,
                           "module": {"size_pt": [20, 10], "stroke": [.4, .4, .4], "size_tolerance_pt": .15},
                           "cable": {"encoding": "filled-triangles", "fill": [[0, 0, 0]], "width_range": [.7, 1.3],
                                     "min_span": 10, "join_tolerance": .1},
                           "label": {"prefix_glyphs": 2, "serial_glyphs": [1, 1], "dash_width_pt": [1.8, 2.2],
                                     "dash_max_height_pt": .6, "glyph_height_pt": [3, 5], "reach_pt": 12,
                                     "baseline_tolerance_pt": 3, "match_distance_pt": 12, "match_margin_pt": 1},
                       } for page, bounds in enumerate((top, bottom), 1)], "access_tables": [
                           {"source": "access.pdf", "page": page, "title": "直流配置表",
                            "data_x_bounds_pt": [65, 120], "row_tolerance_pt": 1,
                            "column_tolerance_pt": 3, "inverter_id_pattern": "Q[0-9]+"} for page in (1, 2)
                       ]}}
            profile_path.write_text(json.dumps(profile), encoding="utf-8")

            def run(*args):
                return subprocess.run([sys.executable, str(entry), str(drawing), "--out-dir", str(result), *args],
                                      capture_output=True, text=True)

            def connections():
                rows = json.loads((result / "string-review.json").read_text())["rows"]
                return {row["string_id"]: row["connection"] for row in rows}

            all_regions = profile["scope"]["regions"]
            profile["scope"]["regions"] = all_regions[:1] + [{**all_regions[-1], "pages": [1]}]
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            undiscovered = run("--profile", str(profile_path))
            self.assertEqual(undiscovered.returncode, 2, undiscovered.stderr)
            self.assertEqual(json.loads(undiscovered.stdout)["status"], "review_scope")
            self.assertEqual(run().returncode, 2)
            incomplete = run("--profile", str(profile_path))
            self.assertEqual(incomplete.returncode, 2, incomplete.stderr)
            self.assertIn("PDF pages still need a decision: [2].", json.loads(incomplete.stdout)["scope_review"])
            self.assertFalse((result / "work" / "prepared").exists())
            self.assertFalse((result / "work" / "profile.json").exists())
            profile["scope"]["regions"] = all_regions
            profile["scope"]["holdouts"] = [{"string_id": "Q1-1", "mppt": "MPPT2"}]
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            holdout = run("--profile", str(profile_path))
            self.assertEqual(holdout.returncode, 2, holdout.stderr)
            self.assertEqual(json.loads(holdout.stdout)["status"], "review_holdouts")
            self.assertIn("Q1-1", json.loads(holdout.stdout)["holdout_review"][0])
            self.assertFalse((result / "work" / "prepared").exists())
            self.assertFalse((result / "work" / "holdout-plan.json").exists())
            from review_source import pdf_rect
            from review_workflow import assemble_profile, pdf_calibration_report, pdf_geometry_signatures, pdf_holdout_refs

            discovered = json.loads((result / "discovery.json").read_text())
            candidate = assemble_profile(discovered, [(profile_path, profile)])
            self.assertEqual(candidate["status"], "profile_ready")
            self.assertEqual(candidate["profile"]["calibration"]["access_tables"][0]["source"], str(table))
            from extract_topology import pdf_preflight_access, prepare_preflight
            from review_checks import pdf_holdout_access_blocks

            effective = candidate["profile"]
            sha = effective["source_sha256"]
            probe, reused = prepare_preflight(drawing, sha, effective, result / "work")
            self.assertFalse(reused)
            tables = pdf_preflight_access(drawing, sha, effective, result / "work")
            first_block, second_block = pdf_holdout_access_blocks(effective, tables)
            self.assertEqual(first_block["sample_ids"], [])
            first_row, = first_block["candidate_rows"]
            effective["scope"]["holdouts"][0]["access_ref"] = first_row["source_ref"]
            first_block, second_block = pdf_holdout_access_blocks(effective, tables)
            self.assertEqual(first_block["sample_ids"], ["Q1-1"])
            self.assertEqual(second_block["sample_ids"], [])
            local = [{"id": "sample-area", "page": 1, "bbox": [28, 64, 51, 77]}]
            diagnostics = pdf_calibration_report(drawing, profile["calibration"], root / "atlas.png",
                                                 root / "probe-overlays", local)
            self.assertEqual([region["modules"] for region in diagnostics["regions"]], [2, 2])
            self.assertEqual([region["unassigned"] for region in diagnostics["regions"]], [0, 0])
            self.assertTrue(Path(diagnostics["glyph_atlas"]).is_file())
            self.assertEqual(len(diagnostics["overlays"]), 2)
            sample, = diagnostics["local_evidence"]
            component, = sample["components"]
            self.assertEqual(component["center_pt"], [40.0, 70.0])
            self.assertEqual(component["source_ref"]["seqnos"], [0])
            self.assertEqual(len(sample["route_candidates"]), 1)
            self.assertNotIn("ordered_module_ids", json.dumps(sample))
            measured, = pdf_geometry_signatures(drawing, [{"page": 1, "bbox": top}], pdf_rect)["regions"]
            self.assertEqual(measured["outline_candidates"][0]["size_pt"], (10.0, 20.0))
            self.assertEqual(measured["strip_candidates"][0]["encoding"], "filled-triangles")
            sampled = pdf_holdout_refs(drawing, profile["calibration"], {"holdouts": [{
                "string_id": "Q1-1", "label_ref": {"page": 1}, "ordered_module_points": [[70, 70], [40, 70]],
            }]})
            self.assertEqual([ref["seqnos"] for ref in sampled["holdouts"][0]["ordered_module_refs"]], [[1], [0]])
            del profile["scope"]["holdouts"]
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            prepared = run("--profile", str(profile_path))
            self.assertIn("review_glyph_atlas", prepared.stdout, prepared.stderr)
            self.assertEqual(len(prepared.stdout.strip().splitlines()), 1, prepared.stdout)
            self.assertTrue((result / "work" / "logs" / "extract_pdf_strings.log").is_file())
            self.assertEqual((result / "work" / "logs" / "extract_pdf_strings.log").read_text()
                             .count("extract_pdf_strings.py prepare "), 1)
            late_profile = {**profile, "scope": {**profile["scope"], "holdouts": [{
                **sampled["holdouts"][0], "label_ref": {"page": 1, "bbox": [30, 58, 44, 64]},
                "route_ref": {"page": 1, "seqnos": [2, 3]}, "inverter_id": "Q1", "mppt": None,
            }]}}
            profile_path.write_text(json.dumps(late_profile), encoding="utf-8")
            self.assertEqual(run("--register-holdouts", str(profile_path)).returncode, 1)
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            data = json.loads((result / "work" / "prepared" / "prepared.json").read_text())
            a, b = (region["labels"][0] for region in data["regions"])
            glyphs = dict(zip(a["glyphs"], "Q1-1"))
            second = b["glyphs"][-1]
            self.assertNotIn(second, glyphs)
            atlas = result / "work" / "prepared" / "glyph-atlas.png"
            atlas_stat = atlas.stat().st_mtime_ns
            mapping = root / "glyphs.json"
            mapping.write_text(json.dumps({**glyphs, second: "9"}))
            wrong = run("--finish", "--glyph-map", str(mapping))
            self.assertEqual(wrong.returncode, 2, wrong.stderr or wrong.stdout)
            self.assertEqual(connections()["Q1-9"]["status"], "not_stated")
            mapping.write_text(json.dumps({**glyphs, second: "2"}))
            corrected = run("--finish", "--glyph-map", str(mapping))
            self.assertEqual(corrected.returncode, 2, corrected.stderr or corrected.stdout)
            self.assertEqual(len(corrected.stdout.strip().splitlines()), 1, corrected.stdout)
            self.assertTrue(json.loads(corrected.stdout)["electrical_pass"])
            joined = connections()
            self.assertEqual({sid: row["mppt"] for sid, row in joined.items()}, {"Q1-1": "MPPT2", "Q1-2": "MPPT3"})
            self.assertIsNone(joined["Q1-2"]["terminal"])
            self.assertEqual(joined["Q1-2"]["claims"][0]["source_ref"]["file"], str(table))
            self.assertEqual(joined["Q1-2"]["claims"][0]["source_ref"]["page"], 2)
            self.assertEqual(atlas.stat().st_mtime_ns, atlas_stat)
            coverage = json.loads((result / "coverage.json").read_text())
            self.assertTrue(coverage["scope_pass"])
            self.assertEqual(coverage["scope_basis"], "pdf_pages_and_calibrated_regions")
            self.assertEqual(coverage["pdf_scope_pages"], [
                {"page": 1, "decisions": ["extract", "exclude"], "extracted_region_ids": ["P1R1"]},
                {"page": 2, "decisions": ["extract", "exclude"], "extracted_region_ids": ["P2R2"]},
            ])
            self.assertTrue(coverage["electrical_pass"])
            overlays = sorted(path.name for path in (result / "overlays").glob("source-page-*.png"))
            self.assertEqual(overlays, ["source-page-01.png", "source-page-02.png"])

            exact_access_refs = [
                {"source_id": "access_table", **{key: value for key, value in block["candidate_rows"][0]["source_ref"].items()
                                                 if key not in ("file", "sha256")}}
                for block in (first_block, second_block)
            ]
            book_samples = [
                {"string_id": f"Q1-{region['page']}",
                 "label_ref": region["label_candidates"][0], "route_ref": region["route_candidates"][0]["source_ref"],
                 "ordered_module_points": [[40, y], [70, y]],
                 "inverter_id": "Q1", "mppt": f"MPPT{region['page'] + 1}",
                 "access_ref": exact_access_refs[region["page"] - 1]}
                for region, y in zip(diagnostics["regions"], (70, 115))]
            regions = []
            parameters = {}
            for index, region in enumerate(profile["calibration"]["regions"]):
                name = f"drawing-{index}"
                parameters[name] = {key: value for key, value in region.items() if key not in ("page", "bounds_pt")}
                source_scope = next(item for item in profile["scope"]["regions"]
                                    if item["decision"] == "extract" and region["page"] in item["pages"])
                regions.append({**source_scope, "parameters": name,
                                "evidence": {"labels": "present", "series_wiring": "present", "string_access": "unchecked"},
                                "source_refs": [{"page": region["page"], "bbox": region["bounds_pt"]}]})
            regions.extend(region for region in profile["scope"]["regions"] if region["decision"] != "extract")
            calibration = {key: value for key, value in profile["calibration"].items() if key != "regions"}
            task = TaskCLI(self, root, drawing, reference_sources={"access_table": {"path": table.name}},
                           scope={"regions": regions},
                           holdouts={"samples": book_samples, "calibration_string_ids": ["CALIBRATION-ONLY"]},
                           extraction={"mode": "pdf", "calibration": calibration, "parameters": parameters})
            task.call("discover")
            evidence = subprocess.run([sys.executable, str(entry.with_name("review_source.py")),
                                       "pdf-holdout-refs", str(drawing), str(task.path)],
                                      capture_output=True, text=True)
            self.assertEqual(evidence.returncode, 0, evidence.stderr)
            task.task.update(json.loads(evidence.stdout))
            pending = task.call("extract", 2)
            self.assertIn("glyph_atlas", pending["artifacts"])
            self.assertNotIn("draft_topology", pending["artifacts"])
            task.task["review"] = {"glyph_map": mapping.name}
            draft = task.call("extract")
            coverage = task.load(draft, "coverage")
            self.assertEqual(coverage["gates"]["scope"]["status"], "pass")
            self.assertEqual(coverage["gates"]["electrical"]["status"], "pass")
            self.assertCountEqual([row["string_id"] for row in task.load(draft, "draft_topology")["strings"]],
                                  ["Q1-1", "Q1-2"])
            blocked = task.call("finalize", 2)
            self.assertEqual(blocked["status"], "needs_input")
            self.assertIn("whole_book_required", [item["code"] for item in blocked["diagnostics"]])
            self.assertEqual(blocked["next_action"], {"action": "advance", "fields": ["review.whole_book.pages"]})
            self.assertIsNone(blocked["publication_id"])
            failed_mapping = root / "broken-glyphs.json"
            failed_mapping.write_text('{"does-not-exist": "X"}')
            task.task["review"]["glyph_map"] = failed_mapping.name
            failed = task.call("extract", 2)
            self.assertIn("invalid_glyph_map", [item["code"] for item in failed["diagnostics"]])
            self.assertIsNone(failed["publication_id"])

            task.task["review"] = {}
            for region in parameters.values():
                region["label"] = {**region["label"], "glyph_height_pt": [10, 11]}
            empty_atlas = task.call("extract", 2)
            self.assertEqual(empty_atlas["diagnostics"][0]["code"], "no_glyph_templates")
            self.assertNotIn("glyph_atlas", empty_atlas["artifacts"])
            self.assertNotIn("draft_topology", empty_atlas["artifacts"])

            mapping.write_text('{"invalid_atlas_id": "Q"}')
            rejected = run("--finish", "--glyph-map", str(mapping))
            self.assertEqual(rejected.returncode, 1, rejected.stderr)
            self.assertIn("IDs absent from the current atlas: invalid_atlas_id", rejected.stderr)
            self.assertEqual(connections(), joined)

            mapping.write_text(json.dumps({second: 2}), encoding="utf-8")
            rejected = run("--finish", "--glyph-map", str(mapping))
            self.assertEqual(rejected.returncode, 1, rejected.stderr)
            self.assertIn(f"Assign a single visible character other than '?' to each atlas ID: {second}", rejected.stderr)
            self.assertEqual(connections(), joined)

            write_tables("MPPT4")
            retable = run("--profile", str(profile_path))
            self.assertEqual(retable.returncode, 2, retable.stderr or retable.stdout)
            self.assertEqual(connections()["Q1-2"]["mppt"], "MPPT4")
            self.assertEqual(atlas.stat().st_mtime_ns, atlas_stat)

            profile["expected"] = {"module_count": 4}
            for region, count in zip(profile["calibration"]["regions"], (1, 3)):
                region["module"]["expected_count"] = count
            profile_path.write_text(json.dumps(profile), encoding="utf-8")
            self.assertIn("review_glyph_atlas", run("--profile", str(profile_path)).stdout)
            mapping.write_text(json.dumps({**glyphs, second: "2"}))
            checked = run("--finish", "--glyph-map", str(mapping))
            self.assertEqual(checked.returncode, 2, checked.stderr)
            coverage = json.loads(checked.stdout)
            self.assertTrue(coverage["source_count_pass"])
            self.assertFalse(coverage["dc_pass"])
            self.assertEqual(coverage["region_module_counts"], {
                "P1R1": {"expected": 1, "observed": 2}, "P2R2": {"expected": 3, "observed": 2},
            })
