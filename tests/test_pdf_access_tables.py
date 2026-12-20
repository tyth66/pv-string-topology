"""Verify the access-table reader distinguishes raster regions from native tables."""
import tempfile
import unittest
from pathlib import Path

import pymupdf

from pv_topology.extract.access.pdf_tables import (access_rows, explicit_access_rows, native_access_search,
                               parse_access_page, raster_region_fraction, read_page_access, region_spec)
from pv_topology.extract.region_extraction import extract_region


def write_raster_pdf(path):
    """Page whose whole area is one embedded image and holds no native text."""
    document = pymupdf.open()
    page = document.new_page(width=200, height=300)
    pixmap = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 64, 96))
    pixmap.set_rect(pixmap.irect, (255, 255, 255))
    page.insert_image(pymupdf.Rect(10, 10, 190, 290), pixmap=pixmap)
    document.save(path)
    document.close()


def write_text_pdf(path):
    """Page with native text but no access-table title and no image."""
    document = pymupdf.open()
    page = document.new_page(width=200, height=300)
    page.insert_text((20, 40), "其它说明", fontsize=10, fontname="china-s")
    document.save(path)
    document.close()


def native_table_page():
    words = [
        ("直流配置表", 5, 5), ("UNIT4", 12, 10),
        ("MPPT编号", 5, 20), ("MPPT端子编号", 5, 30), ("组串编号", 5, 40), ("组串块数", 5, 50),
        ("MPPT7", 55, 20), ("2", 55, 30), ("11", 55, 40), ("12", 55, 50),
    ]
    return {
        "page": 2, "display_bbox_pt": [0, 0, 100, 100],
        "words": [{"text": value, "bbox_pt": [x, y, x + 2, y + 2]} for value, x, y in words],
        "paths": [{"fill": (0, 0, 0), "items": [["re", [x, 19, x + .2, 23], 1]]} for x in (48, 62)],
    }


class RasterAccessRegionTest(unittest.TestCase):
    def test_raster_region_reports_source_type_not_a_missing_title(self):
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "raster.pdf"
            write_raster_pdf(drawing)
            spec = region_spec({"page": 1, "bounds": [0, 0, 200, 300],
                                "access": {"row_tolerance_pt": 2, "column_tolerance_pt": 2}})
            table = read_page_access(drawing, spec, "main", "P1-L", [0, 0, 200, 300])
        self.assertEqual(table["rows"], [])
        self.assertEqual([issue["reason"] for issue in table["unresolved"]], ["pdf_access_raster_region"])
        note, = table["unresolved"]
        self.assertGreaterEqual(note["raster_fraction"], 0.5)
        self.assertIn("embedded image", note["description"])
        self.assertNotIn("matches no word", note["description"])
        self.assertEqual(note["source_ref"]["page"], 1)

    def test_native_text_region_keeps_the_missing_title_message(self):
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "text.pdf"
            write_text_pdf(drawing)
            spec = region_spec({"page": 1, "bounds": [0, 0, 200, 300],
                                "access": {"row_tolerance_pt": 2, "column_tolerance_pt": 2}})
            table = read_page_access(drawing, spec, "main", "P1-L", [0, 0, 200, 300])
        self.assertEqual([issue.get("reason") for issue in table["unresolved"]], [None, None])
        self.assertIn("matches no word", table["unresolved"][0]["description"])

    def test_raster_region_fraction_clips_to_the_region(self):
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "raster.pdf"
            write_raster_pdf(drawing)
            with pymupdf.open(drawing) as document:
                page = document[0]
                full = raster_region_fraction(page, [0, 0, 200, 300])
                corner = raster_region_fraction(page, [0, 0, 10, 10])
        self.assertGreater(full, corner)
        self.assertEqual(corner, 0.0)
        self.assertLessEqual(full, 1.0)


