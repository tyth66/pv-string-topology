import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import ezdxf
import pymupdf
from PIL import Image

from inspect_source import pdf_page, source_info
from pdf_review_grid import grid_candidates, locate_grid_rows
from review_source import cad_proposal, path_passages, pdf_access, pdf_crop, pdf_crops, pdf_rect
from review_workflow import path_checks, pdf_geometry_region, pdf_geometry_signatures, scope_calibration_candidates
from reviewed_access import apply_reviewed_access


class ReviewSourceTests(unittest.TestCase):
    def test_outline_measurements_offer_executable_closed_and_segmented_examples(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "plan.pdf"
            bounds = [0, 0, 100, 80]
            blue, red = (0, 0, 1), (1, 0, 0)
            with pymupdf.open() as doc:
                page = doc.new_page(width=100, height=80)
                page.draw_rect((10, 10, 20, 16), color=blue)
                for x, height, color in ((25, 6, blue), (40, 6.1, blue), (55, 6, red)):
                    points = [(x, 10), (x + 10, 10), (x + 10, 10 + height), (x, 10 + height)]
                    for a, b in zip(points, points[1:] + points[:1], strict=True):
                        page.draw_line(a, b, color=color)
                doc.save(source)
            measured = pdf_geometry_signatures(source, [{"page": 1, "bbox": bounds}], pdf_rect, calibration=True)
            region, = measured["regions"]
            self.assertEqual(region["outline_counts"], {"closed_paths": 1, "split_rectangles": 3})
            closed, = region["outline_candidates"]
            split = region["segmented_outline_candidates"]
            self.assertEqual({tuple(item["size_pt"]) for item in split}, {(6, 10), (6.1, 10)})
            self.assertEqual({tuple(item["stroke"]) for item in split}, {blue, red})
            self.assertNotIn("style", closed["example_parameters"])
            self.assertIn("size_tolerance_pt", closed["example_parameters"])
            self.assertTrue(all(item["parameters"]["style"] == "segmented_rectangles" for item in split))
            self.assertTrue(all(len(item["sample"]["seqnos"]) == 4 for item in split))
            sizes = region["segmented_outline_sizes"]
            self.assertEqual((sizes[0]["size_pt"], sizes[0]["count"]), ((6, 10), 2))
            self.assertEqual({tuple(item["stroke"]) for item in sizes[0]["strokes"]}, {blue, red})

    def test_pdf_crop_batch_can_retry_a_corrected_request_in_the_same_directory(self):
        with TemporaryDirectory() as folder:
            root = Path(folder)
            source, output = root / "book.pdf", root / "crops"
            with pymupdf.open() as doc:
                doc.new_page(width=120, height=80)
                doc.new_page(width=90, height=120)
                doc.save(source)
            requests = [{"page": 1}, {"page": 2, "bbox": [0, 0, 120, 80]}]
            with self.assertRaisesRegex(ValueError, "Page 2: box must be inside"):
                pdf_crops(source, requests, output)
            self.assertEqual(list(output.iterdir()), [])
            del requests[1]["bbox"]
            crops = pdf_crops(source, requests, output)["crops"]
            self.assertEqual([crop["source_ref"]["bbox"] for crop in crops],
                             [[0, 0, 120, 80], [0, 0, 90, 120]])
            self.assertTrue(all(Path(crop["image"]).is_file() for crop in crops))
            queue = {"document_type": "pv_topology_review_queue",
                     "sources": {"main": {"path": str(source), "sha256": source_info(source)["sha256"]}},
                     "pdf_crop_batches": {"main": [
                         {"page": 2, "bbox": [10, 20, 40, 60], "topology_issue_indices": [0, 3]}]}}
            shared, = pdf_crops(source, queue, root / "shared")["crops"]
            self.assertEqual(shared["topology_issue_indices"], [0, 3])
            self.assertEqual(shared["source_ref"]["bbox"], [10, 20, 40, 60])

    def test_pdf_crop_measurements_share_each_pages_geometry_and_keep_request_order(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "plan.pdf"
            with pymupdf.open() as doc:
                for y in (20, 40):
                    page = doc.new_page(width=100, height=100)
                    page.draw_line((10, y), (50, y))
                doc.save(source)
            requests = [{"page": page, "bbox": bounds} for page, bounds in
                        [(1, [0, 10, 70, 30]), (2, [0, 30, 70, 50]), (1, [0, 50, 70, 70])]]
            with patch("inspect_source.pdf_page", wraps=pdf_page) as read_page:
                report = pdf_geometry_signatures(source, requests, pdf_rect)
            self.assertEqual(read_page.call_count, 2)
            self.assertEqual([region["page"] for region in report["regions"]], [1, 2, 1])
            self.assertEqual([len(region["stroke_candidates"]) for region in report["regions"]], [1, 1, 0])

    def test_only_modified_pdf_crop_is_measured_when_other_regions_are_already_cached(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "plan.pdf"
            frame = [0, 0, 100, 100]
            with pymupdf.open() as doc:
                doc.new_page(width=100, height=100).draw_line((15, 20), (70, 20))
                doc.new_page(width=100, height=100).draw_line((15, 65), (70, 65))
                doc.save(source)
            inventory = {"source": str(source), "source_sha256": source_info(source)["sha256"],
                         "pages": [{"page": page, "bounds_pt": frame} for page in (1, 2)]}
            scope = {"regions": [
                {"pages": [1], "bounds_pt": [0, 10, 85, 35], "decision": "extract"},
                {"pages": [1], "bounds_pt": [0, 55, 85, 80], "decision": "extract"},
                {"pages": [2], "bounds_pt": [0, 55, 85, 80], "decision": "extract"},
            ]}
            before = scope_calibration_candidates(source, scope, inventory)
            scope["regions"][0]["bounds_pt"] = [10, 12, 85, 35]
            cached = json.loads(json.dumps(before))["regions"]
            opened_pages = []

            def read_page(page, detailed):
                opened_pages.append(page.number + 1)
                return pdf_page(page, detailed)

            with (patch("inspect_source.pdf_page", side_effect=read_page),
                  patch("review_workflow.pdf_geometry_region", wraps=pdf_geometry_region) as measured):
                updated = scope_calibration_candidates(source, scope, inventory, previous=cached)
            self.assertEqual(opened_pages, [1])
            self.assertEqual(measured.call_count, 1)
            self.assertEqual(measured.call_args.args[:2], (1, [10, 12, 85, 35]))
            self.assertEqual([region["measurement"] for region in updated["regions"]],
                             ["measured", "reused", "reused"])

    def test_path_audit_checks_direction_when_the_source_declares_it(self):
        manifest = {"routes": [{"string_id": "S1", "source_polyline_xy": [[0, 1], [8, 1]]}]}
        topology = {"modules": {name: {"polygon": [[x, 0], [x + 1, 0], [x + 1, 2], [x, 2]]}
                                for name, x in (("M1", 1), ("M2", 5))},
                    "strings": [{"string_id": "S1", "ordered_module_ids": ["M2", "M1"],
                                 "direction_basis": "verified_polarity"}]}
        self.assertTrue(path_checks(manifest, topology)[1])
        topology["strings"][0]["direction_basis"] = "canonical"
        self.assertEqual(path_checks(manifest, topology)[1], [])

    def test_ruled_grid_readings_produce_located_access_and_keep_blank_row_alignment(self):
        with TemporaryDirectory() as folder:
            source = Path(folder) / "source.pdf"
            with pymupdf.open() as doc:
                page = doc.new_page(width=170, height=100)
                for x in (10, 50, 90, 130):
                    page.draw_line((x, 10), (x, 50))
                for y in (10, 30, 50):
                    page.draw_line((10, y), (130, y))
                doc.save(source)
            grid = grid_candidates(source, [{"id": "access-1", "page": 1, "bbox": [8, 8, 132, 52],
                                             "columns": {"inverter_id": 0, "label_text": 1, "mppt": 2},
                                             "expected_rows": 2}], Path(folder) / "grid", pdf_rect)
            readings = [{"block": "access-1", "row": 1, "status": "empty"},
                        {"block": "access-1", "row": 2, "inverter_id": "X1", "label_text": "X1-01", "mppt": "MPPT2"}]
            located = locate_grid_rows(source, grid, readings)
            row, = pdf_access(source, located)["reviewed_access"]
            self.assertEqual(row["status"], "match_label")
            self.assertAlmostEqual(row["field_refs"]["label_text"]["bbox"][1], 30, delta=.5)
            label = {"string_id": "X1-01", "group_id": "X1", "source_ref": {"page": 1, "seqnos": [10]}}
            manifest = {"labels": [label], "routes": [], "source": {}, "unresolved": []}
            apply_reviewed_access(manifest, [row], r"(?P<id>(?P<inverter>X\d+)-\d+)")
            self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT2")
            apply_reviewed_access(manifest, [{**row, "inverter_id": "X2", "mppt": "MPPT3"}],
                                  r"(?P<id>(?P<inverter>X\d+)-\d+)")
            self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT2")
            self.assertEqual(manifest["unresolved"][0]["mppt"], "MPPT3")

    def test_rotated_pdf_crop_and_explicit_scanned_cells(self):
        with TemporaryDirectory() as folder:
            source, crop = Path(folder) / "sheet.pdf", Path(folder) / "row.png"
            with pymupdf.open() as doc:
                page = doc.new_page(width=100, height=140)
                page.set_rotation(90)
                doc.save(source)
            evidence = pdf_crop(source, 1, [110, 20, 130, 50], 2, crop)
            self.assertEqual(evidence["source_ref"]["sha256"], source_info(source)["sha256"])
            self.assertEqual(evidence["pixel_origin"], [220, 40])
            with Image.open(crop) as image:
                self.assertEqual(image.size, (40, 60))
            with self.assertRaises(FileExistsError):
                pdf_crop(source, 1, [110, 20, 130, 50], 2, crop)
            locator = {"page": 1, "seqnos": [10]}
            identity = source_info(source)
            record = {"page": 1, "bbox": [12, 22, 65, 32], "block_bbox": [10, 10, 70, 80],
                      "string_id": "S1", "plan_ref": {**identity, **locator}, "label_text": "S1", "inverter_id": "I1",
                      "association_basis": "Matching original label in plan and table", "mppt": "MPPT2",
                      "terminal": "PV01", "count": 3, "cells": {"label_text": [12, 22, 25, 32],
                          "inverter_id": [25, 15, 35, 45], "mppt": [35, 15, 45, 45],
                          "terminal": [45, 22, 55, 32], "count": [55, 22, 65, 32]}}
            row, = pdf_access(source, [record])["reviewed_access"]
            label = {"string_id": "S1", "group_id": "I1", "source_ref": locator}
            apply_reviewed_access({"labels": [label], "routes": [], "source": identity, "unresolved": []}, [row])
            claim, = label["electrical_assignment"]["claims"]
            self.assertEqual(claim["field_refs"]["terminal"]["bbox"], record["cells"]["terminal"])
            self.assertEqual(claim["mppt_source_ref"]["bbox"], record["cells"]["mppt"])
            self.assertEqual(label["count_claims"][0]["source_ref"]["bbox"], record["cells"]["count"])
            with self.assertRaisesRegex(ValueError, "duplicate source row"):
                pdf_access(source, [record, record])
            record["cells"].pop("mppt")
            with self.assertRaisesRegex(ValueError, "locate every transcribed field"):
                pdf_access(source, [record])

    def test_cad_proposal_uses_source_entities_and_displays_selected_members(self):
        with TemporaryDirectory() as folder:
            drawing, output = Path(folder) / "sheet.dxf", Path(folder) / "proposal.png"
            doc = ezdxf.new()
            model = doc.modelspace()
            line = model.add_lwpolyline([(0, 0), (10, 0)]).dxf.handle
            label = model.add_text("S1").dxf.handle
            header = model.add_text("I1").dxf.handle
            doc.saveas(drawing)
            manifest = {"source": source_info(drawing), "inventory": {"modules": [
                {"module_id": "M1", "polygon": [[2, -1], [7, -1], [7, 1], [2, 1]]}]}}
            proposal = {"source_line_handle": line, "ordered_module_ids": ["M1"], "terminal_handles": [],
                        "label_candidates": [{"source_ref": {"entity_handles": [label]}}],
                        "table_header_handle": header, "table_row": {"label_handle": label}}
            evidence = cad_proposal(drawing, manifest, {"proposals": [proposal]}, line, output)
            self.assertEqual(evidence["cable"]["handle"], line)
            self.assertEqual(evidence["labels"][0]["text"], "S1")
            with Image.open(output) as image:
                self.assertEqual(image.width, 1500)

    def test_path_reports_both_crossings_without_changing_extraction(self):
        manifest = {"source": {"coordinate_frame": "drawing_xy"}, "routes": [{"string_id": "S1",
            "source_polyline_xy": [[-2, .8], [3, .8], [3, 0], [-2, 0]], "ordered_module_ids": ["M1"]}],
            "inventory": {"modules": [{"module_id": "M1", "polygon": [[0, -1], [1, -1], [1, 1], [0, 1]]}]}}
        original = json.dumps(manifest)
        evidence = path_passages(manifest, "S1", ["M1"])
        near, far = evidence["modules"][0]["passages"]
        self.assertLess(near["center_distance"], far["center_distance"])
        self.assertGreater(near["start"], far["start"])
        self.assertEqual(json.dumps(manifest), original)
