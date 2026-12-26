"""Exercise reading one region's access table and matching it to extracted strings."""

from argparse import Namespace
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import ezdxf
import pymupdf

from pv_topology.tools.regions import run_regions
from pv_topology.extract.sources import source_info
from pv_topology.topology.corrections import correct_rows, review_issues
from pv_topology.extract.cad.segmented import build_manifest as build_segmented
from pv_topology.extract.cad.strings import build_manifest as build_polyline
from pv_topology.extract.access.dxf_tables import BLANK_ROW_NOTE
from pv_topology.extract.access.region import apply_region_access, read_region_access
from pv_topology.extract.region_extraction import extract_region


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


def sequence_access_table_dxf(path):
    document = ezdxf.new()
    layout = document.modelspace()
    for y in (0, 20, 30, 40, 50):
        layout.add_line((0, y), (100, y), dxfattribs={"layer": "grid"})
    layout.add_line((0, 10), (10, 10), dxfattribs={"layer": "grid"})
    for x in (0, 10, 20, 100):
        layout.add_line((x, 0), (x, 50), dxfattribs={"layer": "grid"})
    layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (50, 55)})
    layout.add_text("序号", dxfattribs={"layer": "grid", "insert": (5, 45)})
    for seq, y in zip((1, 2, 3, 4), (35, 25, 15, 5), strict=True):
        layout.add_text(str(seq), dxfattribs={"layer": "grid", "insert": (5, y)})
    for index, y in enumerate((35, 25), 1):
        layout.add_text(f"INV1-0{index}", dxfattribs={"layer": "grid", "insert": (60, y)})
        layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (85, y)})
        layout.add_text(f"MPPT{index}", dxfattribs={"layer": "grid", "insert": (35, y)})
    layout.add_text("MPPT3", dxfattribs={"layer": "grid", "insert": (35, 5)})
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


