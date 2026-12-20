"""Verify scanned symbols split by a crossing wire are recovered without merging neighbours."""
import unittest

import pymupdf
import pytest

from pv_topology import tools
from pv_topology.extract.pdf.raster_wiring import ScanCrop, component_contours
from pv_topology.tools.survey import initialize_survey


def _scan_book(path, *, scale=1, fault=None, inset=0):
    with pymupdf.open() as source, pymupdf.open() as doc:
        rows = 3 if fault == "local_break" else 2
        height = 43 + rows * 56
        page = source.new_page(width=330, height=height)
        for i in range(1, rows + 1):
            y = 49 + (i - 1) * 56
            if fault != "no_labels":
                text = {"duplicate_id": "S01", "table": f"Q{i}"}.get(fault, f"S{i:02}")
                page.insert_text((18, y + 4), text, fontsize=12)
            for x in (58, 102, 146):
                page.draw_rect((x, y - 6, x + 26, y + 6), width=.7)
                if x != 146 and not (fault in ("break", "local_break") and x == 102 and i == 1):
                    page.draw_line((x + 26, y), (x + 44, y), width=.8)
            page.draw_line((172, y), (225, y), width=.8)
            if fault == "two_tracks":
                page.draw_line((172, y + 3), (225, y + 3), width=.8)
            if fault != "no_port":
                page.draw_polyline([(233, y - 15), (225, y - 15), (225, y + 15), (233, y + 15)], width=.8)
                text = {"duplicate_port": "MPPT1", "no_mppt": f"TERM{i}"}.get(fault, f"MPPT{i}")
                page.insert_text((239, y + 4), text, fontsize=12)
        raw = page.get_pixmap(matrix=pymupdf.Matrix(4, 4), colorspace=pymupdf.csGRAY)
        target = doc.new_page(width=330 * scale + 2 * inset, height=height * scale + 2 * inset)
        target.insert_image(target.rect + (inset, inset, -inset, -inset), pixmap=raw)
        doc.save(path)


@pytest.mark.parametrize("scale", [1, 1.5])
def test_scan_infers_visible_members_and_ports_without_claiming_completion(tmp_path, scale):
    _scan_book(tmp_path / "scan.pdf", scale=scale)
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "scan.pdf")["task_id"]
    initialize_survey(store, task)
    result = tools.extract(store, task)
    assert result["status"] == "needs_correction" and not result["pending_units"]
    assert not store.read_artifact(task, "units").get("views")
    region = result["region_results"]["P1-R1"]
    assert (region["modules"], region["routes"]) == (6, 2)
    manifest = store.read_artifact(task, "manifest")
    members = {m["module_id"]: m["source_ref"]["bbox"] for m in manifest["inventory"]["modules"]}
    assert all(r["status"] == "partial" for r in manifest["routes"])
    topology = store.read_artifact(task, "topology")
    assert all(row["evidence_status"]["membership"] == "unresolved" for row in topology["strings"])
    for i, y in enumerate((49, 105), 1):
        label, = [l for l in manifest["labels"] if l["label_text"] == f"S{i:02}"]
        route, = [r for r in manifest["routes"] if r["string_id"] == label["string_id"]]
        assert len(route["member_ids"]) == 3
        assert all(members[m][1] < y * scale < members[m][3] for m in route["member_ids"])
        assert label["electrical_assignment"]["mppt"] == f"MPPT{i}"
    assert tools.extract(store, task)["region_results"]["P1-R1"]["reused"]


def test_broken_scan_row_retains_original_gap_without_assigning_its_members(tmp_path):
    _scan_book(tmp_path / "scan.pdf", fault="local_break")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "scan.pdf")["task_id"]
    initialize_survey(store, task)
    result = tools.extract(store, task)
    assert result["status"] == "needs_correction"
    manifest = store.read_artifact(task, "manifest")
    broken, = [i for i in manifest["unresolved"] if i.get("reason") == "pdf_raster_broken"]
    assert broken["string_id"].startswith("S01@")
    assert any(span["gaps"] for span in broken["candidate_spans"])
    assert len(manifest["routes"]) == 2
    assert all(set(broken["candidate_module_ids"]).isdisjoint(r["member_ids"]) for r in manifest["routes"])
    assert all("electrical_assignment" not in label for label in manifest["labels"] if label["label_text"] == "S01")


def test_explicit_scan_parameters_take_priority_after_page_review(tmp_path):
    _scan_book(tmp_path / "scan.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "scan.pdf")["task_id"]
    measured, = tools.calibrate_region(store, task, "P1")["records"]
    tools.view_unit(store, task, "P1")
    decision = {"decision": "extract", "roles": ["wiring"], "reason": "two visible rows"}
    summary = tools.classify_units(store, task, {"P1": decision})
    assert not summary.get("scan_review")
    assert tools.extract(store, task)["region_results"]["P1-R1"]["routes"] == 2
    measured.pop("raster_evidence")
    measured["raster_wiring"]["component_bounds_pt"][3] = 70
    result = tools.extract(store, task, {"parameters": {"top": measured}})
    assert result["region_results"]["P1-R1"]["modules"] == 3
    assert not result["region_results"]["P1-R1"]["reused"]


def test_local_scan_can_be_measured_in_display_coordinates(tmp_path):
    _scan_book(tmp_path / "scan.pdf", inset=70)
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "scan.pdf")["task_id"]
    bounds = [70, 70, 400, 225]
    assert not tools.calibrate_region(store, task, "P1")["records"]
    measured, = tools.calibrate_region(store, task, "P1", bounds)["records"]
    assert measured["raster_evidence"] == {"rows": 2, "traced": 2, "brackets": 2, "visible_symbols": 6}
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"decision": "extract", "roles": ["wiring"],
                                            "reason": "only the inset contains scanned wiring",
                                            "regions": [{"role": "wiring", "bounds": bounds}]}})
    result = tools.extract(store, task)
    assert result["region_results"]["P1-R1"]["routes"] == 2
    manifest = store.read_artifact(task, "manifest")
    assert all(m["source_ref"]["bbox"][0] > 120 for m in manifest["inventory"]["modules"])


@pytest.mark.parametrize("fault", ["break", "no_port", "no_labels", "two_tracks", "duplicate_id",
                                   "duplicate_port", "no_mppt", "table"])
def test_weak_full_page_scan_remains_in_review(tmp_path, fault):
    _scan_book(tmp_path / "scan.pdf", fault=fault)
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "scan.pdf")["task_id"]
    initialize_survey(store, task)
    result = tools.extract(store, task)
    assert result["status"] == "needs_classification" and result["pending_units"] == ["P1"]
    assert not result["region_results"]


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
