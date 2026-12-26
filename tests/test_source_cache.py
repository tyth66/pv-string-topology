"""Verify cached PDF page records and source digests invalidate on file changes."""

import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ezdxf
import ezdxf.recover
import pymupdf

import pv_topology.extract.sources as inspect_source
def write_pdf(path: Path, text: str) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=100, height=60)
        page.insert_text((10, 20), text, fontsize=8)
        document.save(path)


def bump_mtime(path: Path, previous_ns: int) -> None:
    stat = path.stat()
    if stat.st_mtime_ns == previous_ns:
        os.utime(path, ns=(stat.st_atime_ns, previous_ns + 1_000_000))


class SourceCacheTests(unittest.TestCase):
    def setUp(self):
        inspect_source._dxf_document_cached.cache_clear()
        inspect_source._pdf_page_cached.cache_clear()
        inspect_source._source_info_cached.cache_clear()

    def tearDown(self):
        inspect_source._dxf_document_cached.cache_clear()
        inspect_source._pdf_page_cached.cache_clear()
        inspect_source._source_info_cached.cache_clear()

    def test_pdf_paths_use_display_coordinates_for_each_page_rotation(self):
        with pymupdf.open() as document:
            page = document.new_page(width=200, height=150)
            page.draw_line((10, 20), (35, 78))
            page.draw_bezier((1, 3), (50, 13), (50, 55), (0, 130))
            page.draw_line((0.254, 19.165), (90.751, 19.165))
            page.insert_text((6.83, 25), "PV-1")
            for rotation in (0, 90, 180, 270):
                with self.subTest(rotation=rotation):
                    page.set_rotation(rotation)
                    drawing = inspect_source.pdf_page(page, detailed=True)
                    items = [path["items"][0] for path in drawing["paths"]]
                    expected = [[op, *(list(point * page.rotation_matrix) for point in points)]
                                for path in page.get_drawings() for op, *points in path["items"]]
                    self.assertEqual(items, expected)
                    self.assertEqual([p["bbox_pt"] for p in drawing["paths"]],
                                     [list(p["rect"] * page.rotation_matrix) for p in page.get_drawings()])
                    self.assertEqual([w["bbox_pt"] for w in drawing["words"]],
                                     [list(pymupdf.Rect(w[:4]) * page.rotation_matrix)
                                      for w in page.get_text("words")])

    def test_compact_paths_match_supplied_drawings_including_quad_and_fills(self):
        with pymupdf.open() as document:
            page = document.new_page(width=200, height=150)
            page.draw_quad(pymupdf.Quad((5, 6), (32, 8), (4, 27), (31, 29)))
            page.draw_rect((17, 19, 45, 65), color=None, fill=(1, 0, 0))
            page.draw_bezier((1, 3), (50, 13), (50, 55), (0, 130))
            page.draw_line((10, 20), (35, 78))
            for rotation in (0, 90, 180, 270):
                page.set_rotation(rotation)
                for detailed in (False, True):
                    expected = inspect_source.pdf_page(page, detailed, drawings=page.get_drawings())
                    self.assertEqual(inspect_source.pdf_page(page, detailed), expected)
                    readonly = inspect_source.pdf_page(page, detailed, readonly=True)
                    self.assertEqual(json.dumps(readonly), json.dumps(expected))

    def test_pdf_page_cache_reuses_result_and_returns_isolated_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page.pdf"
            write_pdf(path, "first")
            before = path.stat().st_mtime_ns
            with patch("pv_topology.extract.sources.pdf_page", wraps=inspect_source.pdf_page) as parse:
                first = inspect_source.load_pdf_page(path, 1, detailed=True)
                second = inspect_source.load_pdf_page(path, 1, detailed=True)
                self.assertEqual(parse.call_count, 1)
                self.assertEqual(first, second)
                self.assertIsNot(first, second)
                first["words"].append({"text": "mutated"})
                self.assertEqual(len(inspect_source.load_pdf_page(path, 1, detailed=True)["words"]),
                                 len(second["words"]))
                with pymupdf.open(path) as document:
                    document[0].insert_text((10, 40), "second", fontsize=8)
                    document.saveIncr()
                bump_mtime(path, before)
                changed = inspect_source.load_pdf_page(path, 1, detailed=True)
                self.assertEqual(parse.call_count, 2)
                self.assertNotEqual(changed["word_count"], second["word_count"])

    def test_internal_pdf_readonly_path_shares_cache_without_deep_copy(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "page.pdf"
            write_pdf(path, "first")
            with pymupdf.open(path) as document:
                document[0].draw_line((0, 0), (30, 20))
                document.saveIncr()
            with patch("pv_topology.extract.sources.pdf_page", wraps=inspect_source.pdf_page) as parse:
                first = inspect_source._load_pdf_page_readonly(path, 1, detailed=True)
                second = inspect_source._load_pdf_page_readonly(path, 1, detailed=True)
                public = inspect_source.load_pdf_page(path, 1, detailed=True)
                self.assertEqual(parse.call_count, 1)
                self.assertIs(first, second)
                self.assertIsNot(public, first)
                public["words"][0]["bbox_pt"][0] = -999
                public["paths"][0]["items"][0][1][0] = -999
                untouched = inspect_source._load_pdf_page_readonly(path, 1, detailed=True)
                self.assertNotEqual(untouched["words"][0]["bbox_pt"][0], -999)
                self.assertNotEqual(untouched["paths"][0]["items"][0][1][0], -999)

    def test_pdf_and_dxf_caches_bound_resident_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdfs = [root / f"page-{index}.pdf" for index in range(3)]
            for index, path in enumerate(pdfs):
                write_pdf(path, f"page {index}")
            for path in pdfs:
                inspect_source._load_pdf_page_readonly(path, 1, detailed=True)
            self.assertEqual(inspect_source._pdf_page_cached.cache_info().maxsize, 2)
            self.assertEqual(inspect_source._pdf_page_cached.cache_info().currsize, 2)
            with patch("pv_topology.extract.sources.pdf_page", wraps=inspect_source.pdf_page) as parse:
                inspect_source._load_pdf_page_readonly(pdfs[2], 1, detailed=True)
                self.assertEqual(parse.call_count, 0)
                inspect_source._load_pdf_page_readonly(pdfs[0], 1, detailed=True)
                self.assertEqual(parse.call_count, 1)

            drawings = [root / f"drawing-{index}.dxf" for index in range(4)]
            for index, path in enumerate(drawings):
                document = ezdxf.new()
                document.modelspace().add_line((0, 0), (index + 1, 0))
                document.saveas(path)
            for path in drawings[:3]:
                inspect_source.load_dxf_document(path)
            self.assertEqual(inspect_source._dxf_document_cached.cache_info().maxsize, 3)
            self.assertEqual(inspect_source._dxf_document_cached.cache_info().currsize, 3)
            with patch("ezdxf.recover.readfile", wraps=ezdxf.recover.readfile) as readfile:
                inspect_source.load_dxf_document(drawings[2])
                self.assertEqual(readfile.call_count, 0)
                inspect_source.load_dxf_document(drawings[3])
                self.assertEqual(readfile.call_count, 1)
                inspect_source.load_dxf_document(drawings[0])
                self.assertEqual(readfile.call_count, 2)

    def test_source_info_cache_hashes_once_until_file_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "source.pdf"
            write_pdf(path, "first")
            before = path.stat().st_mtime_ns
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            with patch("pv_topology.extract.sources.hashlib.sha256", wraps=hashlib.sha256) as sha:
                first = inspect_source.source_info(path)
                second = inspect_source.source_info(path)
                self.assertEqual(sha.call_count, 1)
                self.assertEqual(first, second)
                self.assertEqual(first["sha256"], digest)
                with pymupdf.open(path) as document:
                    document[0].insert_text((10, 40), "second", fontsize=8)
                    document.saveIncr()
                bump_mtime(path, before)
                changed = inspect_source.source_info(path)
                self.assertEqual(sha.call_count, 2)
                self.assertNotEqual(changed["sha256"], digest)

    def test_dxf_document_cache_reuses_document_and_invalidates_on_file_change(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "drawing.dxf"
            document = ezdxf.new()
            document.modelspace().add_line((0, 0), (10, 0), dxfattribs={"layer": "0"})
            document.saveas(path)
            before = path.stat().st_mtime_ns
            with patch("ezdxf.recover.readfile", wraps=ezdxf.recover.readfile) as readfile:
                first, first_audit = inspect_source.load_dxf_document(path)
                second, second_audit = inspect_source.load_dxf_document(path)
                self.assertEqual(readfile.call_count, 1)
                self.assertIs(first, second)
                self.assertIs(first_audit, second_audit)
                document = ezdxf.new()
                document.saveas(path)
                bump_mtime(path, before)
                third, _ = inspect_source.load_dxf_document(path)
                self.assertEqual(readfile.call_count, 2)
                self.assertIsNot(first, third)

    def test_clear_source_caches_drops_pdf_and_dxf_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "page.pdf"
            dxf = root / "drawing.dxf"
            write_pdf(pdf, "first")
            document = ezdxf.new()
            document.modelspace().add_line((0, 0), (10, 0))
            document.saveas(dxf)
            inspect_source._load_pdf_page_readonly(pdf, 1, detailed=True)
            inspect_source.load_dxf_document(dxf)
            self.assertEqual(inspect_source._pdf_page_cached.cache_info().currsize, 1)
            self.assertEqual(inspect_source._dxf_document_cached.cache_info().currsize, 1)
            inspect_source.clear_source_caches()
            self.assertEqual(inspect_source._pdf_page_cached.cache_info().currsize, 0)
            self.assertEqual(inspect_source._dxf_document_cached.cache_info().currsize, 0)
            self.assertEqual(inspect_source._source_info_cached.cache_info().currsize, 0)

    def test_clear_dxf_document_cache_preserves_pdf_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pdf = root / "page.pdf"
            dxf = root / "drawing.dxf"
            write_pdf(pdf, "first")
            document = ezdxf.new()
            document.modelspace().add_line((0, 0), (10, 0))
            document.saveas(dxf)
            inspect_source._load_pdf_page_readonly(pdf, 1, detailed=True)
            inspect_source.load_dxf_document(dxf)
            self.assertEqual(inspect_source._pdf_page_cached.cache_info().currsize, 1)
            self.assertEqual(inspect_source._dxf_document_cached.cache_info().currsize, 1)
            inspect_source.clear_dxf_document_cache()
            self.assertEqual(inspect_source._pdf_page_cached.cache_info().currsize, 1)
            self.assertEqual(inspect_source._dxf_document_cached.cache_info().currsize, 0)


if __name__ == "__main__":
    unittest.main()
