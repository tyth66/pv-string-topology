"""Validate stroked PDF cables and outlined text through the public task workflow."""

from argparse import Namespace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import pymupdf

from evidence_refs import matches_ref
from extract_pdf_linework import extract
from extract_pdf_strings import associate_labels, boundary_label_candidates, region_labels
from inspect_source import pdf_page, source_info
from review_workflow import audit_delivery, pdf_calibration_report, pdf_holdout_refs
from source_locators import SourceLocators, same_location
from test_run_topology import TaskCLI

STROKE_GLYPHS = {
    "A": [[(0, 5), (1.5, 0), (3, 5)], [(0.7, 3), (2.3, 3)]],
    "#": [[(.9, 0), (.6, 5)], [(2.3, 0), (2, 5)], [(0, 1.6), (3, 1.6)], [(0, 3.2), (3, 3.2)]],
    "-": [[(0, 2.5), (2, 2.5)]],
    "1": [[(0, 1), (1.8, 0), (1.8, 5)]],
    "2": [[(0, 1), (1, 0), (2.8, 1), (2.5, 2.5), (0, 5), (3, 5)]],
    "(": [[(1.2, 0), (0, 1.7), (0, 3.3), (1.2, 5)]],
    ")": [[(0, 0), (1.2, 1.7), (1.2, 3.3), (0, 5)]],
    "块": [[(0, 0), (0, 5)], [(0, 2.3), (3, 2.3)], [(2, 0), (1, 5)], [(1.4, 3.1), (3, 5)]],
}