def access_row(string_id, group_id, count, mppt, terminal, region_id="T-R1"):
    return {
        "row_id": f"{region_id}-{group_id or '?'}-{string_id}",
        "string_id": string_id,
        "group_id": group_id,
        "inverter_id": group_id,
        "mppt": mppt,
        "terminal": terminal,
        "count": count,
        "source_id": "main",
        "region_id": region_id,
        "source_ref": {"source_id": "main", "unit_id": "T", "page": 1,
                       "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 100, 50]},
    }


def access_table(rows, region_id="T-R1"):
    return {
        "kind": "page", "page": 1, "source_id": "main", "region_id": region_id,
        "source_ref": {"source_id": "main", "unit_id": "T", "page": 1,
                       "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 100, 100]},
        "inverters": [], "mppt_inventory": [], "unresolved": [], "rows": rows,
    }


def access_label(string_id, count, group_id=None, label_text=None):
    return {
        "string_id": string_id,
        "group_id": group_id,
        "expected_count": count,
        "label_text": label_text or f"{string_id}({count})",
        "source_ref": {"source_id": "main", "unit_id": "L", "page": 2,
                       "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 20, 10]},
    }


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
        self.assertNotIn("table_bounds_review", table)
        row, = table["rows"]
        self.assertEqual((row["string_id"], row["group_id"], row["inverter_id"], row["mppt"], row["count"]),
                         ("INV1-01", "INV1", "INV-7", "MPPT1", 2))
        self.assertEqual(row["row_id"], "L2-R1-INV1-INV1-01")
        self.assertEqual(table["coordinate_frame"], "drawing_xy")
        for key in ("source_ref", "label_source_ref", "block_source_ref", "mppt_source_ref", "count_source_ref"):
            self.assertEqual(row[key]["coordinate_frame"], "drawing_xy")
            self.assertTrue(row[key]["entity_handles"])
        document, _ = ezdxf.recover.readfile(drawing)
        entities = {entity.dxf.handle: entity for entity in document.modelspace()}
        for key in ("label_source_ref", "block_source_ref", "mppt_source_ref", "count_source_ref"):
            reference = row[key]
            self.assertEqual({entities[handle].dxf.layer for handle in reference["entity_handles"]},
                             {reference["layer"]}, key)
        self.assertEqual(row["count_source_ref"]["layer"], "counts")
        self.assertEqual(table["mppt_inventory"][0]["source_ref"]["layer"], "grid")
        self.assertEqual(table["inverters"][0]["group_id"], "INV1")
        self.assertEqual([entry["mppt"] for entry in table["mppt_inventory"]], ["MPPT1"])
        self.assertEqual(json.loads(json.dumps(table))["rows"][0]["mppt"], "MPPT1")

    def test_layout_region_reports_table_bounds_outside_selection_without_a_new_issue(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        table = read_region_access(drawing, self.region(drawing, bounds=[5, 5, 40, 30]))
        self.assertEqual(len(table["rows"]), 1)
        self.assertEqual(table["unresolved"], [])
        review, = table["table_bounds_review"]
        self.assertEqual(review["group_id"], "INV1")
        self.assertEqual(review["table_bounds"], [10.0, 0.0, 30.0, 20.0])
        self.assertEqual(review["selected_bounds"], [5, 5, 40, 30])
        self.assertIn("extend beyond the selected access region", review["description"])
        self.assertEqual(review["source_ref"]["coordinate_frame"], "drawing_xy")
        self.assertTrue(review["source_ref"]["entity_handles"])

    def test_layout_region_table_bounds_review_ignores_rounding_within_line_tolerance(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        rounded = read_region_access(drawing, self.region(drawing, bounds=[10.02, 0.02, 29.98, 30]))
        self.assertEqual(len(rounded["rows"]), 1)
        self.assertNotIn("table_bounds_review", rounded)
        truncated = read_region_access(drawing, self.region(drawing, bounds=[10.06, 0.02, 29.98, 30]))
        review, = truncated["table_bounds_review"]
        self.assertEqual(review["table_bounds"], [10.0, 0.0, 30.0, 20.0])
        self.assertEqual(review["selected_bounds"], [10.06, 0.02, 29.98, 30])

    def test_layout_regions_reuse_shared_document_cache_until_file_changes(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        with patch("ezdxf.recover.readfile", wraps=ezdxf.recover.readfile) as readfile:
            first = read_region_access(drawing, self.region(drawing))
            second = read_region_access(
                drawing, self.region(drawing, region_id="L2-R2"))
            self.assertEqual(readfile.call_count, 1)

            access_table_dxf(drawing, group="INV2", mppt="MPPT2", count="3")
            changed = read_region_access(
                drawing, self.region(drawing, region_id="L2-R3"))
            self.assertEqual(readfile.call_count, 2)
        self.assertEqual([row["string_id"] for row in first["rows"]], ["INV1-01"])
        self.assertEqual([row["string_id"] for row in second["rows"]], ["INV1-01"])
        self.assertEqual([row["string_id"] for row in changed["rows"]], ["INV2-01"])
        self.assertEqual(changed["rows"][0]["count"], 3)

    def test_regions_share_one_document_across_extracts(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        digest = source_info(drawing)["sha256"]
        task = {"sources": {"main": {"source": str(drawing), "drawing": str(drawing), "sha256": digest}}}
        ledger = {"units": [{"unit_id": "L2-U1", "signals": {}}, {"unit_id": "L2-U2", "signals": {}}]}
        regions = [
            self.region(drawing, region_id="L2-R1", unit_id="L2-U1", role="access"),
            self.region(drawing, region_id="L2-R2", unit_id="L2-U2", role="access"),
        ]
        with patch("ezdxf.recover.readfile", wraps=ezdxf.recover.readfile) as readfile:
            first = run_regions(self.root / "extract-1", task, ledger, regions, {})[2]
            second = run_regions(self.root / "extract-2", task, ledger, regions, {})[2]
        self.assertEqual(readfile.call_count, 1)
        self.assertEqual({entry["status"] for entry in first.values()}, {"done"})
        self.assertEqual({entry["status"] for entry in second.values()}, {"done"})

    def test_region_cache_hit_does_not_decode_or_reread_the_table(self):
        drawing = access_table_dxf(self.root / "table.dxf")
        region = self.region(drawing, region_id="L2-R1", unit_id="L2-U1", role="access")
        directory = self.root / "extract"
        first = extract_region(directory, drawing, region, {}, "digest")
        self.assertFalse(first["reused"])
        with patch("pv_topology.extract.region_extraction.read_region_access", side_effect=AssertionError("read called")), patch(
                "ezdxf.recover.readfile", side_effect=AssertionError("decode called")):
            second = extract_region(directory, drawing, region, {}, "digest")
        self.assertTrue(second["reused"])
        self.assertEqual(second["table"]["rows"][0]["string_id"], "INV1-01")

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

    def test_explicit_pdf_rows_keep_the_original_text_and_distinct_duplicates(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        region = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                  "bounds": [0, 0, 220, 200],
                  "access": {"rows": [
                      {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT1",
                       "terminal": "PV02", "count": 16, "source_ref": reference},
                      {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT2",
                       "terminal": "PV04", "count": 16, "source_ref": reference},
                  ]}}
        table = read_region_access(drawing, region)
        self.assertEqual(table["unresolved"], [])
        self.assertEqual([row["string_id"] for row in table["rows"]], ["N201 ZC01", "N201 ZC01"])
        self.assertEqual([row["mppt"] for row in table["rows"]], ["MPPT1", "MPPT2"])
        self.assertEqual([row["terminal"] for row in table["rows"]], ["PV02", "PV04"])
        self.assertEqual([row["count"] for row in table["rows"]], [16, 16])
        self.assertEqual(table["rows"][0]["label_source_ref"], reference)
        self.assertEqual(table["rows"][0]["mppt_source_ref"], reference)
        self.assertEqual(table["rows"][0]["terminal_source_ref"], reference)
        self.assertEqual(table["rows"][0]["count_source_ref"], reference)
        self.assertNotEqual(table["rows"][0]["row_id"], table["rows"][1]["row_id"])
        reordered = read_region_access(drawing, {**region, "access": {
            "rows": list(reversed(region["access"]["rows"]))}})
        self.assertEqual({row["mppt"]: row["row_id"] for row in table["rows"]},
                         {row["mppt"]: row["row_id"] for row in reordered["rows"]})

        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": "N201ZC01", "group_id": "N201", "source_ref": {"page": 1}}]}
        apply_region_access(manifest, [table])
        label, = manifest["labels"]
        self.assertEqual((label["mppt"], label["mppt_status"]), (None, "unresolved"))
        issue, = [item for item in manifest["unresolved"] if item.get("candidate_mppts")]
        self.assertEqual(issue["candidate_mppts"], ["MPPT1", "MPPT2"])
        self.assertEqual([row["string_id"] for row in manifest["access_rows"]], ["N201 ZC01", "N201 ZC01"])

    def test_explicit_pdf_rows_keep_the_group_and_inverter_id_separate(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        region = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                  "bounds": [0, 0, 220, 200], "access": {"rows": [
                      {"string_id": "N201 ZC01", "group_id": "N201", "inverter_id": "INV-N201",
                       "mppt": "MPPT1", "terminal": "PV02", "count": 16, "source_ref": reference}]}}
        table = read_region_access(drawing, region)
        self.assertEqual((table["rows"][0]["group_id"], table["rows"][0]["inverter_id"]),
                         ("N201", "INV-N201"))
        self.assertEqual(table["rows"][0]["row_id"], "P13-R1-N201-N201 ZC01")
        self.assertEqual((table["inverters"][0]["group_id"], table["inverters"][0]["inverter_id"]),
                         ("N201", "INV-N201"))
        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": "N201ZC01", "group_id": "N201", "source_ref": {"page": 1}}]}
        apply_region_access(manifest, [table])
        label, = manifest["labels"]
        self.assertEqual((label["inverter_id"], label["inverter_status"]), ("INV-N201", "confirmed"))
        self.assertEqual(manifest["source"]["inverter_groups"],
                         [{"group_id": "N201", "inverter_id": "INV-N201", "source_ref": reference}])

    def test_explicit_pdf_rows_require_a_viewed_page_area(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        row = {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT1",
               "terminal": "PV02", "count": 16, "source_ref": reference}
        region = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                  "bounds": [0, 0, 220, 200],
                  "access": {"rows": [row]}}
        for field, value in (("page", 2), ("coordinate_frame", "drawing_xy")):
            with self.subTest(field=field):
                bad = {**row, "source_ref": {**reference, field: value}}
                with self.assertRaisesRegex(ValueError, field):
                    read_region_access(drawing, {**region, "access": {"rows": [bad]}})
        outside = {**row, "source_ref": {**reference, "bbox": [190, 190, 230, 230]}}
        with self.assertRaisesRegex(ValueError, "bounds"):
            read_region_access(drawing, {**region, "access": {"rows": [outside]}})
        layout = {key: value for key, value in region.items() if key != "page"}
        layout["layout"] = "Model"
        with self.assertRaisesRegex(ValueError, "PDF page"):
            read_region_access(drawing, layout)

    def test_native_duplicate_rows_keep_the_legacy_row_id(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        references = [
            {"page": 1, "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 80, 20]},
            {"page": 1, "coordinate_frame": "pdf_display_pt", "bbox": [5, 20, 80, 35]},
        ]
        table = {"rows": [
            {"string_id": "Q1-01", "group_id": "Q1", "mppt": "MPPT1",
             "terminal": "PV1", "count": 2, "source_ref": references[0]},
            {"string_id": "Q1-01", "group_id": "Q1", "mppt": "MPPT2",
             "terminal": "PV2", "count": 2, "source_ref": references[1]},
        ]}
        region = {"source_id": "main", "region_id": "P1-R1", "page": 1,
                  "bounds": [0, 0, 220, 200],
                  "access": {"row_tolerance_pt": 1, "column_tolerance_pt": 2}}
        with patch("pv_topology.extract.access.region.read_page_access", return_value=table):
            result = read_region_access(drawing, region)
        legacy = [f"P1-R1-Q1-Q1-01-{sha256(json.dumps(reference, sort_keys=True).encode()).hexdigest()[:16]}"
                  for reference in references]
        self.assertEqual([row["row_id"] for row in result["rows"]], legacy)

    def test_explicit_pdf_rows_reject_cell_refs_and_ambiguous_duplicates(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        one = {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT1",
               "terminal": "PV02", "count": 16, "source_ref": reference}
        region = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                  "bounds": [0, 0, 220, 200], "access": {"rows": [one]}}
        for field in ("mppt_source_ref", "terminal_source_ref", "count_source_ref", "access_block_ref"):
            with self.subTest(field=field), self.assertRaisesRegex(
                    ValueError, "Unsupported explicit access row fields"):
                read_region_access(drawing, {**region, "access": {"rows": [{**one, field: reference}]}})
        with self.assertRaisesRegex(ValueError, "share row_id"):
            read_region_access(drawing, {**region, "access": {"rows": [one, dict(one)]}})

    def test_explicit_pdf_rows_inherit_the_region_source_ref_and_keep_reserved_terminals(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        region = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                  "bounds": [0, 0, 220, 200], "access": {"source_ref": reference, "rows": [
                      {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT1",
                       "terminal": "PV02", "count": 16},
                      {"group_id": "N201", "mppt": "MPPT2", "terminal": "PV04", "count": 0,
                       "reserved": True},
                      {"group_id": "N201", "mppt": "MPPT3", "terminal": "PV05"},
                  ]}}
        table = read_region_access(drawing, region)
        self.assertEqual(table["unresolved"], [])
        wired, reserved, blank = table["rows"]
        self.assertEqual([row["source_ref"] for row in table["rows"]], [reference] * 3)
        self.assertNotIn("blank", wired)
        self.assertNotIn("reserved", wired)
        self.assertTrue(reserved["reserved"])
        self.assertNotIn("blank", reserved)
        self.assertTrue(blank["blank"])
        self.assertNotIn("reserved", blank)
        self.assertIsNone(reserved["string_id"])
        self.assertIsNone(blank["string_id"])
        self.assertEqual([row["count"] for row in table["rows"]], [16, 0, None])
        self.assertNotEqual(wired["row_id"], reserved["row_id"])
        self.assertEqual(reserved["row_id"], "P13-R1-N201-reserved-MPPT2-PV04")
        self.assertEqual(blank["row_id"], "P13-R1-N201-reserved-MPPT3-PV05")
        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": "N201ZC01", "group_id": "N201", "source_ref": {"page": 1}}]}
        apply_region_access(manifest, [table])
        label, = manifest["labels"]
        self.assertEqual((label["mppt"], label["mppt_status"], label["mppt_basis"]),
                         ("MPPT1", "confirmed", "access_table"))
        self.assertEqual(manifest["unresolved"], [])
        without_region_ref = {**region, "access": {"rows": [
            {"string_id": "N201 ZC01", "group_id": "N201", "mppt": "MPPT1", "terminal": "PV02"}]}}
        with self.assertRaisesRegex(ValueError, "access region"):
            read_region_access(drawing, without_region_ref)
        with self.assertRaisesRegex(ValueError, "blank or reserved row"):
            read_region_access(drawing, {**region, "access": {"source_ref": reference, "rows": [
                {"group_id": "N201", "mppt": "MPPT2", "terminal": "PV04", "count": 3}]}})

    def test_distinct_groups_resolve_their_own_row_on_a_shared_printed_id(self):
        rows = [access_row("N218 ZC01", group, 18, "MPPT1", "PV02") for group in ("N218", "N219", "N220")]
        labels = [access_label("N218ZC01", 18, group) for group in ("N218", "N219", "N220")]
        manifest = {"source": {}, "unresolved": [], "labels": labels, "routes": []}
        apply_region_access(manifest, [access_table(rows)])
        self.assertEqual({(label["string_id"], label["inverter_id"], label["inverter_status"])
                          for label in manifest["labels"]},
                         {("N218ZC01", "N218", "confirmed"), ("N218ZC01", "N219", "confirmed"),
                          ("N218ZC01", "N220", "confirmed")})
        self.assertFalse([item for item in manifest["unresolved"] if item["reason"] == "shared_access_row"])

    def test_equipment_zone_inferred_string_matches_its_inferred_access_row(self):
        rows = [
            access_row("3#NB01-01", "3#NB01", 17, "MPPT1", "PV01"),
            access_row("2#NB01-01", "2#NB01", 17, "MPPT1", "PV01"),
        ]
        label = access_label("2#NB01-01", None, "2#NB01", label_text="3#NB01-01")
        label.update(original_string_id="3#NB01-01", equipment_zone={"inferred_group_id": "2#NB01"})
        manifest = {"source": {}, "unresolved": [], "labels": [label], "routes": [
            {"string_id": "2#NB01-01", "ordered_module_ids": [f"m{i}" for i in range(17)]},
        ]}
        apply_region_access(manifest, [access_table(rows)])
        self.assertEqual((label["inverter_id"], label["mppt"], label["terminal"], label["expected_count"]),
                         ("2#NB01", "MPPT1", "PV01", 17))
        self.assertFalse(any(item["reason"] == "access_table_conflict" for item in manifest["unresolved"]))
        unmatched = [item for item in manifest["unresolved"] if item["reason"] == "access_row_unmatched"]
        self.assertEqual([item["string_id"] for item in unmatched], ["3#NB01-01"])

    def test_shared_printed_id_reports_the_group_candidates(self):
        rows = [access_row("A 01", "G1", 10, "MPPT1", "PV02"), access_row("A 01", "G2", 10, "MPPT2", "PV04")]
        manifest = {"source": {}, "unresolved": [], "routes": [],
                    "labels": [access_label("A01", 10), access_label("A01", 10)]}
        apply_region_access(manifest, [access_table(rows)])
        shared, = [item for item in manifest["unresolved"] if item["reason"] == "shared_access_row"]
        self.assertEqual(shared["candidate_group_ids"], ["G1", "G2"])
        self.assertEqual(shared["group_ids"], ["G1", "G2"])
        for label in manifest["labels"]:
            self.assertEqual((label["inverter_status"], label["mppt_status"]), ("unresolved", "unresolved"))

    def test_compact_columns_unpack_to_the_original_dict_rows(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        base = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                "bounds": [0, 0, 220, 200]}
        columns = ["seq", "location", "group_id", "inverter_capacity_kw", "mppt", "terminal", "string_id", "count"]
        compact = read_region_access(drawing, {**base, "access": {
            "source_ref": reference, "columns": columns,
            "rows": [["1", "11号楼", "N201", "36", "MPPT1", "PV01", None, "0"],
                     ["2", "11号楼", "N201", "36", "MPPT1", "PV02", "N201 ZC01", "16"],
                     ["3", "11号楼", "N201", "36", "MPPT2", "PV04", "N201 ZC02", 16]]}})
        expanded = read_region_access(drawing, {**base, "access": {
            "source_ref": reference, "rows": [
                {"seq": "1", "location": "11号楼", "group_id": "N201", "inverter_capacity_kw": "36",
                 "mppt": "MPPT1", "terminal": "PV01", "count": "0"},
                {"seq": "2", "location": "11号楼", "group_id": "N201", "inverter_capacity_kw": "36",
                 "mppt": "MPPT1", "terminal": "PV02", "string_id": "N201 ZC01", "count": "16"},
                {"seq": "3", "location": "11号楼", "group_id": "N201", "inverter_capacity_kw": "36",
                 "mppt": "MPPT2", "terminal": "PV04", "string_id": "N201 ZC02", "count": 16}]}})
        self.assertEqual(compact, expanded)
        self.assertEqual([row["count"] for row in compact["rows"]], [0, 16, 16])
        self.assertEqual([row.get("blank") for row in compact["rows"]], [True, None, None])
        self.assertEqual([row.get("reserved") for row in compact["rows"]], [None, None, None])
        self.assertEqual([(row["seq"], row["location"], row["inverter_capacity_kw"])
                          for row in compact["rows"]],
                         [("1", "11号楼", "36"), ("2", "11号楼", "36"), ("3", "11号楼", "36")])

    def test_explicit_count_rejects_non_decimal_forms(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        region = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                  "bounds": [0, 0, 220, 200]}
        for count in ("+16", "-1", "1.0", "1e2", "十六", True, 16.0, -1):
            with self.subTest(count=count), self.assertRaisesRegex(ValueError, "positive integer"):
                read_region_access(drawing, {**region, "access": {
                    "source_ref": reference, "rows": [
                        {"group_id": "N201", "mppt": "MPPT1", "terminal": "PV02",
                         "string_id": "N201 ZC01", "count": count}]}})

    def test_description_columns_do_not_affect_cross_region_matching_or_spares(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        columns = ["seq", "location", "group_id", "inverter_capacity_kw",
                   "mppt", "terminal", "string_id", "count"]
        tables = []
        for region_id, seq, location, capacity in (
                ("P13-L", "1", "A楼", "20"), ("P13-R", "101", "B楼", "25")):
            tables.append(read_region_access(drawing, {
                "source_id": "main", "unit_id": "P13", "region_id": region_id, "page": 1,
                "bounds": [0, 0, 220, 200], "access": {
                    "source_ref": reference, "columns": columns,
                    "rows": [[seq, location, "Q1", capacity, "MPPT1", "PV01", None, "0"],
                             [seq, location, "Q1", capacity, "MPPT1", "PV02", "Q1-01", "16"]]}}))
        manifest = {"source": {}, "unresolved": [], "routes": [], "labels": [
            {"string_id": "Q1-01", "group_id": "Q1", "expected_count": 16}]}
        apply_region_access(manifest, tables)
        label, = manifest["labels"]
        self.assertEqual((label["mppt"], label["mppt_status"], label["terminal"]),
                         ("MPPT1", "confirmed", "PV02"))
        self.assertEqual(manifest["unresolved"], [])
        self.assertEqual([(row["region_id"], row["seq"], row["location"], row["inverter_capacity_kw"],
                           row.get("blank"), row.get("reserved")) for row in manifest["access_rows"]],
                         [("P13-L", "1", "A楼", "20", True, None), ("P13-L", "1", "A楼", "20", None, None),
                          ("P13-R", "101", "B楼", "25", True, None), ("P13-R", "101", "B楼", "25", None, None)])

    def test_compact_columns_reject_repeats_wrong_length_and_missing_fields(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        region = {"source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
                  "bounds": [0, 0, 220, 200]}
        cases = [
            ("repeats", {"columns": ["group_id", "mppt", "terminal", "mppt"],
                         "rows": [["G", "MPPT1", "PV02", "MPPT2"]]}),
            ("needs 3 values", {"columns": ["group_id", "mppt", "terminal"],
                                "rows": [["G", "MPPT1"]]}),
            ("needs the required fields", {"columns": ["group_id", "terminal"],
                                           "rows": [["G", "PV02"]]}),
            ("must be an object", {"rows": [["G", "MPPT1", "PV02", "X", 1]]}),
            ("Unsupported access.columns", {"columns": ["group_id", "mppt", "terminal", "colour"],
                                            "rows": [["G", "MPPT1", "PV02", "red"]]}),
        ]
        for message, access in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                read_region_access(drawing, {**region, "access": {"source_ref": reference, **access}})

    def test_compact_columns_keep_spares_and_two_strings_on_one_mppt(self):
        drawing = self.root / "book.pdf"
        with pymupdf.open() as document:
            document.new_page(width=220, height=200)
            document.save(drawing)
        reference = {"source_id": "main", "unit_id": "P13", "page": 1,
                     "coordinate_frame": "pdf_display_pt", "bbox": [5, 5, 180, 120]}
        table = read_region_access(drawing, {
            "source_id": "main", "unit_id": "P13", "region_id": "P13-R1", "page": 1,
            "bounds": [0, 0, 220, 200], "access": {
                "source_ref": reference,
                "columns": ["group_id", "mppt", "terminal", "string_id", "count"],
                "rows": [["Q1", "MPPT1", "PV01", None, 0], ["Q1", "MPPT1", "PV02", "Q1-01", 16],
                         ["Q1", "MPPT2", "PV03", None, 0], ["Q1", "MPPT2", "PV04", "Q1-02", 16]]}})
        self.assertEqual([row["row_id"] for row in table["rows"]],
                         ["P13-R1-Q1-reserved-MPPT1-PV01", "P13-R1-Q1-Q1-01",
                          "P13-R1-Q1-reserved-MPPT2-PV03", "P13-R1-Q1-Q1-02"])
        self.assertEqual([row.get("blank") for row in table["rows"]], [True, None, True, None])
        self.assertEqual([row.get("reserved") for row in table["rows"]], [None, None, None, None])
        manifest = {"source": {}, "unresolved": [], "routes": [], "labels": [
            {"string_id": "Q1-01", "group_id": "Q1"}, {"string_id": "Q1-02", "group_id": "Q1"}]}
        apply_region_access(manifest, [table])
        confirmed = {label["string_id"]: (label["mppt"], label["terminal"]) for label in manifest["labels"]}
        self.assertEqual(confirmed, {"Q1-01": ("MPPT1", "PV02"), "Q1-02": ("MPPT2", "PV04")})
        self.assertEqual([row["string_id"] for row in manifest["access_rows"]],
                         [None, "Q1-01", None, "Q1-02"])
        self.assertEqual(manifest["unresolved"], [])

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
        from pv_topology.topology.compile import compile_manifest

        table = read_region_access(access_table_dxf(self.root / "main.dxf"), self.region(None))
        manifest = {"source": {}, "labels": [{"string_id": "INV1-01", "group_id": "INV1",
                    "source_ref": {"page": 1}, "electrical_assignment": {"status": "confirmed", "mppt": "MPPT9"}}]}
        apply_region_access(manifest, [table])
        issue, = manifest["unresolved"]
        self.assertEqual((issue["drawing_value"], issue["candidate_mppts"]), ("MPPT9", ["MPPT1"]))
        row, = compile_manifest(manifest)["connection_observations"]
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

    def test_blank_sequence_rows_have_unique_ids_and_do_not_create_topology(self):
        drawing = sequence_access_table_dxf(self.root / "sequence.dxf")
        table = read_region_access(drawing, self.region(drawing, bounds=[-5, -5, 110, 60]))
        manifest = {"source": {}, "unresolved": [], "routes": [], "labels": [
            {"string_id": "INV1-01", "group_id": "INV1"},
            {"string_id": "INV1-02", "group_id": "INV1"},
        ]}
        apply_region_access(manifest, [table])
        rows = manifest["access_rows"]
        self.assertEqual(len({row["row_id"] for row in rows}), 4)
        self.assertEqual([row["seq"] for row in rows], [1, 2, 3, 4])
        self.assertEqual([row["mppt"] for row in rows[:2]], ["MPPT1", "MPPT2"])
        self.assertEqual([r["mppt_source_ref"]["bbox"] for r in rows],
                         [[0, 30, 100, 40], [0, 20, 100, 30], [0, 0, 100, 20], [0, 0, 100, 20]])
        self.assertEqual(rows[-1]["source_ref"]["bbox"], [0, 0, 100, 10])
        self.assertEqual(rows[0]["block_source_ref"]["bbox"], [0, 0, 100, 57.5])
        self.assertEqual([entry["source_ref"]["bbox"] for entry in table["mppt_inventory"]],
                         [row["mppt_source_ref"]["bbox"] for row in rows[:3]])
        for row in rows[2:]:
            self.assertEqual(row["row_id"], f"L2-R1-INV1-reserved-seq-{row['seq']}")
            self.assertNotEqual(row["row_id"], "")
            self.assertTrue(row["blank"])
            self.assertNotIn("reserved", row)
            self.assertEqual(row["blank_note"], BLANK_ROW_NOTE)
            self.assertIn("unknown", row["blank_note"])
            self.assertIsNone(row["string_id"])
            self.assertEqual(row["mppt"], "MPPT3")
            self.assertEqual((row["mppt_status"], row["mppt_basis"]), ("confirmed", "single_mppt_text"))
            self.assertTrue(row["sequence_source_ref"]["entity_handles"])
            self.assertTrue(row["row_source_ref"]["entity_handles"])
            self.assertIsNone(row["terminal"])
            self.assertIsNone(row["count"])
        inventory = manifest["source"]["mppt_inventory"]
        self.assertEqual(len(inventory), 3)
        self.assertEqual({(entry["inverter_id"], entry["mppt"]) for entry in inventory},
                         {("INV-7", "MPPT1"), ("INV-7", "MPPT2"), ("INV-7", "MPPT3")})
        group, = manifest["source"]["inverter_groups"]
        self.assertEqual((group["group_id"], group["inverter_id"]), ("INV1", "INV-7"))
        self.assertTrue(group["source_ref"]["entity_handles"])
        self.assertEqual([(label["inverter_id"], label["inverter_status"], label["inverter_basis"])
                          for label in manifest["labels"]],
                         [("INV-7", "confirmed", "access_table")] * 2)
        self.assertEqual(manifest["routes"], [])
        self.assertFalse(any(item.get("reason") == "access_row_unmatched"
                             and item.get("string_id") is None for item in manifest["unresolved"]))

    def test_blank_sequence_rows_keep_the_legacy_row_id_for_old_corrections(self):
        drawing = sequence_access_table_dxf(self.root / "sequence.dxf")
        table = read_region_access(drawing, self.region(drawing, bounds=[-5, -5, 110, 60]))
        blank = next(row for row in table["rows"] if row.get("blank") and row["seq"] == 3)
        change = {"type": "access_row", "region_id": "L2-R1", "row_id": blank["row_id"],
                  "mppt": "MPPT4", "basis": "Re-read the empty row against the grid."}
        self.assertEqual(correct_rows([table], [change]), [])
        corrected = next(row for row in table["rows"] if row["row_id"] == blank["row_id"])
        self.assertEqual((corrected["row_id"], corrected["blank"], corrected["mppt"]),
                         (blank["row_id"], True, "MPPT4"))
        self.assertEqual(corrected["original"]["mppt"], "MPPT3")

    def test_cross_group_same_string_uses_the_unique_printed_group(self):
        rows = [
            access_row("N218 ZC01", "N218", 18, "MPPT1", "PV02"),
            access_row("N218 ZC01", "N219", 19, "MPPT2", "PV04"),
            access_row("N218 ZC01", "N220", 19, "MPPT3", "PV06"),
        ]
        manifest = {"source": {}, "unresolved": [], "labels": [access_label("N218ZC01", 18)], "routes": []}
        apply_region_access(manifest, [access_table(rows)])
        label, = manifest["labels"]
        self.assertEqual((label["inverter_id"], label["inverter_status"]), ("N218", "confirmed"))
        self.assertEqual((label["mppt"], label["mppt_status"], label["mppt_basis"]),
                         ("MPPT1", "confirmed", "access_table"))
        self.assertEqual((label["terminal"], label["terminal_status"]), ("PV02", "confirmed"))
        self.assertEqual(label["expected_count"], 18)
        self.assertFalse(any(item["reason"] == "access_table_conflict" for item in manifest["unresolved"]))
        unmatched = [item for item in manifest["unresolved"] if item["reason"] == "access_row_unmatched"]
        self.assertEqual({item["row_id"] for item in unmatched},
                         {"T-R1-N219-N218 ZC01", "T-R1-N220-N218 ZC01"})
        self.assertEqual({item["group_id"] for item in unmatched}, {"N219", "N220"})

    def test_same_group_conflicts_keep_legacy_shape_and_ids(self):
        mppt_refs = [
            {"file": "/root/pv_extract/pdf/20250413惠州胜宝直流组串.pdf", "source_id": "main",
             "region_id": "P2-R1", "page": 2,
             "bbox": [186.1230010986328, 399.9665832519531, 196.70701599121094, 404.1665954589844],
             "coordinate_frame": "pdf_display_pt", "unit_id": "P2"},
            {"file": "/root/pv_extract/pdf/20250413惠州胜宝直流组串.pdf", "source_id": "main",
             "region_id": "P2-R1", "page": 2,
             "bbox": [235.43099975585938, 399.9665832519531, 246.0150146484375, 404.1665954589844],
             "coordinate_frame": "pdf_display_pt", "unit_id": "P2"},
        ]
        terminal_refs = [
            {"file": "/root/pv_extract/pdf/20250413惠州胜宝直流组串.pdf", "source_id": "main",
             "region_id": "P2-R1", "page": 2,
             "bbox": [178.0800018310547, 405.7205810546875, 180.1800079345703, 409.92059326171875],
             "coordinate_frame": "pdf_display_pt", "unit_id": "P2"},
            {"file": "/root/pv_extract/pdf/20250413惠州胜宝直流组串.pdf", "source_id": "main",
             "region_id": "P2-R1", "page": 2,
             "bbox": [227.40899658203125, 405.7205810546875, 229.50900268554688, 409.92059326171875],
             "coordinate_frame": "pdf_display_pt", "unit_id": "P2"},
        ]
        rows = [
            access_row("NB07-03", "NB07", 16, "MPPT2", "3"),
            access_row("NB07-03", "NB07", 16, "MPPT3", "5"),
        ]
        for row, mppt_ref, terminal_ref in zip(rows, mppt_refs, terminal_refs, strict=True):
            row.update(source_ref=mppt_ref, mppt_source_ref=mppt_ref, terminal_source_ref=terminal_ref)
        manifest = {"source": {}, "unresolved": [], "routes": [],
                    "labels": [access_label("NB07-03", 16, "NB07")]}
        apply_region_access(manifest, [access_table(rows)])

        conflicts = [item for item in manifest["unresolved"] if item["reason"] == "access_table_conflict"]
        self.assertEqual(len(conflicts), 2)
        for issue in conflicts:
            self.assertFalse({"region_id", "group_ids", "rows"} & set(issue))
        reviewed = review_issues(manifest["unresolved"], [], {})["issues"]
        self.assertEqual({item["issue_id"] for item in reviewed},
                         {"P2-R1-f4080816c66a086b", "P2-R1-ce975a43a6cd6fcc"})

    def test_same_group_count_conflicts_keep_legacy_shape_and_ids(self):
        cases = [
            ("NB01-01", 13, [127.68000030517578, 75.97858428955078,
                             131.9010009765625, 80.17858123779297], "P2-R1-1cb2d54a9482b2fd"),
            ("NB01-02", 15, [152.39700317382812, 75.97858428955078,
                             156.61801147460938, 80.17858123779297], "P2-R1-bcc48132f655b87d"),
        ]
        for string_id, traced, bounds, expected_id in cases:
            with self.subTest(string_id=string_id):
                reference = {"file": "/root/pv_extract/pdf/20250413惠州胜宝直流组串.pdf", "source_id": "main",
                             "region_id": "P2-R1", "page": 2, "bbox": bounds,
                             "coordinate_frame": "pdf_display_pt", "unit_id": "P2"}
                row = access_row(string_id, "NB01", 14, "MPPT1", "PV02")
                row.update(source_ref=reference, count_source_ref=reference)
                manifest = {"source": {}, "unresolved": [], "labels": [
                    access_label(string_id, None, "NB01", label_text=string_id)], "routes": [
                    {"string_id": string_id, "ordered_module_ids": ["m"] * traced}]}
                apply_region_access(manifest, [access_table([row])])
                issue, = [item for item in manifest["unresolved"]
                          if item["reason"] == "access_table_count_conflict"]
                self.assertFalse({"region_id", "group_ids", "rows"} & set(issue))
                reviewed = review_issues([issue], [], {})["issues"]
                self.assertEqual([item["issue_id"] for item in reviewed], [expected_id])

    def test_unique_unmatched_row_keeps_legacy_issue_shape_and_id(self):
        reference = {
            "source_id": "main", "unit_id": "L1", "region_id": "access-2nb03", "layout": "Model",
            "coordinate_frame": "drawing_xy",
            "bbox": [1098436.5, -1708051.9, 1138589.2, -1662682.7],
            "layer": "01", "entity_handles": ["97E7A", "97F0F"],
        }
        manifest = {"source": {}, "unresolved": [], "labels": []}
        apply_region_access(manifest, [access_table(
            [{"string_id": "2NB03-15", "group_id": None, "source_ref": reference}],
            region_id="access-2nb03")])
        issue, = manifest["unresolved"]
        self.assertEqual(set(issue), {"description", "reason", "string_id", "source_ref"})
        reviewed = review_issues([issue], [], {})["issues"]
        self.assertEqual([item["issue_id"] for item in reviewed], ["access-2nb03-9e35592f29e1ff55"])

    def test_explicit_label_group_wins_over_other_printed_groups(self):
        rows = [
            access_row("A10 01", "A1", 10, "MPPT1", "PV02"),
            access_row("A10 01", "A10", 10, "MPPT2", "PV04"),
        ]
        manifest = {"source": {}, "unresolved": [], "labels": [access_label("A10 01", 10, "A1")], "routes": []}
        apply_region_access(manifest, [access_table(rows)])
        label, = manifest["labels"]
        self.assertEqual((label["inverter_id"], label["inverter_status"]), ("A1", "confirmed"))
        unmatched = [item for item in manifest["unresolved"] if item["reason"] == "access_row_unmatched"]
        self.assertEqual([item["row_id"] for item in unmatched], ["T-R1-A10-A10 01"])

    def test_similar_prefix_without_an_independent_group_word_keeps_the_conflict(self):
        for string_id, groups in (("A10-01", ("A1", "A10")), ("AB01", ("A", "AB"))):
            with self.subTest(string_id=string_id):
                rows = [
                    access_row(string_id, groups[0], 10, "MPPT1", "PV02"),
                    access_row(string_id, groups[1], 10, "MPPT2", "PV04"),
                ]
                manifest = {"source": {}, "unresolved": [], "labels": [access_label(string_id, 10)], "routes": []}
                apply_region_access(manifest, [access_table(rows)])
                label, = manifest["labels"]
                self.assertEqual((label["inverter_id"], label["inverter_status"]), (None, "unresolved"))
                issues = [item for item in manifest["unresolved"] if item["reason"] == "access_table_conflict"]
                self.assertTrue(issues)
                for issue in issues:
                    self.assertEqual(issue["group_ids"], sorted(groups))
                    self.assertEqual([row["row_id"] for row in issue["rows"]],
                                     [f"T-R1-{group}-{string_id}" for group in sorted(groups)])

    def test_unprovable_group_does_not_swallow_the_unmatched_rows(self):
        rows = [
            access_row("X 01", "G1", 10, "MPPT1", "PV02"),
            access_row("X 01", "G2", 10, "MPPT2", "PV04"),
        ]
        manifest = {"source": {}, "unresolved": [], "labels": [access_label("X01", 10)], "routes": []}
        apply_region_access(manifest, [access_table(rows)])
        label, = manifest["labels"]
        self.assertEqual((label["inverter_id"], label["inverter_status"]), (None, "unresolved"))
        issues = [item for item in manifest["unresolved"] if item["reason"] == "access_table_conflict"]
        self.assertTrue(issues)
        for issue in issues:
            self.assertEqual(issue["group_ids"], ["G1", "G2"])
            self.assertEqual([item["row_id"] for item in issue["rows"]],
                             ["T-R1-G1-X 01", "T-R1-G2-X 01"])

    def test_unknown_group_row_is_not_used_when_an_explicit_group_exists(self):
        rows = [
            access_row("X 01", "G1", 10, "MPPT1", "PV02"),
            access_row("X 01", None, 10, "MPPT2", "PV04"),
        ]
        manifest = {"source": {}, "unresolved": [], "labels": [access_label("X01", 10, "G1")], "routes": []}
        apply_region_access(manifest, [access_table(rows)])
        label, = manifest["labels"]
        self.assertEqual((label["inverter_id"], label["inverter_status"]), ("G1", "confirmed"))
        unmatched = [item for item in manifest["unresolved"] if item["reason"] == "access_row_unmatched"]
        self.assertEqual([item["row_id"] for item in unmatched], ["T-R1-?-X 01"])
        self.assertIsNone(unmatched[0]["group_id"])

    def test_unknown_group_row_is_separated_by_a_unique_printed_group(self):
        rows = [
            access_row("N218 ZC01", "N218", 18, "MPPT1", "PV02"),
            access_row("N218 ZC01", None, 18, "MPPT2", "PV04"),
        ]
        manifest = {"source": {}, "unresolved": [], "labels": [access_label("N218ZC01", 18)], "routes": []}
        apply_region_access(manifest, [access_table(rows)])
        label, = manifest["labels"]
        self.assertEqual((label["inverter_id"], label["inverter_status"]), ("N218", "confirmed"))
        unmatched = [item for item in manifest["unresolved"] if item["reason"] == "access_row_unmatched"]
        self.assertEqual([item["row_id"] for item in unmatched], ["T-R1-?-N218 ZC01"])
        self.assertIsNone(unmatched[0]["group_id"])

    def test_group_narrowing_is_order_independent(self):
        rows = [
            access_row("N218 ZC01", "N218", 18, "MPPT1", "PV02"),
            access_row("N218 ZC01", "N219", 19, "MPPT2", "PV04"),
            access_row("N218 ZC01", "N220", 19, "MPPT3", "PV06"),
        ]
        outcomes = []
        for order in ((0, 1, 2), (2, 1, 0), (1, 2, 0)):
            manifest = {"source": {}, "unresolved": [], "labels": [access_label("N218ZC01", 18)], "routes": []}
            apply_region_access(manifest, [access_table([rows[index] for index in order])])
            label, = manifest["labels"]
            unmatched = sorted(item["row_id"] for item in manifest["unresolved"]
                               if item["reason"] == "access_row_unmatched")
            outcomes.append((label["inverter_id"], label["mppt"], label["terminal"],
                             label["expected_count"], unmatched))
        self.assertEqual(outcomes[1:], outcomes[:1] * 2)

    def test_twelve_string_p14_pattern_splits_n218_from_repeated_rows(self):
        rows = []
        labels = []
        for group, count in (("N218", 18), ("N219", 19), ("N220", 19)):
            for index, mppt in enumerate(("MPPT1", "MPPT2", "MPPT3", "MPPT4"), 1):
                rows.append(access_row(f"N218 ZC0{index}", group, count, mppt, f"PV{index * 2:02d}"))
        for index in range(1, 5):
            labels.append(access_label(f"N218ZC0{index}", 18))
            labels.append(access_label(f"N219ZC0{index}", 19))
            labels.append(access_label(f"N220ZC0{index}", 19))
        manifest = {"source": {}, "unresolved": [], "labels": labels, "routes": []}
        apply_region_access(manifest, [access_table(rows)])
        by_id = {label["string_id"]: label for label in manifest["labels"]}
        for index in range(1, 5):
            label = by_id[f"N218ZC0{index}"]
            self.assertEqual((label["inverter_id"], label["inverter_status"]), ("N218", "confirmed"))
            self.assertEqual((label["mppt"], label["mppt_status"]), (f"MPPT{index}", "confirmed"))
            self.assertEqual(label["expected_count"], 18)
            for group in ("N219", "N220"):
                other = by_id[f"{group}ZC0{index}"]
                self.assertIsNone(other.get("inverter_id"))
                self.assertIsNone(other.get("mppt"))
                self.assertIsNone(other.get("terminal"))
        unmatched = [item for item in manifest["unresolved"] if item["reason"] == "access_row_unmatched"]
        self.assertEqual(len(unmatched), 8)
        self.assertEqual({item["group_id"] for item in unmatched}, {"N219", "N220"})
        for item in unmatched:
            self.assertEqual(item["region_id"], "T-R1")
            self.assertTrue(item["row_id"].startswith(f"T-R1-{item['group_id']}-"))
            self.assertEqual(item["source_ref"]["source_id"], "main")
        reviewed = review_issues(manifest["unresolved"], [], {})["issues"]
        reviewed_unmatched = [item for item in reviewed if item["reason"] == "access_row_unmatched"]
        self.assertEqual(len(reviewed_unmatched), 8)
        self.assertEqual(len({item["issue_id"] for item in reviewed_unmatched}), 8)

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
