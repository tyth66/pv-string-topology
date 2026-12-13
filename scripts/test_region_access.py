"""Exercise reading one region's access table and matching it to extracted strings."""

from argparse import Namespace
import json
from pathlib import Path
import tempfile
import unittest

import ezdxf
import pymupdf

from extract_dxf_segmented import build_manifest as build_segmented
from extract_dxf_strings import build_manifest as build_polyline
from region_access import apply_region_access, read_region_access


def access_table_pdf(path, tables=(("UNIT4", "MPPT7", 0),)):
    document = pymupdf.open()
    page = document.new_page(width=220, height=200)
    for group, mppt, offset in tables:
        words = [("直流配置表", 5, 10), (group, 12, 20), ("MPPT编号", 5, 35), ("MPPT端子编号", 5, 47),
                 ("组串编号", 5, 58), ("组串块数", 5, 69), (mppt, 55, 35), ("2", 55, 47),
                 ("11", 55, 58), ("12", 55, 69)]
        for text, x, y in words:
            page.insert_text((x, y + offset), text, fontsize=6, fontname="china-s")
        cell = next(word for word in page.get_text("words") if word[4] == mppt)
        centre = (cell[1] + cell[3]) / 2
        for x in (cell[0] - 3, cell[2] + 3):
            page.draw_rect(pymupdf.Rect(x, centre - 2, x + 0.2, centre + 2), fill=(0, 0, 0), color=None)
    document.save(path)
    return path