class AccessPageRasterFlagTest(unittest.TestCase):
    def test_raster_note_is_suppressed_when_rows_parse(self):
        parsed = parse_access_page(native_table_page(), [40, 80], 0.5, 0.5, r"UNIT[0-9]+", "直流配置表",
                                   raster=0.9)
        self.assertEqual(parsed["unresolved"], [])
        self.assertEqual(len(parsed["rows"]), 1)

    def test_raster_note_replaces_the_title_message(self):
        parsed = parse_access_page(native_table_page(), [40, 80], 0.5, 0.5, r"UNIT[0-9]+", "未出现标题",
                                   raster=0.9)
        self.assertEqual([issue.get("reason") for issue in parsed["unresolved"]], ["pdf_access_raster_region"])

    def test_default_flag_keeps_the_title_message(self):
        parsed = parse_access_page(native_table_page(), [40, 80], 0.5, 0.5, r"UNIT[0-9]+", "未出现标题")
        self.assertEqual([issue.get("reason") for issue in parsed["unresolved"]], [None, None])
        self.assertIn("matches no word", parsed["unresolved"][0]["description"])


class GenericAccessSemanticsTest(unittest.TestCase):
    def test_native_search_uses_table_structure_when_title_and_headers_are_english(self):
        words = [
            ("Direct", 5, 5), ("input", 20, 5), ("registry", 35, 5),
            ("Inverter", 5, 20), ("INV-01", 5, 25),
            ("MPPT", 5, 40), ("Terminal", 5, 50), ("String", 5, 60), ("Modules", 5, 70),
            ("MPPT1", 55, 40), ("1", 55, 50), ("INV-01-01", 55, 60), ("14", 55, 70),
        ]
        page = {
            "page": 2, "display_bbox_pt": [0, 0, 100, 100],
            "words": [{"text": value, "bbox_pt": [x, y, x + 2, y + 2]} for value, x, y in words],
            "paths": [{"fill": (0, 0, 0), "bbox_pt": [x, 39, x + .2, 73],
                       "items": [["re", [x, 39, x + .2, 73], 1]]}
                      for x in (48, 62)],
        }
        found = native_access_search(page, [0, 0, 100, 100])
        self.assertFalse(found["title_found"])
        self.assertEqual(found["rows"][0]["string_id"], "INV-01-01")
        self.assertEqual(found["rows"][0]["group_id"], "INV-01")
        self.assertEqual(found["rows"][0]["mppt"], "MPPT1")
        self.assertEqual(found["rows"][0]["terminal"], "1")
        self.assertEqual(found["rows"][0]["count"], 14)


class AccessRegionDiagnosticTest(unittest.TestCase):
    def test_extract_region_surfaces_the_bitmap_diagnostic(self):
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "raster.pdf"
            write_raster_pdf(drawing)
            region = {"region_id": "P1-L", "unit_id": "P1", "source_id": "main", "role": "access",
                      "page": 1, "bounds": [0, 0, 200, 300],
                      "access": {"row_tolerance_pt": 2, "column_tolerance_pt": 2}}
            result = extract_region(Path(directory), drawing, region, {}, "digest")
        self.assertEqual(result["status"], "needs_correction")
        self.assertIn("embedded image", result["error"])
        self.assertNotIn("Access table parsed no rows", result["error"])


