import json
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

import ezdxf
import pymupdf
from shapely import STRtree, box

import pv_topology.extract.calibration as calibration
import pv_topology.extract.discovery as discover_topology
import pv_topology.extract.region_extraction as region_extraction
from pv_topology.extract.cad.segmented import build_manifest as build_segmented
from pv_topology.extract.cad.strings import build_manifest as build_polyline
from pv_topology.extract.pdf.strings import build_manifest as build_pdf, prepare as prepare_pdf
from pv_topology.topology.compile import read_json
from test_extract_pdf_linework import path, strip
from test_minimal_pipeline import wiring_dxf, wiring_pdf


def cad_namespace(drawing, region, mode):
    return Namespace(drawing=Path(drawing), layout=region.get("layout") or "Model", bounds=region["bounds"],
                     module_layer=region["module_layer"], wire_layer=region["wire_layer"],
                     label_layer=list(region.get("label_layer") or []), access_table_layer=None,
                     access_text_layer=[], access_line_tolerance=0.05, inverter_group=[],
                     terminal_blocks=region.get("terminal_blocks"), label_distance=None, label_margin=None,
                     module_block=region.get("module_block"), module_size=region.get("module_size"),
                     size_tolerance=region.get("size_tolerance"), wire_color=region.get("wire_color"),
                     label_pattern=region.get("label_pattern"), label_unmatched="issue",
                     join_tolerance=region.get("join_tolerance"), min_intersection=region.get("min_intersection"),
                     max_center_offset=region.get("max_center_offset"), min_members=region.get("min_members", 1),
                     match_distance=region.get("match_distance"), match_margin=region.get("match_margin"))


def cad_probe(path, cable=True, block_modules=False):
    doc = ezdxf.new()
    model = doc.modelspace()
    if block_modules:
        block = doc.blocks.new("MODULE")
        block.add_lwpolyline([(0, 0), (8, 0), (8, 4), (0, 4)], close=True)
        for x in (0, 10):
            model.add_blockref("MODULE", (x, 0), dxfattribs={"layer": "MOD"})
    else:
        for x in (0, 10):
            model.add_lwpolyline([(x, 0), (x + 8, 0), (x + 8, 4), (x, 4)], close=True,
                                 dxfattribs={"layer": "MOD"})
    for index in range(24):
        y = 5.5 + index * .15
        model.add_line((0, y), (18, y), dxfattribs={"layer": "DIM"})
    if cable:
        model.add_lwpolyline([(2, 2), (16, 2)], dxfattribs={"layer": "CABLE", "color": 2})
        model.add_lwpolyline([(2, 1), (16, 1)], dxfattribs={"layer": "CABLE", "color": 4})
    model.add_text("A-01(2)", dxfattribs={"layer": "TXT", "insert": (4, 6), "height": 1.5})
    model.add_mtext("说明: 1、组件之间联接采用PV-F-1×4mm2光伏专用电缆进行连接。",
                    dxfattribs={"layer": "NOTES", "insert": (4, -1.5), "char_height": .5})
    doc.saveas(path)


class CalibrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def _page_bounds(self, path):
        with pymupdf.open(path) as document:
            return list(document[0].rect)

    def _cad_region(self):
        return {"mode": "cad", "layout": "Model", "region_id": "probe", "bounds": [-2, -2, 20, 10]}

    def test_pdf_candidates_extract_without_parameters(self):
        pdf = self.root / "book.pdf"
        wiring_pdf(pdf)
        chosen = calibration.candidates(pdf, {"mode": "pdf", "page": 1, "bounds_pt": self._page_bounds(pdf)})
        self.assertTrue(chosen)
        region = {**chosen[0], "page": 1, "bounds_pt": self._page_bounds(pdf)}
        prepared = self.root / "prepared"
        prepare_pdf(pdf, {"regions": [region]}, prepared, quiet=True)
        manifest = build_pdf(read_json(prepared / "prepared.json"), {})
        self.assertEqual(len(manifest["inventory"]["modules"]), 2)
        self.assertEqual(len(manifest["routes"][0]["ordered_module_ids"]), 2)
        self.assertTrue(manifest["labels"])
        self.assertEqual(calibration.score(manifest), (0, 0, 0, 0, 0, 0))

    def test_overlap_review_reports_complete_three_line_labels(self):
        pdf = self.root / "overlap.pdf"
        with pymupdf.open() as document:
            for number, count in enumerate((4, 2, 2), 1):
                page = document.new_page(width=300, height=260)
                for index in range(count):
                    left = 20 + index * 26
                    page.draw_rect((left, 40, left + 20, 50), color=(.4, .4, .4), width=.4)
                page.draw_line((15, 45), (20 + count * 26, 45), color=(0, .5, 0), width=.65)
                page.insert_text((24, 41), f"Q{number}-01({count})", fontsize=8)
                for row in range(count):
                    center_y = 100.2 + row * 30
                    for slot in range(16):
                        center_x = 41 + (slot - 4) * 2.5
                        width, height = ((2, .4) if slot in (4, 7, 13) else (1, 2))
                        page.draw_quad(pymupdf.Quad((center_x - width / 2, center_y - height / 2),
                                                    (center_x + width / 2, center_y - height / 2),
                                                    (center_x + width / 2, center_y + height / 2),
                                                    (center_x - width / 2, center_y + height / 2)),
                                       color=None, fill=(0, 0, 0))
            document.save(pdf)
        review = calibration.pdf_overlap_review(pdf, {"P1": 1, "P2": 2, "P3": 3})
        self.assertEqual(review, {"overview": "P1", "outline_counts": {"P1": 4, "P2": 2, "P3": 2},
                                  "overview_label_count_at_least_details": True, "label_counts": {"P1": 4, "P2": 2, "P3": 2}})

    def test_nearby_sizes_and_local_labels_share_one_inventory(self):
        pdf = self.root / "book.pdf"
        with pymupdf.open() as document:
            page = document.new_page(width=250, height=190)
            for top in (30, 110):
                for index, height in enumerate((42.96, 43.02, 43.08, 43.02)):
                    left = 30 + index * 23
                    page.draw_rect((left, top, left + 21.42 + .06 * (index % 2), top + height), width=.4)
                page.draw_line((25, top + 21), (128, top + 21), color=(0, .5, 0), width=.65)
                page.insert_text((36, top + 18), "S01(4)", fontsize=8)
            page.draw_rect((150, 30, 171.42, 78), width=.4)
            page.insert_text((160, 100), "INV04", fontsize=8)
            document.save(pdf)
        region = {"page": 1, "bounds_pt": self._page_bounds(pdf)}
        options = calibration.candidates(pdf, region)[0]
        prepared = self.root / "prepared"
        prepare_pdf(pdf, {"regions": [{**region, **options}]}, prepared, quiet=True)
        manifest = build_pdf(read_json(prepared / "prepared.json"), {})
        self.assertEqual(len(manifest["inventory"]["modules"]), 8)
        self.assertEqual([label["label_text"] for label in manifest["labels"]], ["S01(4)"] * 2)
        self.assertEqual([label["expected_count"] for label in manifest["labels"]], [4, 4])
        self.assertEqual(len({label["string_id"] for label in manifest["labels"]}), 2)
        self.assertTrue(all(label["group_id"] is None for label in manifest["labels"]))

    def test_short_clean_subset_does_not_outrank_wider_coverage(self):
        partial = {"inventory": {"modules": [{"module_id": "M1"}]},
                   "routes": [{"ordered_module_ids": ["M1"]}]}
        wider = {"inventory": {"modules": [{"module_id": name} for name in ("M1", "M2", "M3")]},
                 "routes": [{"ordered_module_ids": ["M1", "M2"]}, {"ordered_module_ids": ["M2", "M3"]}]}
        self.assertLess(calibration.score(wider, 3), calibration.score(partial, 3))

    def test_segmented_panels_across_two_strokes_share_a_route(self):
        pdf = self.root / "split.pdf"
        with pymupdf.open() as document:
            page = document.new_page(width=150, height=100)
            for left, right, color in [(20, 30, (0, 0, 1)), (32, 42.15, (1, 0, 0))]:
                for level in (30, 50):
                    page.draw_line((left, level), (right, level), color=color)
                for side in (left, right):
                    page.draw_line((side, 30), (side, 50), color=color)
            page.draw_rect((5, 10, 130, 90))
            page.draw_line((22, 40), (40, 40), color=(0, .5, 0), width=.65)
            page.insert_text((20, 37), "S01(2)", fontsize=5)
            document.save(pdf)
        region = {"page": 1, "bounds_pt": self._page_bounds(pdf)}
        chosen = calibration.candidates(pdf, region)[0]
        output = self.root / "prepared"
        prepare_pdf(pdf, {"regions": [{**region, **chosen}]}, output, quiet=True)
        result = build_pdf(read_json(output / "prepared.json"), {})
        self.assertEqual(len(result["inventory"]["modules"]), 2)
        self.assertEqual(result["routes"][0]["ordered_module_ids"], ["P1-R1", "P1-R2"])

    def test_triangle_width_comes_from_strips_crossing_the_array(self):
        pieces = strip((5, 5), (35, 5))
        paths = [path(1, "f", pieces[:3]), path(2, "f", pieces[3:])]
        for item in paths:
            item["stroke"] = None
        index = STRtree([box(0, 0, 15, 10), box(20, 0, 40, 10)])
        cable = calibration._pdf_cables(paths, [0, 0, 60, 60], 10, index)[0]
        self.assertEqual(cable["encoding"], "filled-triangles")
        self.assertLess(cable["width_range"][0], 1)
        self.assertGreater(cable["width_range"][1], 1)

    def test_unwired_array_outranks_single_building_outline(self):
        roof = {"inventory": {"modules": [{"module_id": "roof"}]}}
        array = {"inventory": {"modules": [{"module_id": "first"}, {"module_id": "second"}]}}
        self.assertLess(calibration.score(array, 2), calibration.score(roof, 2))

    def test_ribbons_crossing_modules_share_a_palette_ahead_of_unrelated_marks(self):
        paths = []
        for number, color, top in [(1, [1, 0, 1], 5), (2, [1, 1, 0], 15), (3, [0, 0, 0], 45)]:
            wire = path(number, "fs", strip((5, top), (35, top)) + strip((35, top), (35, top + 10)))
            wire.update(stroke=color, fill=color)
            paths.append(wire)
        index = STRtree([box(0, 0, 15, 20), box(20, 0, 40, 20)])
        candidates = calibration._pdf_cables(paths + paths[2:] * 4, [0, 0, 60, 60], 15, index)
        self.assertEqual(candidates[0]["fill"], [[1, 0, 1], [1, 1, 0]])

    def test_ribbon_width_ignores_isolated_wide_marks(self):
        wire = path(1, "fs", strip((5, 5), (40, 5)) + strip((40, 5), (40, 35)))
        mark = path(2, "fs", strip((5, 2), (40, 2)))
        straight = path(3, "fs", strip((5, 12), (40, 12)))
        for item, scale in [(mark, 5), (straight, .75)]:
            for segment in item["items"]:
                segment[1:] = [(point[0], point[1] * scale) for point in segment[1:]]
        for item in (wire, mark, straight):
            item["stroke"] = [0, 0, 0]
        index = STRtree([box(0, 0, 15, 15), box(20, 0, 35, 15)])
        cable, = calibration._pdf_cables([wire, mark, straight], [0, 0, 60, 60], 15, index)
        low, high = cable["width_range"]
        self.assertLess(low, .75)
        self.assertGreater(high, 1)
        self.assertLess(high, 5)

    def test_cad_polyline_candidate_extracts_without_parameters(self):
        dxf = self.root / "probe.dxf"
        wiring_dxf(dxf)
        chosen = calibration.candidates(dxf, self._cad_region())
        polyline, = [item for item in chosen if item["mode"] == "cad_polyline"]
        args = cad_namespace(dxf, {**polyline, "layout": "Model", "bounds": [-2, -2, 20, 10]}, "cad_polyline")
        manifest = build_polyline(args)
        self.assertEqual(len(manifest["inventory"]["modules"]), 2)
        self.assertEqual(manifest["routes"][0]["string_id"], "A-01")
        self.assertEqual(len(manifest["routes"][0]["ordered_module_ids"]), 2)
        self.assertEqual(calibration.score(manifest), (0, 0, 0, 0, 0, 0))

    def test_cad_segmented_candidate_extracts(self):
        dxf = self.root / "probe.dxf"
        wiring_dxf(dxf)
        chosen = calibration.candidates(dxf, self._cad_region())
        segmented, = [item for item in chosen if item["mode"] == "cad_segmented"]
        args = cad_namespace(dxf, {**segmented, "layout": "Model", "bounds": [-2, -2, 20, 10]}, "cad_segmented")
        manifest = build_segmented(args)
        self.assertEqual(len(manifest["inventory"]["modules"]), 2)
        self.assertEqual(manifest["routes"][0]["string_id"], "A-01")
        self.assertEqual(manifest["labels"][0]["expected_count"], 2)
        self.assertEqual(manifest["labels"][0]["label_text"], "A-01(2)")
        self.assertEqual(len(manifest["routes"][0]["ordered_module_ids"]), 2)

    def test_crossing_cable_outranks_dense_non_crossing_lines(self):
        dxf = self.root / "probe.dxf"
        cad_probe(dxf)
        chosen = calibration.candidates(dxf, self._cad_region())
        self.assertTrue(chosen)
        self.assertTrue(all(item["wire_layer"] == "CABLE" for item in chosen))
        self.assertEqual(chosen[0]["label_layer"], ["TXT"])

    def test_mixed_label_and_cable_layer_keeps_crossing_cable(self):
        dxf = self.root / "probe.dxf"
        cad_probe(dxf)
        doc = ezdxf.readfile(dxf)
        model = doc.modelspace()
        model.add_text("A-00(2)", dxfattribs={"layer": "CABLE", "insert": (4, 7), "height": 1.5})
        doc.saveas(dxf)
        chosen = calibration.candidates(dxf, self._cad_region())
        self.assertTrue(chosen)
        self.assertTrue(all(item["wire_layer"] == "CABLE" for item in chosen))
        self.assertEqual(set(chosen[0]["label_layer"]), {"CABLE", "TXT"})

    def test_label_layers_prefer_labels_with_count_suffix(self):
        dxf = self.root / "probe.dxf"
        cad_probe(dxf)
        doc = ezdxf.readfile(dxf)
        model = doc.modelspace()
        for index in range(5):
            model.add_text(f"A-0{index}", dxfattribs={"layer": "TABLE", "insert": (4, 8 + index), "height": 1.5})
        doc.saveas(dxf)
        chosen = calibration.candidates(dxf, self._cad_region())
        self.assertTrue(chosen)
        self.assertEqual(chosen[0]["label_layer"], ["TXT"])

    def test_block_modules_keep_crossing_cable_selection(self):
        dxf = self.root / "probe.dxf"
        cad_probe(dxf, block_modules=True)
        chosen = calibration.candidates(dxf, self._cad_region())
        self.assertTrue(chosen)
        self.assertTrue(all(item["wire_layer"] == "CABLE" for item in chosen))
        self.assertEqual(chosen[0]["module_block"], "MODULE")

    def test_labels_without_routes_do_not_rank_clean(self):
        for label in ({"string_id": "A-01", "expected_count": 1}, {"string_id": "A-02"}):
            manifest = {"inventory": {"modules": [{"module_id": "M1"}]}, "labels": [label],
                        "routes": [], "unresolved": []}
            self.assertLess((0, 0, 0, 0, 0, 0), calibration.score(manifest))

    def test_unrouted_labels_need_correction(self):
        dxf = self.root / "probe.dxf"
        cad_probe(dxf, cable=False)
        result = region_extraction._select(dxf, self._cad_region(), {"options": None}, self.root)
        self.assertEqual(result["status"], "needs_correction")
        self.assertIn("no traced cable path", result["error"])

    def test_candidates_are_json_serializable(self):
        pdf = self.root / "book.pdf"
        wiring_pdf(pdf)
        chosen = calibration.candidates(pdf, {"mode": "pdf", "page": 1, "bounds_pt": self._page_bounds(pdf)})
        self.assertEqual(json.loads(json.dumps(chosen)), chosen)

    def test_score_prefers_the_better_manifest(self):
        good = {"inventory": {"modules": [{"module_id": "M1"}, {"module_id": "M2"}]},
                "labels": [{"string_id": "A", "expected_count": 2}],
                "routes": [{"string_id": "A", "status": "traced", "ordered_module_ids": ["M1", "M2"]}],
                "unresolved": []}
        bad = {"inventory": {"modules": [{"module_id": "M1"}, {"module_id": "M2"}]},
               "labels": [],
               "routes": [{"string_id": "B", "status": "partial", "member_ids": ["M9"], "gaps": [4]}],
               "unresolved": [{"reason": "unclear"}]}
        self.assertEqual(calibration.score(good), (0, 0, 0, 0, 0, 0))
        self.assertLess(calibration.score(good), calibration.score(bad))

    def test_score_reports_invalid_conflict_and_unresolved(self):
        manifest = {"inventory": {"modules": [{"module_id": "M1"}]},
                    "labels": [],
                    "routes": [{"string_id": "A", "status": "traced", "ordered_module_ids": []},
                               {"string_id": "B", "status": "traced", "ordered_module_ids": ["M1"]},
                               {"string_id": "C", "status": "traced", "ordered_module_ids": ["M1"]}],
                    "unresolved": [{"reason": "a"}, {"reason": "b"}]}
        self.assertEqual(calibration.score(manifest), (1, 0, 1, 0, 0, 2))
        self.assertEqual(json.loads(json.dumps(calibration.score(manifest))),
                         list(calibration.score(manifest)))

    def test_pdf_discovery_reports_visual_hash_and_labels(self):
        pdf = self.root / "book.pdf"
        wiring_pdf(pdf)
        review = self.root / "review"
        review.mkdir()
        discovery = discover_topology.pdf_candidates(pdf, review)
        page = discovery["pages"][0]
        self.assertTrue(page["visual_hash"])
        self.assertEqual(page["string_label_count"], 1)
        self.assertEqual(page["system_tokens"], 0)

    def test_pdf_discovery_uses_semantic_access_headers_without_chinese_titles(self):
        pdf = self.root / "english-access.pdf"
        with pymupdf.open() as document:
            page = document.new_page(width=300, height=180)
            for x, text in ((10, "Direct"), (55, "input"), (95, "registry"),
                            (10, "Inverter"), (10, "MPPT"), (10, "Terminal"),
                            (10, "String"), (10, "Modules"), (160, "INV-01"),
                            (190, "MPPT1"), (220, "INV-01-01")):
                page.insert_text((x, 20 + 12 * (text in {"Inverter", "MPPT", "Terminal", "String", "Modules"})),
                                 text, fontsize=8)
            document.save(pdf)
        discovery = discover_topology.pdf_candidates(pdf, self.root / "review-english")
        page = discovery["pages"][0]
        self.assertIn("inverter", page["access_headings"])
        self.assertIn(1, discovery["access_page_candidates"])

    def test_cad_discovery_reports_visual_hash_and_labels(self):
        dxf = self.root / "probe.dxf"
        wiring_dxf(dxf)
        discovery = discover_topology.cad_candidates(dxf)
        layout = discovery["layouts"][0]
        self.assertTrue(layout["visual_hash"])
        self.assertEqual(layout["string_label_count"], 1)


if __name__ == "__main__":
    unittest.main()