class PdfStrokeTests(unittest.TestCase):
    def test_stroked_glyph_and_grouped_cables_publish_and_audit(self):
        with TemporaryDirectory() as temp:
            folder = Path(temp)
            original = folder / "book.pdf"
            words = ["A-1(2块)", "A#-2(2块)"]
            with pymupdf.open() as doc:
                page = doc.new_page(width=150, height=120)
                pair = page.new_shape()
                for y, word in zip((45, 85), words):
                    for x in (32, 60):
                        page.draw_rect((x, y - 5, x + 20, y + 5), color=(.4, .4, .4), width=.4)
                    pair.draw_polyline([(25, y - 3), (27, y), (84, y)])
                    for slot, char in enumerate(word):
                        if y == 85 and char == "-":
                            x = 38 + 4 * slot
                            rect = pymupdf.Rect(x, y - 8.6, x + 2, y - 8.4)
                            page.draw_rect(rect, color=None, fill=(0, 0, 0))
                            page.draw_rect(rect, color=(0, 0, 0), width=.6)
                            continue
                        glyph = page.new_shape()
                        for parts in STROKE_GLYPHS[char]:
                            glyph.draw_polyline([(38 + 4 * slot + x, y - 11 + dy) for x, dy in parts])
                        glyph.finish(color=(0, 0, 0), fill=(0, 0, 0) if y == 85 else None,
                                     width=.6, closePath=False)
                        glyph.commit()
                pair.finish(color=(0, .5, 0), width=.65, closePath=False)
                pair.commit()
                doc.new_page(width=150, height=120).insert_text((12, 20), "Cover notes")
                doc.save(original)
            bounds = [0, 0, 150, 120]
            config = {"glyph_distance": .08, "regions": [{"page": 1, "bounds_pt": bounds,
                "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
                "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                          "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
                "label": {"style": "stroked_glyphs", "strokes": [[0, 0, 0]], "stroke_width_range": [.57, .63],
                          "prefix_glyphs": [1, 2], "serial_glyphs": [1, 1], "suffix_glyphs": 4,
                          "glyph_height_pt": [4.8, 5.2], "dash_width_pt": [1.9, 2.1], "dash_max_height_pt": .3,
                          "baseline_tolerance_pt": 1, "reach_pt": 27, "match_distance_pt": 12, "match_margin_pt": 2},
            }]}
            probe, = pdf_calibration_report(original, config)["regions"]
            self.assertEqual((probe["modules"], probe["labels"], probe["routes"]), (4, 2, 2))
            with pymupdf.open(original) as doc:
                page = pdf_page(doc[0], detailed=True)
            cropped = {**config["regions"][0], "bounds_pt": [43, 0, 150, 120], "region_id": "P1R1"}
            labels = region_labels(page, cropped, cropped["bounds_pt"])
            boundary = boundary_label_candidates(page, cropped, labels)
            self.assertEqual([item["source_ref"] for item in boundary], probe["label_candidates"])
            first, second = [item["source_ref"] for item in probe["route_candidates"]]
            self.assertEqual(first["seqnos"], second["seqnos"])
            self.assertNotEqual(first["path_items"], second["path_items"])
            locators = SourceLocators(source_info(original))
            self.assertFalse(same_location(locators.resolve(first), locators.resolve(second)))
            self.assertFalse(matches_ref({"page": 1, "seqnos": first["seqnos"]}, first))
            invalid = {**first, "path_items": [{**first["path_items"][0], "stop": 999}]}
            with self.assertRaisesRegex(ValueError, "invalid stroke item range"):
                locators.resolve(invalid)
            sample = {"string_id": "A#-2", "label_ref": probe["label_candidates"][1], "route_ref": second,
                      "inverter_id": None, "mppt": None, "ordered_module_points": [[42, 85], [70, 85]]}
            holdouts = pdf_holdout_refs(original, config, {"holdouts": [sample]})["holdouts"]
            task = TaskCLI(self, folder, original, scope={"regions": [
                {"pages": [1], "bounds_pt": bounds, "decision": "extract", "reason": "Sample wiring", "parameters": "wiring",
                 "evidence": {"labels": "present", "series_wiring": "present", "string_access": "absent"},
                 "source_refs": [{"page": 1, "bbox": bounds}]},
                {"pages": [2], "decision": "exclude", "reason": "Cover notes"},
            ]}, holdouts={"calibration_string_ids": ["A-1"], "samples": []})
            task.call("discover")
            assessed = task.call("extract", 2)
            assessment = task.load(assessed, "preflight_report")["scope_assessment"]
            self.assertEqual(assessed["next_action"]["action"], "extract")
            task.task["extraction"] = {"mode": "pdf", "calibration": {"glyph_distance": config["glyph_distance"]},
                                       "parameters": {"wiring": {key: value for key, value in config["regions"][0].items()
                                                                 if key not in ("page", "bounds_pt")}}}
            task.task["review"] = {"access": [{
                "status": "match_label", "label_text": "A-1", "inverter_id": "I-1", "mppt": "MPPT1",
                "source_ref": {"page": 1, "bbox": [100, 30, 125, 35]},
                "access_block_ref": {"page": 1, "bbox": [100, 20, 135, 25]},
            }]}
            requested = task.call("extract", 2)
            report = task.load(requested, "preflight_report")
            self.assertEqual(report["preparation"], "generated")
            self.assertEqual(len(report["regions"][0]["component_candidates"]), 4)
            self.assertNotIn("ordered_module_ids", json.dumps(report))
            self.assertNotIn("candidate_manifest", requested["artifacts"])
            self.assertEqual([block["holdout_status"] for block in report["access_blocks"]], ["required"])
            self.assertEqual(requested["next_action"]["action"], "extract")
            self.assertTrue({"holdouts_required", "access_block_holdouts_required",
                             "review_glyph_atlas"} <= {item["code"] for item in requested["diagnostics"]})
            cache = task.root / "work/engine/work"
            self.assertFalse(any((cache / name).exists() for name in ("holdout-plan.json", "profile.json", "raw")))
            (folder / "glyphs.json").write_text('{"stale":"X","also-stale":"bad"}', encoding="utf-8")
            task.task["review"]["glyph_map"] = "glyphs.json"
            task.task["holdouts"]["samples"] = [{**sample, "ordered_module_points": [[2, 2], [3, 3]]}]
            retry = task.call("extract", 2)
            messages = " ".join(item["message"] for item in retry["diagnostics"])
            self.assertIn("point 1", messages)
            self.assertIn("point 2", messages)
            self.assertIn("IDs absent", messages)
            self.assertIn("single visible character", messages)
            self.assertEqual([block["holdout_status"] for block in
                              task.load(retry, "preflight_report")["access_blocks"]], ["required"])
            self.assertEqual(retry["next_action"]["action"], "extract")
            self.assertEqual(retry["status"], "needs_input")
            self.assertFalse((cache / "holdout-plan.json").exists())
            template = {}
            for row, text in zip(report["regions"][0]["label_readings"], words, strict=True):
                for glyph, char in zip(row["glyphs"], text, strict=True):
                    self.assertEqual(template.setdefault(glyph, char), char)
            (folder / "glyphs.json").write_text(json.dumps(template), encoding="utf-8")
            task.task["review"] = {"glyph_map": "glyphs.json"}
            task.task["holdouts"]["samples"] = [sample]
            result = task.call("extract")
            plan = task.load(result, "holdout_plan")
            self.assertEqual(plan["initial_holdouts"]["A#-2"]["ordered_module_refs"], holdouts[0]["ordered_module_refs"])
            self.assertEqual(task.load(result, "preflight_report")["preparation"], "reused")
            self.assertEqual(task.load(result, "geometry_preparation")["origin"], "preflight")
            log = task.root / "work/engine/work/logs/extract_pdf_strings.log"
            self.assertEqual(log.read_text().count("extract_pdf_strings.py prepare "), 1)
            reuse = task.call("extract")
            self.assertEqual(reuse["publication_id"], result["publication_id"])
            self.assertIn("draft_reused", [item["code"] for item in reuse["diagnostics"]])
            self.assertEqual(reuse["artifacts"]["preflight_report"], result["artifacts"]["preflight_report"])
            self.assertEqual(task.load(result, "coverage")["gates"]["dc"]["status"], "pass")
            self.assertEqual(task.load(result, "coverage")["gates"]["independent_holdout"]["status"], "pass")
            self.assertEqual(task.load(result, "coverage")["gates"]["electrical"]["status"], "fail")
            topology = task.load(result, "draft_topology")
            self.assertEqual([row["string_id"] for row in topology["strings"]], ["A-1", "A#-2"])
            self.assertEqual([row["declared_module_count"] for row in topology["labels"]], [2, 2])
            self.assertEqual(topology["electrical_topology"]["string_connections"], [])
            adjusted = [0, 0, 140, 120]
            task.task["scope"]["regions"][0]["bounds_pt"] = adjusted
            task.task["scope"]["regions"].append({"pages": [1], "decision": "exclude", "remainder": True,
                                                  "reason": "Margin beyond wiring"})
            refined = task.call("extract")
            refined_report = task.load(refined, "preflight_report")
            local = refined_report["scope_assessment"]
            self.assertEqual(local["page_scope_sha256"], assessment["page_scope_sha256"])
            self.assertNotEqual(local["scope_sha256"], assessment["scope_sha256"])
            self.assertEqual(task.load(refined, "holdout_plan"), plan)
            self.assertEqual(task.load(refined, "coverage")["gates"]["independent_holdout"]["status"], "pass")
            self.assertEqual(refined_report["calibration_candidates"]["regions"][0]["bbox"], adjusted)
            self.assertNotIn("calibration_comparison", refined_report["regions"][0])

            task.task["scope"]["regions"][0].update(decision="reference")
            changed = task.call("extract", 2)
            self.assertEqual(changed["next_action"]["action"], "extract")
            self.assertIsNone(changed["publication_id"])
            task.task["scope"]["regions"][0].update(decision="extract")
            reviewed = task.call("finalize")
            self.assertEqual(reviewed["status"], "completed_with_unresolved")
            self.assertFalse((task.root / "work/engine/overlays").exists())
            raw = task.path_for(reviewed, "topology").parent / "provenance/extraction_manifest.json"
            swapped = json.loads(raw.read_text())
            swapped["routes"][0]["source_ref"]["path_items"] = second["path_items"]
            raw.write_text(json.dumps(swapped), encoding="utf-8")
            self.assertTrue(any("path differs from the cited original PDF strokes" in issue
                                for issue in audit_delivery(raw.parent)["issues"]))
            sample["ordered_module_points"].reverse()
            self.assertEqual(task.call("audit", 1, "--publication", reviewed["publication_id"])["status"], "failed")
            revised = task.call("finalize")
            gates = task.load(revised, "report")["coverage"]["gates"]
            self.assertEqual(gates["holdout"]["status"], "pass")
            self.assertEqual(gates["independent_holdout"]["status"], "fail")
            self.assertEqual(revised["status"], "completed_with_unresolved")

    def test_strokes_keep_crossings_separate_and_flag_endpoint_branches(self):
        with pymupdf.open() as doc:
            page = doc.new_page(width=80, height=80)
            for a, b in [((10, 20), (30, 20)), ((20, 10), (20, 30)),
                         ((42, 45), (52, 45)), ((52, 45), (62, 45)), ((52, 45), (52, 58)),
                         ((5, 71), (50, 71))]:
                page.draw_line(a, b, color=(0, 0, 0), width=.7, dashes="[2 2] 0" if a[1] == 71 else None)
            args = Namespace(bounds=[0, 0, 80, 80], encoding="stroked-polylines", stroke=[[0, 0, 0]],
                             width_range=[.69, .71], min_span=8, join_tolerance=.05)
            result = extract({"source": {}, "coordinate_frame": "pdf_display_pt",
                              "pages": [pdf_page(page, detailed=True)]}, args)
        self.assertEqual(len(result["candidates"]), 2)
        issue, = result["unresolved"]
        self.assertEqual(issue["reason"], "ambiguous_stroke_connection")
        self.assertEqual(len(issue["path_items"]), 3)

    def test_overprinted_label_requires_same_reading_and_position(self):
        glyphs = dict(zip("abcdef", "A-1(2)"))
        config = {"style": "stroked_glyphs", "overprint_tolerance_pt": .5,
                  "match_distance_pt": 15, "match_margin_pt": 2}
        labels = [{"glyphs": list(glyphs), "source_ref": {"seqnos": [i], "bbox": [5, y, 19, y + 4]}}
                  for i, y in enumerate((9, 9.25, 20))]
        region = {"page": 1, "calibration": {"label": config}, "labels": labels,
                  "routes": [{"source_polyline_pt": [[0, 16], [30, 16]]}]}
        main, distinct = associate_labels(region, glyphs, [])[0]
        self.assertEqual(main["source_ref"], {"seqnos": [0, 1], "bbox": [5, 9, 19, 13.25]})
        self.assertEqual(distinct["source_ref"]["seqnos"], [2])