class ExplicitAccessSourceRefTest(unittest.TestCase):
    def region(self, source_ref, row_ref=None):
        columns = ["group_id", "mppt", "terminal", "string_id", "count"]
        row = ["Q1", "MPPT1", "PV01", "Q1-01", 16]
        if row_ref is not None:
            columns.append("source_ref")
            row.append(row_ref)
        return {
            "page": 2, "unit_id": "P2", "source_id": "main", "bounds": [20, 10, 120, 80],
            "access": {"source_ref": source_ref, "columns": columns, "rows": [row]},
        }

    def test_table_source_ref_may_cover_or_sit_inside_region_but_row_refs_stay_inside(self):
        full = {"source_id": "main", "unit_id": "P2", "page": 2,
                "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 200, 300]}
        large = {**full, "bbox": [10, 5, 130, 85]}
        inside = {**full, "bbox": [30, 15, 110, 75]}
        for source_ref in (full, large):
            table = explicit_access_rows(self.region(source_ref))
            self.assertEqual(table["rows"][0]["source_ref"], source_ref)
        table = explicit_access_rows(self.region(inside))
        self.assertEqual(table["rows"][0]["source_ref"], inside)
        table = explicit_access_rows(self.region(full, row_ref=inside))
        self.assertEqual(table["rows"][0]["source_ref"], inside)
        with self.assertRaisesRegex(ValueError, r"source_ref\.bbox must stay inside"):
            explicit_access_rows(self.region(full, row_ref=full))

    def test_table_source_ref_rejects_partial_or_wrong_page_and_coordinate(self):
        full = {"source_id": "main", "unit_id": "P2", "page": 2,
                "coordinate_frame": "pdf_display_pt", "bbox": [0, 0, 200, 300]}
        for bbox in ([90, 10, 150, 80], [130, 10, 150, 80]):
            with self.subTest(bbox=bbox), self.assertRaisesRegex(
                    ValueError, r"inside the access region bounds or fully cover"):
                explicit_access_rows(self.region({**full, "bbox": bbox}))
        with self.assertRaisesRegex(ValueError, r"page must equal"):
            explicit_access_rows(self.region({**full, "page": 3}))
        with self.assertRaisesRegex(ValueError, r"coordinate_frame must be 'pdf_display_pt'"):
            explicit_access_rows(self.region({**full, "coordinate_frame": "drawing_xy"}))
        with self.assertRaisesRegex(ValueError, r"source_id must match"):
            explicit_access_rows(self.region({**full, "source_id": "ref1"}))


class ExplicitAccessRowSemanticsTest(unittest.TestCase):
    def region(self, rows):
        reference = {"source_id": "main", "unit_id": "P2", "page": 2,
                     "coordinate_frame": "pdf_display_pt", "bbox": [20, 10, 120, 80]}
        return {"page": 2, "unit_id": "P2", "source_id": "main", "bounds": [20, 10, 120, 80],
                "access": {"source_ref": reference, "rows": rows}}

    def test_unmarked_empty_rows_are_blank_and_counts_stay_distinct(self):
        table = explicit_access_rows(self.region([
            {"group_id": "Q1", "mppt": "MPPT1", "terminal": "PV01", "count": 0},
            {"group_id": "Q1", "mppt": "MPPT1", "terminal": "PV02", "count": None},
            {"group_id": "Q1", "mppt": "MPPT1", "terminal": "PV03"},
            {"group_id": "Q1", "mppt": "MPPT2", "terminal": "PV04", "count": 0, "blank": True},
            {"group_id": "Q1", "mppt": "MPPT2", "terminal": "PV05", "count": 0, "reserved": True},
        ]))
        rows = table["rows"]
        self.assertEqual([row.get("blank") for row in rows], [True, True, True, True, None])
        self.assertEqual([row.get("reserved") for row in rows], [None, None, None, None, True])
        self.assertEqual([row["count"] for row in rows], [0, None, None, 0, 0])
        entries = access_rows(table, "main", "P2-R1")
        self.assertEqual([row.get("blank") for row in entries], [True, True, True, True, None])
        self.assertEqual([row.get("reserved") for row in entries], [None, None, None, None, True])
        self.assertEqual([row["count"] for row in entries], [0, None, None, 0, 0])

    def test_empty_row_flags_and_counts_reject_contradictions(self):
        cases = (
            ({"string_id": "Q1-01", "blank": True}, "cannot also set blank=true"),
            ({"string_id": "Q1-01", "reserved": True}, "cannot also set reserved=true"),
            ({"blank": True, "reserved": True}, "cannot be both blank and reserved"),
            ({"blank": False}, "cannot set blank=false"),
            ({"count": 16}, "blank or reserved row counts zero"),
            ({"blank": "true"}, "blank must be a boolean"),
            ({"reserved": 1}, "reserved must be a boolean"),
            ({"string_id": 1}, "string_id must be a string"),
        )
        for extra, message in cases:
            row = {"group_id": "Q1", "mppt": "MPPT1", "terminal": "PV01", **extra}
            with self.subTest(extra=extra), self.assertRaisesRegex(ValueError, message):
                explicit_access_rows(self.region([row]))


if __name__ == "__main__":
    unittest.main()