def access_table_dxf(path, group="INV1", mppt="MPPT1", count="2", row=None):
    document = ezdxf.new()
    layout = document.modelspace()
    for y in (0, 10, 20):
        layout.add_line((10, y), (30, y), dxfattribs={"layer": "grid"})
    for x in (10, 20):
        layout.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
    layout.add_text(f"{group}逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (15, 25)})
    if mppt is not None:
        layout.add_text(mppt, dxfattribs={"layer": "grid", "insert": (12, 15)})
    layout.add_text(row or f"{group}-01", dxfattribs={"layer": "grid", "insert": (14, 15)})
    if count is not None:
        layout.add_text(f"{count}块/串", dxfattribs={"layer": "counts", "insert": (18, 15)})
    document.saveas(path)
    return path


def cable_dxf(path, label=None, label_at=(20, 30), modules=2):
    document = ezdxf.new()
    for name in ("modules", "cables", "labels"):
        document.layers.new(name)
    layout = document.modelspace()
    for index in range(modules):
        x = index * 60
        layout.add_lwpolyline([(x, 0), (x + 40, 0), (x + 40, 10), (x, 10)],
                              close=True, dxfattribs={"layer": "modules"})
    layout.add_lwpolyline([(0, 5), (60 * modules, 5)], dxfattribs={"layer": "cables"})
    if label is not None:
        layout.add_text(label, dxfattribs={"layer": "labels", "insert": label_at})
    document.saveas(path)
    return path


class RegionAccessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def region(self, drawing, **extra):
        region = {"source_id": "main", "region_id": "L2-R1", "layout": "Model", "bounds": [-5, -5, 40, 30],
                  "access": {"access_table_layer": "grid", "access_text_layer": ["counts"],
                             "access_line_tolerance": 0.05, "inverter_group": {"INV1": "INV-7"}}}
        region.update(extra)
        return region

    def test_layout_region_returns_rows_with_cell_sources(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        table = read_region_access(drawing, self.region(drawing))
        self.assertEqual((table["kind"], table["source_id"], table["region_id"]),
                         ("layout", "main", "L2-R1"))
        self.assertEqual(table["unresolved"], [])
        row, = table["rows"]
        self.assertEqual((row["string_id"], row["group_id"], row["inverter_id"], row["mppt"], row["count"]),
                         ("INV1-01", "INV1", "INV-7", "MPPT1", 2))
        self.assertEqual(row["row_id"], "L2-R1-INV1-INV1-01")
        self.assertEqual(table["coordinate_frame"], "drawing_xy")
        for key in ("source_ref", "label_source_ref", "block_source_ref", "mppt_source_ref", "count_source_ref"):
            self.assertEqual(row[key]["coordinate_frame"], "drawing_xy")
            self.assertTrue(row[key]["entity_handles"])
        self.assertEqual(table["inverters"][0]["group_id"], "INV1")
        self.assertEqual([entry["mppt"] for entry in table["mppt_inventory"]], ["MPPT1"])
        self.assertEqual(json.loads(json.dumps(table))["rows"][0]["mppt"], "MPPT1")

    def test_region_bounds_keep_tables_outside_the_region_unread(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        table = read_region_access(drawing, self.region(drawing, bounds=[200, 200, 240, 230]))
        self.assertEqual((table["rows"], table["inverters"]), ([], []))
        issue, = table["unresolved"]
        self.assertIn("has no supported access table", issue["description"])
        self.assertEqual(issue["region_id"], "L2-R1")

    def test_access_spec_may_not_name_another_document(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        region = self.region(drawing, access={"access_table_layer": "grid", "access_text_layer": ["counts"],
                                              "access_line_tolerance": 0.05, "source": "other.dxf"})
        with self.assertRaisesRegex(ValueError, "must not name another document"):
            read_region_access(drawing, region)

    def test_page_region_reads_only_the_table_inside_the_bounds(self):
        drawing = access_table_pdf(self.root / "book.pdf", tables=(("UNIT4", "MPPT7", 0),
                                                                  ("UNIT9", "MPPT8", 100)))
        region = {"source_id": "main", "region_id": "P2-R1", "page": 1, "bounds": [0, 0, 110, 80],
                  "access": {"data_x_bounds_pt": [40, 100], "row_tolerance_pt": 6, "column_tolerance_pt": 8,
                             "inverter_id_pattern": r"UNIT[0-9]+", "title": "直流配置表"}}
        table = read_region_access(drawing, region)
        self.assertEqual((table["kind"], table["page"], table["coordinate_frame"]), ("page", 1, "pdf_display_pt"))
        self.assertEqual(table["unresolved"], [])
        row, = table["rows"]
        self.assertEqual((row["string_id"], row["group_id"], row["inverter_id"], row["mppt"], row["terminal"],
                          row["count"]), ("UNIT4-11", "UNIT4", "UNIT4", "MPPT7", "2", 12))
        self.assertEqual(row["label_source_ref"]["coordinate_frame"], "pdf_display_pt")
        self.assertEqual(row["block_source_ref"]["bbox"], [5.0, 29.0, 41.0, 36.20000076293945])
        self.assertEqual(row["mppt_source_ref"]["bbox"], [55.0, 29.0, 85.0, 36.20000076293945])

    def test_pdf_reads_the_number_column_in_each_section(self):
        drawing = access_table_pdf(self.root / "book.pdf", tables=(("OTHER1", "MPPT7", 0),
                                                                  ("OTHER2", "MPPT8", 100)))
        with pymupdf.open(drawing) as document:
            page = document[0]
            for offset, value in [(0, "PV01"), (100, "PV02")]:
                page.insert_text((132, 10 + offset), "逆变器编号", fontsize=6, fontname="china-s")
                page.insert_text((135, 35 + offset), value, fontsize=6, fontname="china-s")
            document.saveIncr()
        region = {"page": 1, "bounds": [0, 0, 220, 200],
                  "access": {"row_tolerance_pt": 6, "column_tolerance_pt": 8, "title": "直流配置表"}}
        table = read_region_access(drawing, region)
        self.assertEqual(table["unresolved"], [])
        self.assertEqual([(row["string_id"], row["mppt"]) for row in table["rows"]],
                         [("PV01-11", "MPPT7"), ("PV02-11", "MPPT8")])
        self.assertEqual(table["inverters"][0]["source_ref"]["bbox"][0], 135)
        region["access"]["inverter_id_pattern"] = "OTHER[0-9]+"
        conflict = read_region_access(drawing, region)
        self.assertEqual(conflict["rows"], [])
        self.assertEqual(conflict["unresolved"][0]["candidates"][0]["value"], "PV01")

    def test_ambiguous_or_empty_number_column_does_not_assign_an_inverter(self):
        drawing = access_table_pdf(self.root / "book.pdf", tables=(("OTHER1", "MPPT7", 0),
                                                                  ("OTHER2", "MPPT8", 100)))
        with pymupdf.open(drawing) as document:
            page = document[0]
            for offset in (0, 100):
                page.insert_text((132, 10 + offset), "逆变器编号", fontsize=6, fontname="china-s")
            page.insert_text((135, 35), "PV01", fontsize=6)
            page.insert_text((135, 60), "PV02", fontsize=6)
            document.saveIncr()
        table = read_region_access(drawing, {"page": 1, "bounds": [0, 0, 220, 200],
                                           "access": {"row_tolerance_pt": 6, "column_tolerance_pt": 8,
                                                      "title": "直流配置表"}})
        self.assertEqual(table["rows"], [])
        first, second = table["unresolved"][:2]
        self.assertEqual([item["value"] for item in first["candidates"]], ["PV01", "PV02"])
        self.assertEqual(second["candidates"], [])
        self.assertEqual(second["source_ref"]["bbox"][0], 132)

    def test_apply_writes_relations_and_the_row_sources(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        table = read_region_access(drawing, self.region(drawing))
        manifest = {"source": {}, "unresolved": [], "routes": [
            {"string_id": "INV1-01", "ordered_module_ids": ["m1", "m2"]}], "labels": [
            {"string_id": "INV1-01", "group_id": "INV1", "expected_count": 2,
             "source_ref": {"layout": "Model", "entity_handles": ["L1"]}}]}
        apply_region_access(manifest, [table])
        label = manifest["labels"][0]
        self.assertEqual((label["inverter_id"], label["inverter_status"], label["inverter_basis"]),
                         ("INV-7", "confirmed", "access_table"))
        self.assertEqual((label["mppt"], label["mppt_status"], label["mppt_basis"]),
                         ("MPPT1", "confirmed", "access_table"))
        self.assertEqual((label["terminal"], label["terminal_status"], label["terminal_basis"]),
                         (None, "unresolved", "access_table_cell_missing"))
        self.assertEqual((label["electrical_assignment"]["status"], label["electrical_assignment"]["mppt"]),
                         ("confirmed", "MPPT1"))
        self.assertEqual(label["expected_count"], 2)
        self.assertEqual([claim["mppt"] for claim in label["electrical_assignment"]["claims"]], ["MPPT1"])
        self.assertEqual(manifest["unresolved"], [])
        row, = manifest["access_rows"]
        self.assertEqual(row["row_id"], "L2-R1-INV1-INV1-01")
        self.assertEqual(row["source_id"], "main")
        self.assertEqual(manifest["source"]["access_tables"][0]["rows"], 1)
        self.assertEqual(manifest["source"]["inverter_groups"][0]["inverter_id"], "INV-7")

    def test_apply_compares_printed_counts_and_keeps_both_values(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        table = read_region_access(drawing, self.region(drawing))
        manifest = {"source": {}, "unresolved": [], "routes": [
            {"string_id": "INV1-01", "ordered_module_ids": ["m1", "m2"]}], "labels": [
            {"string_id": "INV1-01", "group_id": "INV1", "label_text": "INV1-01（3）", "expected_count": 3,
             "source_ref": {"layout": "Model", "entity_handles": ["L1"]}}]}
        apply_region_access(manifest, [table])
        label = manifest["labels"][0]
        self.assertIsNone(label["expected_count"])
        self.assertEqual([claim["count"] for claim in label["count_claims"]], [3, 2])
        self.assertEqual(label["count_claims"][0]["source_ref"]["entity_handles"], ["L1"])
        issue, = [item for item in manifest["unresolved"] if item["reason"] == "access_table_count_conflict"]
        self.assertEqual((issue["candidate_counts"], issue["declared_count"], issue["traced_count"]),
                         ([2], 3, 2))

    def test_apply_marks_conflicting_rows_unresolved_and_keeps_the_reading(self):
        main = read_region_access(access_table_dxf(self.root / "main.dxf", mppt="MPPT1"),
                                  self.region(None, source_id="main", region_id="L2-R1"))
        reference = read_region_access(access_table_dxf(self.root / "ref.dxf", mppt="MPPT2"),
                                       self.region(None, source_id="ref1", region_id="L3-R1"))
        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": "INV1-01", "group_id": "INV1", "source_ref": {"layout": "Model"},
             "electrical_assignment": {"status": "confirmed", "mppt": "MPPT9", "terminal": None, "claims": []}}]}
        apply_region_access(manifest, [main, reference])
        label, = manifest["labels"]
        self.assertEqual((label["mppt_status"], label["mppt_basis"]), ("unresolved", "access_table_conflict"))
        self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT9")
        self.assertEqual(label["electrical_assignment"]["status"], "conflict")
        issue, = [item for item in manifest["unresolved"] if item["reason"] == "access_table_conflict"]
        self.assertEqual(issue["candidate_mppts"], ["MPPT1", "MPPT2"])
        self.assertEqual([row["source_id"] for row in manifest["access_rows"]], ["main", "ref1"])
        self.assertEqual([row["row_id"] for row in manifest["access_rows"]],
                         ["L2-R1-INV1-INV1-01", "L3-R1-INV1-INV1-01"])

    def test_table_cannot_silently_override_a_confirmed_plan_connection(self):
        from minimal_compile import compile_manifest

        table = read_region_access(access_table_dxf(self.root / "main.dxf"), self.region(None))
        manifest = {"source": {}, "labels": [{"string_id": "INV1-01", "group_id": "INV1",
                    "source_ref": {"page": 1}, "electrical_assignment": {"status": "confirmed", "mppt": "MPPT9"}}]}
        apply_region_access(manifest, [table])
        issue, = manifest["unresolved"]
        self.assertEqual((issue["drawing_value"], issue["candidate_mppts"]), ("MPPT9", ["MPPT1"]))
        row, = compile_manifest(manifest)["electrical_topology"]["string_connections"]
        self.assertIsNone(row["mppt"])
        self.assertEqual(row["mppt_status"], "unresolved")
        self.assertEqual(row["inverter_status"], "confirmed")

    def test_apply_keeps_the_drawn_mppt_when_the_table_cell_is_blank(self):
        drawing = access_table_dxf(self.root / "blank.dxf", mppt=None)
        table = read_region_access(drawing, self.region(drawing))
        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": "INV1-01", "group_id": "INV1", "source_ref": {"layout": "Model"},
             "electrical_assignment": {"status": "confirmed", "mppt": "MPPT9", "terminal": "3", "claims": []}}]}
        apply_region_access(manifest, [table])
        label, = manifest["labels"]
        self.assertEqual((label["mppt_status"], label["mppt_basis"]), ("confirmed", "drawing"))
        self.assertEqual((label["electrical_assignment"]["mppt"], label["electrical_assignment"]["terminal"]),
                         ("MPPT9", "3"))
        self.assertEqual(label["terminal_status"], "confirmed")
        self.assertEqual(label["inverter_id"], "INV-7")

    def test_apply_reports_a_row_without_a_label(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        table = read_region_access(drawing, self.region(drawing))
        manifest = {"source": {}, "unresolved": [], "labels": []}
        apply_region_access(manifest, [table])
        issue, = manifest["unresolved"]
        self.assertEqual(issue["reason"], "access_row_unmatched")
        self.assertEqual(issue["string_id"], "INV1-01")
        self.assertEqual(manifest["access_rows"][0]["row_id"], "L2-R1-INV1-INV1-01")

    def test_polyline_keeps_an_unlabelled_cable_for_later_correction(self):
        drawing = cable_dxf(self.root / "plain.dxf")
        manifest = build_polyline(Namespace(
            drawing=drawing, layout="Model", bounds=[-5, -5, 130, 40], module_layer="modules",
            wire_layer="cables", label_layer=["labels"], terminal_blocks=None, label_distance=None,
            label_margin=None))
        route, = manifest["routes"]
        self.assertTrue(route["string_id"].startswith("W"))
        self.assertEqual(route["ordered_module_ids"], [module["module_id"] for module in manifest["inventory"]["modules"]])
        label, = manifest["labels"]
        self.assertEqual(label["string_id"], route["string_id"])
        self.assertNotIn("label_text", label)
        issue, = manifest["unresolved"]
        self.assertEqual((issue["reason"], issue["string_id"]), ("missing_label", route["string_id"]))
        self.assertEqual(issue["candidate_string_ids"], [])
        self.assertEqual(issue["candidate_paths"][0]["ordered_module_ids"], route["ordered_module_ids"])

    def test_polyline_keeps_a_cable_whose_nearest_label_is_out_of_reach(self):
        drawing = cable_dxf(self.root / "far.dxf", label="A-01(2)", label_at=(20, 400))
        manifest = build_polyline(Namespace(
            drawing=drawing, layout="Model", bounds=[-5, -5, 130, 420], module_layer="modules",
            wire_layer="cables", label_layer=["labels"], terminal_blocks=None, label_distance=None,
            label_margin=None))
        route, = manifest["routes"]
        issue, = manifest["unresolved"]
        self.assertEqual((issue["reason"], issue["candidate_string_ids"]), ("missing_label", ["A-01"]))
        self.assertEqual([entry["string_id"] for entry in issue["label_candidates"]], ["A-01"])
        self.assertEqual(sorted(label["string_id"] for label in manifest["labels"]), ["A-01", route["string_id"]])

    def test_segmented_keeps_an_unlabelled_cable_for_later_correction(self):
        drawing = cable_dxf(self.root / "segments.dxf", modules=2)
        manifest = build_segmented(Namespace(
            drawing=drawing, layout="Model", bounds=[-5, -5, 130, 40], module_layer="modules",
            wire_layer="cables", label_layer=["labels"], module_block=None, module_size=[10, 40],
            size_tolerance=0.1, wire_color=256, label_pattern=r"(?P<group>A)-[0-9]+",
            label_unmatched="issue", join_tolerance=0.01, min_intersection=0.0001, max_center_offset=5,
            min_members=1, match_distance=10, match_margin=1))
        route, = manifest["routes"]
        self.assertTrue(route["string_id"].startswith("W"))
        self.assertEqual(route["status"], "traced")
        label, = manifest["labels"]
        self.assertNotIn("label_text", label)
        issue, = manifest["unresolved"]
        self.assertEqual((issue["reason"], issue["string_id"]), ("missing_label", route["string_id"]))
        self.assertEqual(issue["candidate_paths"][0]["source_entity_handles"], route["source_entity_handles"])


if __name__ == "__main__":
    unittest.main()
