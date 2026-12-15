"""Verify scanned symbols split by a crossing wire are recovered without merging neighbours."""
import unittest

import pymupdf

from pv_topology.extract.pdf.raster_wiring import ScanCrop, component_contours


BOUNDS = [0, 0, 90, 70]
CONFIG = {"component_bounds_pt": [4, 4, 86, 66], "component_size_pt": [[13, 17], [7, 10]],
          "ink_threshold": 240}


def scanned_regions(draw):
    """Render a vector page into a grey scan and return the component interiors found in points."""
    with pymupdf.open() as doc:
        artwork = doc.new_page(width=90, height=70)
        draw(artwork)
        pixmap = artwork.get_pixmap(matrix=pymupdf.Matrix(4, 4), colorspace=pymupdf.csGRAY)
        page = doc.new_page(width=90, height=70)
        page.insert_image(page.rect, pixmap=pixmap)
        scan = ScanCrop(page, BOUNDS)
        found = component_contours(scan, scan.gray < CONFIG["ink_threshold"], CONFIG)
        boxes = [scan.display_box(box) for box, _ in found]
    return sorted(tuple(round(value, 2) for value in box) for box in boxes)


def two_symbols(page):
    for x in (10, 40):
        page.draw_rect((x, 10, x + 15, 18), width=.6)


def _interior(x0, y0):
    """Interior of a 15 by 8 pt stroked symbol, inset by the roughly 0.25 pt half stroke."""
    return (x0 + .25, y0 + .25, x0 + 14.75, y0 + 7.75)


class RasterWiringTests(unittest.TestCase):
    def test_symbols_without_a_crossing_wire_are_all_found(self):
        self.assertEqual(scanned_regions(two_symbols), [_interior(10, 10), _interior(40, 10)])

    def test_wire_crossing_a_symbol_interior_is_recovered_from_its_two_halves(self):
        def draw(page):
            two_symbols(page)
            page.draw_line((17.5, 4), (17.5, 24), width=.6)
        self.assertEqual(scanned_regions(draw), [_interior(10, 10), _interior(40, 10)])

    def test_thick_crossing_may_extend_beyond_only_one_side_of_the_symbol(self):
        for start, end in ((6, 25), (10, 29)):
            with self.subTest(start=start, end=end):
                def draw(page):
                    two_symbols(page)
                    page.draw_line((start, 14), (end, 14), width=2)
                self.assertEqual(scanned_regions(draw), [_interior(10, 10), _interior(40, 10)])

    def test_thick_wires_crossing_horizontally_and_vertically_recover_both_symbols(self):
        for tilt in (0, 1, 2):
            with self.subTest(tilt=tilt):
                def draw(page):
                    two_symbols(page)
                    page.draw_line((6, 14 - tilt / 2), (29, 14 + tilt / 2), width=2)
                    page.draw_line((47.5, 6), (47.5, 22), width=2)
                self.assertEqual(scanned_regions(draw), [_interior(10, 10), _interior(40, 10)])

    def test_sloped_crossing_recovers_symbols_with_touching_fragment_extents(self):
        for start, end in (((6, 12.5), (29, 15.5)), ((10, 12), (29, 16)), ((6, 16), (25, 12))):
            with self.subTest(start=start, end=end):
                def draw(page):
                    two_symbols(page)
                    page.draw_line(start, end, width=2)
                self.assertEqual(scanned_regions(draw), [_interior(10, 10), _interior(40, 10)])

    def test_sloped_crossing_can_shorten_both_fragments_at_opposite_corners(self):
        def draw(page):
            two_symbols(page)
            page.draw_line((10, 11.9), (29, 17.22), width=2)
        self.assertEqual(scanned_regions(draw), [_interior(10, 10), _interior(40, 10)])

    def test_thick_divider_within_a_frame_does_not_look_like_a_through_wire(self):
        for tilt, border_width, line_width, add_mark in ((0, .6, 2, False), (3, .6, 2, False),
                                                        (3, 1.6, 2, False), (0, .6, 2, True),
                                                        (0, .6, 1.5, False)):
            with self.subTest(tilt=tilt, border_width=border_width, line_width=line_width, add_mark=add_mark):
                def draw(page):
                    page.draw_rect((10, 10, 25, 18), width=border_width)
                    page.draw_rect((40, 10, 55, 18), width=.6)
                    page.draw_line((10, 14 - tilt / 2), (25, 14 + tilt / 2), width=line_width)
                    if add_mark:
                        page.draw_line((26.5, 14), (30, 14), width=2)
                self.assertEqual(scanned_regions(draw), [_interior(40, 10)])

    def test_offset_external_ink_joined_by_the_frame_does_not_continue_the_divider(self):
        def draw(page):
            two_symbols(page)
            page.draw_line((10, 14), (25, 14), width=2)
            page.draw_line((25, 16.5), (29, 16.5), width=2)
        self.assertEqual(scanned_regions(draw), [_interior(40, 10)])

    def test_a_crossing_wire_does_not_merge_a_neighbouring_symbol(self):
        def draw(page):
            two_symbols(page)
            page.draw_line((17.5, 4), (17.5, 24), width=.6)
            page.draw_rect((60, 10, 75, 18), width=.6)
        self.assertEqual(scanned_regions(draw),
                         [_interior(10, 10), _interior(40, 10), _interior(60, 10)])

    def test_two_symbols_sharing_an_outer_contour_are_not_fused(self):
        def draw(page):
            page.draw_rect((10, 10, 25, 18), width=.6)
            page.draw_rect((25.5, 10, 40.5, 18), width=.6)
            page.draw_line((25, 14), (25.5, 14), width=.6)
        self.assertEqual(scanned_regions(draw), [_interior(10, 10), _interior(25.5, 10)])

    def test_through_wire_keeps_two_tightly_spaced_split_symbols_separate(self):
        def draw(page):
            page.draw_rect((10, 10, 25, 18), width=.6)
            page.draw_rect((25.25, 10, 40.25, 18), width=.6)
            page.draw_line((5, 14), (45, 14), width=2)
        self.assertEqual(scanned_regions(draw), [_interior(10, 10), _interior(25.25, 10)])


if __name__ == "__main__":
    unittest.main()
