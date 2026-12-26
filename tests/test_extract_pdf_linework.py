"""Verify triangulated cable paths preserve source identity and ambiguous junctions."""
from argparse import Namespace
from math import dist
import unittest

import pymupdf
from shapely.geometry import box

from pv_topology.extract.pdf.linework import color_in, extract, ribbon_axes, strip_axis, strip_outline, triangle
from pv_topology.extract.pdf.strings import (associate_labels, build_manifest, module_outlines, native_labels,
                                 prepare_region, region_labels)
from pv_topology.extract.sources import pdf_page
from pv_topology.extract.access.pdf_tables import attach_pdf_access, parse_access_page
from pv_topology.extract.glyph.runs import fragmented_runs, glyph_runs, record_fragments, record_glyph
from pv_topology.extract.pdf.split_shapes import rectangle_outlines
from pv_topology.extract.linework_chains import endpoint_chains


def test_chains_join_across_query_batches_and_keep_ambiguous_branches():
    segments = [[(i, 0), (i + 1, 0)] for i in range(520)]
    path, = endpoint_chains(segments, .01)
    assert path == ([(i, 0) for i in range(521)], list(range(520)))
    split = list(endpoint_chains(segments, .01, joinable=lambda i, j: {i, j} != {1023, 1024}))
    assert [part[1] for part in split] == [list(range(512)), list(range(512, 520))]
    segments.append([(512, 0), (512, 2)])
    assert list(endpoint_chains(segments, .01)) == [(None, list(range(521)))]
    assert list(endpoint_chains([], .01)) == []
    point = [(2, 3), (2, 3)]
    assert list(endpoint_chains([point], .01)) == [(point, [0])]


def test_blocked_stroke_endpoints_keep_segment_order_and_original_join_indices():
    segments = [[(i, 0), (i + 1, 0)] for i in range(1500)]
    segments.append([(600, 0), (600, 1)])
    ends = [p for segment in segments for p in segment]
    blocked = {(i, 0) for i in range(0, 1500, 4)} | {(600, 0)}
    allowed = lambda i, j: {i, j} != {1233, 1234}
    baseline = list(endpoint_chains(segments, 0, joinable=lambda i, j: ends[i] not in blocked and allowed(i, j)))
    assert list(endpoint_chains(segments, 0, blocked=blocked, joinable=allowed)) == baseline
    assert list(endpoint_chains(segments, 0, blocked=set(ends))) == [(s, [i]) for i, s in enumerate(segments)]


def strip(start, end):
    length = dist(start, end)
    dx = (start[1] - end[1]) / (2 * length)
    dy = (end[0] - start[0]) / (2 * length)
    a, b = (start[0] + dx, start[1] + dy), (start[0] - dx, start[1] - dy)
    c, d = (end[0] + dx, end[1] + dy), (end[0] - dx, end[1] - dy)
    return [["l", p, q] for p, q in [(a, b), (b, c), (c, a), (b, d), (d, c), (c, b)]]


def test_direct_ribbon_axes_match_polygon_union_for_either_diagonal_and_winding():
    for end in [(40, 0), (0, 50), (-12, 29), (-15, -15), (3, -8), (1, 0)]:
        items = strip((0, 0), end)
        for run in [items, items[3:] + items[:3], items[::-1]]:
            first, second = triangle(run[:3], 4), triangle(run[3:], 4)
            assert ribbon_axes(run) == [strip_axis(strip_outline(first, second))]


def test_filled_strips_reject_broken_degenerate_or_overlapping_ink():
    pair = strip((0, 0), (10, 0))
    assert not ribbon_axes(pair + pair[:3] * 2)
    assert not ribbon_axes([["l", (0, 0), (0, 0)]] * 6)
    assert not ribbon_axes([pair[0], pair[0], *pair[2:]])
    one = [["l", (0, 0), (0, 4)], ["l", (0, 4), (4, 0)], ["l", (4, 0), (0, 0)]]
    inside = [["l", (0, 0), (0, 4)], ["l", (0, 4), (1, 1)], ["l", (1, 1), (0, 0)]]
    assert not ribbon_axes(one + inside)


def path(seq, kind, items):
    xs, ys = zip(*(point for item in items for point in item[1:]))
    return {"seqno": seq, "type": kind, "fill": [0, 0, 0], "width_pt": 0,
            "items": items, "bbox_pt": [min(xs), min(ys), max(xs), max(ys)]}


def wiring_region(entries, page=10):
    region_id = f"P{page}R1"
    routes, labels = [], []
    for index, entry in enumerate(entries, 1):
        y = index * 10
        routes.append({
            "source_ref": {"page": page, "region_id": region_id, "seqnos": [index]},
            "source_color": list(entry["color"]),
            "source_polyline_pt": [[1, y], [20, y]],
            "source_polyline_xy": [[1, y], [20, y]],
            "ordered_module_ids": [f"M{index}-1", f"M{index}-2"],
        })
        label = {
            "native": True, "parsed_id": entry["sid"],
            "label_text": entry.get("text", entry["sid"]),
            "source_ref": {"page": page, "region_id": region_id,
                           "seqnos": [index + 10], "bbox": [5, y - 2, 8, y + 2]},
        }
        if "group_id" in entry:
            label["group_id"] = entry["group_id"]
        labels.append(label)
    return {
        "page": page, "region_id": region_id, "roof": "fixture",
        "bounds_pt": [0, 0, 100, 200], "unrotated_to_display": [1, 0, 0, 1, 0, 0],
        "offset_x_pt": 0, "page_height_pt": 200, "source_module_count": 0,
        "modules": [], "routes": routes, "labels": labels, "unresolved": [],
        "calibration": {"label": {"match_distance_pt": 5, "match_margin_pt": 4}},
    }


def recover(paths, encoding, **options):
    data = {"source": {"file": "test.pdf"}, "pages": [{"page": 4, "paths": paths}],
            "coordinate_frame": "pdf_display_pt"}
    args = Namespace(bounds=[0, 0, 60, 60], encoding=encoding, fill=[[0, 0, 0]],
                     width_range=[0.8, 1.2], min_span=3, join_tolerance=0.3, **options)
    return extract(data, args)


class PdfLineworkTests(unittest.TestCase):
    def test_calibrated_color_tolerates_pdf_float_noise(self):
        self.assertTrue(color_in((0.0, 0.550000011920929, 0.0), [[0, 0.55, 0]]))
        self.assertFalse(color_in((0.0, 0.56, 0.0), [[0, 0.55, 0]]))

    def test_ribbon_width_is_perpendicular_to_its_axis_at_a_miter(self):
        a, b, c, d = (5, 9), (7, 10), (27, 10), (25, 9)
        shear = [["l", u, v] for u, v in ((a, b), (b, c), (c, a), (a, c), (c, d), (d, a))]
        result = recover([path(5, "fs", shear)], "filled-stroked-ribbons")
        cable, = result["candidates"]
        self.assertEqual({tuple(point) for point in cable["points_pt"]}, {(6, 9.5), (26, 9.5)})

    def test_sheet_border_and_retraced_title_edge_are_not_cables(self):
        def rectangle(x, y, u, v):
            return strip((x, y), (u, y)) + strip((u, y), (u, v)) + strip((u, v), (x, v)) + strip((x, v), (x, y+.03))

        paths = [path(1, "fs", rectangle(3, 2, 58, 58)),
                 path(2, "fs", strip((46, 58.03), (58, 58.03))),
                 path(3, "fs", strip((15, 57), (48, 57))),
                 path(4, "fs", rectangle(20, 15, 40, 35))]
        page = {"page": 1, "display_bbox_pt": [0, 0, 60, 60], "paths": paths}
        args = Namespace(bounds=[0, 0, 60, 60], encoding="filled-stroked-ribbons", fill=[[0, 0, 0]],
                         width_range=[.8, 1.2], min_span=3, join_tolerance=.3)
        result = extract({"source": {}, "pages": [page], "coordinate_frame": "pdf_display_pt"}, args)
        self.assertEqual(result["drawing_frames"][0]["seqnos"], [1, 2])
        retained = [s for r in result["candidates"] + result["unresolved"] for s in r["seqnos"]]
        self.assertCountEqual(retained, [3, 4])

    def test_unresolved_filled_path_keeps_local_geometry_bounds(self):
        paths = [path(1, "fs", strip((10, 10), (20, 10)) + strip((20, 10), (10, 10)))]
        result = recover(paths, "filled-stroked-ribbons", ribbon_join_tolerance=.25)
        issue, = result["unresolved"]
        self.assertEqual(issue["bbox_pt"], [10.0, 9.5, 20.0, 10.5])

    def test_closed_ribbon_rectangle_isolated_before_attached_wire_is_joined(self):
        corners = [(10, 10), (24, 10.03), (24, 20.03), (10, 20), (10, 10)]
        frame = path(1, "fs", sum((strip(a, b) for a, b in zip(corners, corners[1:])), []))
        wire = path(2, "fs", strip((24, 10.03), (49, 10.03)))
        open_turn = path(3, "fs", strip((10, 31), (24, 31)) + strip((24, 31), (24, 40))
                         + strip((24, 40), (10, 40)) + strip((10, 40), (10, 33)))
        result = recover([frame, wire, open_turn], "filled-stroked-ribbons", ribbon_join_tolerance=.25)
        self.assertEqual(result["closed_rectangles"][0]["seqnos"], [1])
        self.assertCountEqual([r["seqnos"] for r in result["candidates"]], [[2], [3]])
        self.assertFalse(result["unresolved"])

    def test_stroked_sheet_frame_and_local_branch_in_shared_drawing_command(self):
        def stroke(seq, points):
            return dict(path(seq, "s", [["l", a, b] for a, b in points]), stroke=[0, 0, 0], width_pt=1)

        corners = [(2, 2), (58, 2), (58, 58), (2, 58), (2, 2)]
        paths = [stroke(i, [(a, b)]) for i, (a, b) in enumerate(zip(corners, corners[1:]), 1)]
        paths.extend([stroke(5, [((10, 8), (20, 8)), ((45, 47), (55, 47))]),
                      stroke(6, [((20, 8), (30, 8))]), stroke(7, [((20, 8), (20, 16))])])
        page = {"page": 1, "display_bbox_pt": [0, 0, 60, 60], "paths": paths}
        args = Namespace(bounds=[0, 0, 60, 60], encoding="stroked-polylines", stroke=[[0, 0, 0]],
                         width_range=[.8, 1.2], min_span=3, join_tolerance=.3)
        result = extract({"source": {}, "pages": [page], "coordinate_frame": "pdf_display_pt"}, args)
        self.assertEqual(result["drawing_frames"][0]["seqnos"], [1, 2, 3, 4])
        issue, = result["unresolved"]
        self.assertEqual(issue["bbox_pt"], [10, 8, 30, 16])
        self.assertEqual(issue["path_items"][0], {"seqno": 5, "start": 0, "stop": 1})
        self.assertEqual(result["candidates"][0]["points_pt"], [(45, 47), (55, 47)])
        paths.append(stroke(8, [((58, 2), (41, 15))]))
        changed = extract({"source": {}, "pages": [page], "coordinate_frame": "pdf_display_pt"}, args)
        self.assertFalse(changed.get("drawing_frames"))
        self.assertIn([1, 2, 3, 4, 8], [i["seqnos"] for i in changed["unresolved"]])

    def prepared_return_leg(self, panel_boxes, points):
        paths = [{"seqno": i, "type": "s", "items": [["re", rect]], "bbox_pt": rect,
                  "stroke": [0, 0, 0], "fill": None} for i, rect in enumerate(panel_boxes, 1)]
        paths.append(path(3, "fs", [item for a, b in zip(points, points[1:]) for item in strip(a, b)]))
        page = {"page": 4, "display_bbox_pt": [0, 0, 60, 60], "paths": paths, "words": [],
                "unrotated_to_display": [1, 0, 0, 1, 0, 0]}
        region = {"page": 4, "region_id": "P4R1", "bounds_pt": page["display_bbox_pt"],
                  "module": {"size_pt": [2, 8], "stroke": [0, 0, 0], "size_tolerance_pt": .1},
                  "cable": {"encoding": "filled-stroked-ribbons", "fill": [[0, 0, 0]],
                            "width_range": [.8, 1.2], "min_span": 3, "join_tolerance": .3},
                  "label": {"style": "native_text", "id_pattern": "(S[0-9]+)"}}
        return prepare_region(page, {"file": "fixture.pdf"}, region, 0, [], .1)

    def test_pdf_members_follow_actual_intersections_at_a_return_leg(self):
        prepared = self.prepared_return_leg(([5, 3, 7, 11], [11, 3, 13, 11]),
                                            [(1, 4), (18, 4), (18, 14), (7.5, 14), (7.5, 5)])
        route, = prepared["routes"]
        self.assertEqual(route["ordered_module_ids"], ["P4-Q1", "P4-Q2"])

    def test_shallow_ends_require_a_measured_continuation_and_independent_count(self):
        panels = [[x, y, x + 2, y + 8] for y in (3, 12) for x in (5, 7.1, 9.2, 11.3)]

        def read(tip=6.7, y=7, count=8, competing=False):
            prepared = self.prepared_return_leg(panels, [(tip, y), (12.3, y), (12.3, 16), (6.7, 16)])
            prepared["labels"] = [dict(native=True, parsed_id="S1", label_text=f"S1({count})", plan_count=count,
                                       source_ref={"page": 4, "bbox": [8, 8, 11, 9]})]
            prepared["calibration"]["label"].update(match_distance_pt=3, match_margin_pt=.2)
            if competing:
                prepared["unresolved"].append({"points_pt": [[6.71, 2], [6.71, 8]], "source_ref": {"page": 4}})
            result = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [prepared]}, {})
            return result["routes"][0]["ordered_module_ids"]

        self.assertEqual(read(), [f"P4-Q{i}" for i in (1, 2, 3, 4, 8, 7, 6, 5)])
        for scenario in (dict(tip=7.03), dict(y=7.5), dict(count=7), dict(competing=True)):
            with self.subTest(scenario=scenario):
                self.assertEqual(len(read(**scenario)), 6)

    def test_pdf_repeated_crossing_follows_the_pass_through_the_panel_center(self):
        prepared = self.prepared_return_leg(([5, 10, 7, 18], [11, 3, 13, 11]),
                                            [(1, 10.5), (18, 10.5), (18, 14), (2, 14)])
        route, = prepared["routes"]
        self.assertEqual(route["ordered_module_ids"], ["P4-Q2", "P4-Q1"])

    def test_pdf_tied_crossings_keep_membership_without_claiming_an_order(self):
        prepared = self.prepared_return_leg(([5, 9, 7, 17], [11, 3.5, 13, 11.5]),
                                            [(1, 11), (18, 11), (18, 15), (2, 15)])
        output = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [prepared]}, {})
        route, = output["routes"]
        self.assertEqual(route["status"], "membership_only")
        self.assertCountEqual(route["member_ids"], ["P4-Q1", "P4-Q2"])
        self.assertTrue(any("multiple equally close interior crossings" in issue["description"]
                            for issue in output["unresolved"]))

    def prepared_parallel_legs(self, max_offset):
        paths = [{"seqno": 1, "type": "s", "items": [["re", [5, 3, 7, 11]]], "bbox_pt": [5, 3, 7, 11],
                  "stroke": [0, 0, 0], "fill": None}]
        paths.append(path(3, "fs", strip((1, 7), (20, 7))))
        paths.append(path(4, "fs", strip((6.8, 1), (6.8, 20))))
        page = {"page": 4, "display_bbox_pt": [0, 0, 60, 60], "paths": paths, "words": [],
                "unrotated_to_display": [1, 0, 0, 1, 0, 0]}
        region = {"page": 4, "region_id": "P4R1", "bounds_pt": page["display_bbox_pt"],
                  "module": {"size_pt": [2, 8], "stroke": [0, 0, 0], "size_tolerance_pt": .1,
                             "member_max_center_offset_pt": max_offset},
                  "cable": {"encoding": "filled-stroked-ribbons", "fill": [[0, 0, 0]],
                            "width_range": [.8, 1.2], "min_span": 3, "join_tolerance": .3},
                  "label": {"style": "native_text", "id_pattern": "(S[0-9]+)"}}
        return prepare_region(page, {"file": "fixture.pdf"}, region, 0, [], .1)

    def test_component_center_offset_rejects_a_corner_grazing_cable(self):
        prepared = self.prepared_parallel_legs(.5)
        route, = prepared["routes"]
        self.assertEqual(route["source_ref"]["seqnos"], [3])
        self.assertEqual(route["ordered_module_ids"], ["P4-Q1"])
        prepared = self.prepared_parallel_legs(float("inf"))
        self.assertCountEqual([(route["source_ref"]["seqnos"], route["ordered_module_ids"])
                               for route in prepared["routes"]],
                              [([3], ["P4-Q1"]), ([4], ["P4-Q1"])])

    def test_shared_component_follows_the_axis_inside_the_channel(self):
        paths = [{"seqno": 1, "type": "s", "items": [["re", [5, 3, 7, 11]]], "bbox_pt": [5, 3, 7, 11],
                  "stroke": [0, 0, 0], "fill": None},
                 {"seqno": 2, "type": "s", "items": [["re", [5, 14, 7, 22]]], "bbox_pt": [5, 14, 7, 22],
                  "stroke": [0, 0, 0], "fill": None}]
        paths.append(path(3, "fs", strip((1, 7), (9, 7))))
        paths.append(path(4, "fs", strip((1, 10.8), (8, 10.8)) + strip((8, 10.8), (8, 18))
                          + strip((8, 18), (1, 18))))
        page = {"page": 4, "display_bbox_pt": [0, 0, 60, 60], "paths": paths, "words": [],
                "unrotated_to_display": [1, 0, 0, 1, 0, 0]}
        region = {"page": 4, "region_id": "P4R1", "bounds_pt": page["display_bbox_pt"],
                  "module": {"size_pt": [2, 8], "stroke": [0, 0, 0], "size_tolerance_pt": .1},
                  "cable": {"encoding": "filled-stroked-ribbons", "fill": [[0, 0, 0]],
                            "width_range": [.8, 1.2], "min_span": 3, "join_tolerance": .3},
                  "label": {"style": "native_text", "id_pattern": "(S[0-9]+)"}}
        prepared = prepare_region(page, {"file": "fixture.pdf"}, region, 0, [], .1)
        self.assertCountEqual([(route["source_ref"]["seqnos"], route["ordered_module_ids"])
                               for route in prepared["routes"]],
                              [([3], ["P4-Q1"]), ([4], ["P4-Q2"])])

    def test_ribbon_path_join_preserves_turns_and_keeps_nearby_strings_separate(self):
        paths = [
            path(1, "fs", strip((10, 10), (20, 10)) + strip((20, 10), (20, 20))),
            path(2, "fs", strip((20.1, 20), (30, 20)) + strip((30, 20), (30, 30))),
            path(3, "fs", strip((31, 30), (40, 30))),
            path(4, "fs", strip((20, 20), (20, 10)) + strip((20, 10), (10, 10))),
        ]
        self.assertEqual(len(recover(paths, "filled-stroked-ribbons")["candidates"]), 3)
        result = recover(paths, "filled-stroked-ribbons", ribbon_join_tolerance=.25)
        self.assertEqual(result["unresolved"], [])
        merged, separate = result["candidates"]
        self.assertEqual(merged["seqnos"], [1, 4, 2])
        self.assertEqual(len(merged["points_pt"]), 5)
        self.assertIn((20, 10), merged["points_pt"])
        self.assertIn((30, 20), merged["points_pt"])
        self.assertEqual(separate["seqnos"], [3])

    def test_ribbon_join_folds_a_repeated_subsegment_instead_of_looping(self):
        long = strip((10, 10), (30, 10)) + strip((30, 10), (30, 30))
        repeated = strip((30, 30), (30, 10))
        paths = [path(1, "fs", long), path(2, "fs", repeated)]
        result = recover(paths, "filled-stroked-ribbons", ribbon_join_tolerance=.25)
        self.assertEqual(result["unresolved"], [])
        candidate, = result["candidates"]
        self.assertEqual(candidate["seqnos"], [1, 2])
        self.assertEqual(candidate["points_pt"], [(10, 10), (30, 10), (30, 30)])

    def test_ribbon_join_keeps_a_diagonal_bridge_between_rows(self):
        paths = [path(1, "fs", strip((10, 10), (20, 10))),
                 path(2, "fs", strip((20, 10), (30, 20))),
                 path(3, "fs", strip((30, 20), (40, 20)))]
        result = recover(paths, "filled-stroked-ribbons", ribbon_join_tolerance=.25)
        candidate, = result["candidates"]
        self.assertEqual(candidate["seqnos"], [1, 2, 3])
        self.assertEqual(len(candidate["points_pt"]), 4)

    def test_ribbon_dedupe_keeps_a_parallel_string_separate(self):
        paths = [path(1, "fs", strip((10, 10), (40, 10))),
                 path(2, "fs", strip((10, 12), (40, 12)))]
        result = recover(paths, "filled-stroked-ribbons", ribbon_join_tolerance=.25)
        self.assertEqual(len(result["candidates"]), 2)

    def test_native_text_label_association(self):
        region = {
            "page": 1,
            "routes": [{"source_polyline_pt": [[0, 0], [10, 0]], "source_ref": {"seqnos": [1]}}],
            "labels": [{"label_text": "S01(14)", "native": True, "parsed_id": "S01", "plan_count": 14,
                        "source_ref": {"bbox": [5, 1, 8, 2]}}],
            "calibration": {"label": {"style": "native_text",
                                      "id_pattern": r"([A-Za-z0-9]+)\(([0-9]+)\)",
                                      "match_distance_pt": 10, "match_margin_pt": 1}},
        }
        issues = []
        matched = associate_labels(region, {}, issues)
        self.assertEqual(issues, [])
        self.assertEqual(matched[0][0]["parsed_id"], "S01")
        self.assertEqual(matched[0][0]["plan_count"], 14)

    def test_native_label_can_span_two_words_on_the_same_line(self):
        with pymupdf.open() as doc:
            page = doc.new_page()
            page.insert_text((20, 20), "Q2 A03(16)")
            page.insert_text((20, 44), "Q2")
            page.insert_text((20, 60), "A04(16)")
            words = pdf_page(page, detailed=True)["words"]
        config = {"id_pattern": r"((?P<group>Q\d+)A\d+)\((?P<count>\d+)\)"}
        label, = native_labels(words, config, None, box(0, 0, 100, 100), {"page": 1})
        self.assertEqual(label["label_text"], "Q2 A03(16)")
        self.assertEqual(label["parsed_id"], "Q2A03")
        self.assertEqual(label["group_id"], "Q2")
        self.assertEqual(label["plan_count"], 16)
        self.assertEqual(label["source_ref"]["bbox"][0], words[0]["bbox_pt"][0])
        self.assertEqual(label["source_ref"]["bbox"][2], words[1]["bbox_pt"][2])

    def test_native_labels_split_distinct_word_groups_on_the_same_line(self):
        words = [
            {"text": "N228", "bbox_pt": [10, 10, 18, 20], "line": [1, 0]},
            {"text": "ZC01(18)", "bbox_pt": [10, 22, 18, 40], "line": [1, 0]},
            {"text": "N228", "bbox_pt": [10, 42, 18, 52], "line": [1, 0]},
            {"text": "ZC02(18)", "bbox_pt": [10, 54, 18, 72], "line": [1, 0]},
        ]
        config = {"id_pattern": r"(?P<label>N\d+ZC\d+)\((?P<count>\d+)\)"}
        labels = native_labels(words, config, None, box(0, 0, 100, 100), {"page": 1})
        self.assertEqual([label["parsed_id"] for label in labels], ["N228ZC01", "N228ZC02"])
        self.assertEqual([label["source_ref"]["bbox"] for label in labels],
                         [[10, 10, 18, 40], [10, 42, 18, 72]])

    def test_native_labels_leave_a_three_word_group_for_an_explicit_limit(self):
        words = [
            {"text": "N201", "bbox_pt": [10, 10, 18, 20], "line": [1, 0]},
            {"text": "ZC01", "bbox_pt": [20, 10, 28, 20], "line": [1, 0]},
            {"text": "(16)", "bbox_pt": [30, 10, 38, 20], "line": [1, 0]},
        ]
        config = {"id_pattern": r"(?P<label>N\d+ZC\d+)\((?P<count>\d+)\)"}
        self.assertEqual(native_labels(words, config, None, box(0, 0, 100, 100), {"page": 1}), [])
        label, = native_labels(words, {**config, "max_words_per_label": 3}, None,
                               box(0, 0, 100, 100), {"page": 1})
        self.assertEqual((label["parsed_id"], label["plan_count"]), ("N201ZC01", 16))

    def test_outlined_text_groups_adjacent_cubic_glyphs_in_drawing_order(self):
        loop = [["c", (0, 4), (0, 0), (3, 0), (3, 4)], ["c", (3, 4), (3, 8), (0, 8), (0, 4)]]
        shapes = {"K": loop, "7": [["l", (0, 0), (3, 0)], ["l", (3, 0), (1, 8)], ["l", (1, 8), (0, 0)]],
                  "9": [["l", (0, 0), (3, 0)], ["l", (3, 0), (3, 8)], ["l", (3, 8), (0, 0)]]}
        paths = []
        for seqno, (glyph, x, y) in enumerate([
            ("K", 10, 10), ("7", 14, 9.8), ("K", 29, 10), ("9", 33, 10), ("K", 10, 24), ("9", 14, 24),
        ]):
            outline = [[op, *((x + dx, y + dy) for dx, dy in points)] for op, *points in shapes[glyph]]
            paths.append(path(seqno, "f", outline))
        bounds = [0, 0, 60, 45]
        region = {"region_id": "roof", "page": 1, "bounds_pt": bounds, "group_id": "INV-A",
                  "module": {"size_pt": [2, 4], "stroke": [0, 0, 0], "size_tolerance_pt": .1},
                  "cable": {"encoding": "filled-triangles", "fill": [[0, 0, 0]], "width_range": [0, 2],
                            "min_span": 1, "join_tolerance": .1},
                  "label": {"style": "outlined_text", "id_pattern": r"(K[79])", "glyph_height_pt": [5, 9],
                            "baseline_tolerance_pt": .4, "character_gap_pt": 2,
                            "match_distance_pt": 6, "match_margin_pt": 1}}
        atlas = []
        labels = region_labels({"page": 1, "paths": paths[::-1]}, region, bounds, atlas, .01)
        self.assertCountEqual([label["source_ref"]["seqnos"] for label in labels], [[0, 1], [2, 3], [4, 5]])
        self.assertEqual(len(atlas), 3)
        glyph_map = {entry["id"]: {0: "K", 1: "7", 3: "9"}[entry["seqno"]] for entry in atlas}
        routes = [{"source_polyline_pt": coords, "source_ref": {"seqnos": [index + 10]}}
                  for index, coords in enumerate(([(8, 19), (18, 19)], [(27, 19), (37, 19)], [(8, 33), (18, 33)]))]
        issues = []
        matched = associate_labels({"page": 1, "labels": labels, "routes": routes, "calibration": region},
                                   glyph_map, issues)
        self.assertEqual(issues, [])
        self.assertEqual([matched[index][0]["parsed_id"] for index in range(3)], ["K7", "K9", "K9"])
        self.assertEqual([matched[index][0]["group_id"] for index in range(3)], ["INV-A"] * 3)

    def test_profile_can_exclude_a_reviewed_non_module_outline_by_source(self):
        with pymupdf.open() as doc:
            page = doc.new_page(width=100, height=100)
            page.draw_rect((10, 10, 30, 20))
            page.draw_rect((40, 10, 60, 20))
            for x in range(41, 59):
                page.draw_line((x, 12), (x + 1, 13))
                page.draw_line((x, 16), (x + 1, 15))
            drawing = pdf_page(page, detailed=True)
        region = {
            "region_id": "P1R1", "page": 1, "bounds_pt": [0, 0, 100, 100],
            "module": {"size_pt": [20, 10], "size_tolerance_pt": .01, "stroke": [0, 0, 0],
                       "exclude_outlines": [{"seqnos": [1], "reason": "Roof opening marked in the source"}]},
            "cable": {"encoding": "filled-triangles", "fill": [[0, 0, 0]], "width_range": [0, 2],
                      "min_span": 1, "join_tolerance": .1},
            "label": {"style": "native_text", "id_pattern": r"(Q\d+)",
                      "match_distance_pt": 5, "match_margin_pt": 1},
        }
        exclusions = region["module"].pop("exclude_outlines")
        prepared = prepare_region(drawing, {}, region, 0, [], .1)
        self.assertEqual(len(prepared["modules"]), 2)
        marked, = prepared["crosshatched_component_candidates"]
        self.assertEqual(marked["source_ref"]["seqnos"], [1])
        region["module"]["exclude_outlines"] = exclusions
        prepared = prepare_region(drawing, {}, region, 0, [], .1)
        self.assertEqual([m["source_ref"]["seqnos"] for m in prepared["modules"]], [[0]])
        self.assertEqual(prepared["crosshatched_component_candidates"], [])
        region["module"]["exclude_outlines"][0]["seqnos"] = [2]
        with self.assertRaisesRegex(ValueError, "must match one detected outline"):
            prepare_region(drawing, {}, region, 0, [], .1)

    def test_duplicate_access_row_is_resolved_by_plan_mppt_and_count(self):
        ref = {"page": 2, "bbox": [1, 2, 3, 4], "coordinate_frame": "pdf_display_pt"}
        plan_ref = {"page": 1, "bbox": [5, 6, 7, 8], "coordinate_frame": "pdf_display_pt"}

        def label(sid, mppt):
            return {"string_id": sid, "group_id": "QA07", "source_ref": plan_ref,
                    "count_claims": [{"count": 14, "source_ref": plan_ref}],
                    "electrical_assignment": {"status": "confirmed", "mppt": mppt, "claims": []}}

        def row(mppt, terminal):
            return {"string_id": "QA07-03", "group_id": "QA07", "mppt": mppt, "terminal": terminal,
                    "count": 14, "source_ref": ref, "count_source_ref": ref,
                    "mppt_source_ref": ref, "terminal_source_ref": ref, "access_block_ref": ref}

        manifest = {"source": {}, "unresolved": [],
                    "labels": [label("QA07-02", "MPPT2"), label("QA07-03", "MPPT3")]}
        attach_pdf_access(manifest, {"page": 2, "unresolved": [], "inverters": [
            {"inverter_id": "QA07", "source_refs": [ref]}], "mppt_inventory": [],
            "rows": [row("MPPT2", "3"), row("MPPT3", "5")]})
        self.assertEqual([l["electrical_assignment"]["mppt"] for l in manifest["labels"]], ["MPPT2", "MPPT3"])
        self.assertEqual([l["electrical_assignment"]["status"] for l in manifest["labels"]], ["confirmed", "confirmed"])
        self.assertEqual(manifest["unresolved"], [])

    def test_exact_string_has_priority_over_fallback_in_either_order(self):
        table_row = {"string_id": "QA01-01", "group_id": "QA01", "mppt": "MPPT1", "terminal": "7",
                     "source_ref": {"page": 2, "bbox": [1, 2, 3, 4]}}
        for ids in (("QA01-02", "QA01-01"), ("QA01-01", "QA01-02")):
            with self.subTest(ids=ids):
                labels = {sid: {"string_id": sid, "group_id": "QA01", "source_ref": {"page": 1}} for sid in ids}
                labels["QA01-02"]["electrical_assignment"] = {"mppt": "MPPT1", "claims": []}
                manifest = {"source": {}, "unresolved": [], "labels": list(labels.values())}
                attach_pdf_access(manifest, {"page": 2, "unresolved": [], "rows": [table_row]})

                exact = labels["QA01-01"]["electrical_assignment"]
                fallback = labels["QA01-02"]["electrical_assignment"]
                self.assertEqual((exact["status"], exact["terminal"]), ("confirmed", "7"))
                self.assertEqual((fallback["status"], fallback["terminal"]), ("conflict", None))
                issue, = manifest["unresolved"]
                self.assertEqual(issue["string_id"], "QA01-02")
                self.assertEqual(issue["access_table_candidates"], [table_row])

    def test_two_fallback_strings_cannot_confirm_the_same_row(self):
        table_row = {"string_id": "QA01-01", "group_id": "QA01", "mppt": "MPPT1", "terminal": "7",
                     "source_ref": {"page": 2, "bbox": [1, 2, 3, 4]}}
        labels = [{"string_id": sid, "group_id": "QA01", "source_ref": {"page": 1},
                   "electrical_assignment": {"mppt": "MPPT1", "claims": []}}
                  for sid in ("QA01-02", "QA01-03")]
        manifest = {"source": {}, "unresolved": [], "labels": labels}
        attach_pdf_access(manifest, {"page": 2, "unresolved": [], "rows": [table_row]})

        self.assertEqual([(label["electrical_assignment"]["status"], label["electrical_assignment"]["terminal"])
                          for label in labels], [("conflict", None), ("conflict", None)])
        self.assertEqual([issue["access_table_candidates"] for issue in manifest["unresolved"]], [[table_row], [table_row]])

    def test_glyph_runs_captures_configured_suffix(self):
        def glyph(seq, x):
            return {"seqno": seq, "type": "f", "fill": (0, 0, 0),
                    "items": [["l", [x, 10], [x + 2, 10]]],
                    "bbox_pt": [x, 10, x + 2, 15]}

        dash = {"seqno": 6, "type": "f", "fill": (0, 0, 0), "items": [["l", [0, 0], [1, 0]]] * 4,
                "bbox_pt": [20, 10, 22, 10.4]}
        paths = [glyph(i, x) for i, x in enumerate((10, 12, 14, 16, 18), 1)] + [dash]
        paths += [glyph(i, x) for i, x in enumerate((23, 25, 27, 29), 7)]
        config = {"dash_width_pt": [2, 2.1], "dash_max_height_pt": .5, "glyph_height_pt": [3, 7],
                  "prefix_glyphs": 5, "serial_glyphs": [1, 2], "suffix_glyphs": 2,
                  "reach_pt": 20, "baseline_tolerance_pt": 2}
        run, = glyph_runs(paths, config, [0, 0, 100, 100], {(0, 0, 0)})
        self.assertEqual([path["seqno"] for path in run], [1, 2, 3, 4, 5, 6, 7, 8, 9, 10])

    def test_filled_glyph_run_accepts_a_centered_dash_without_mixing_alignments(self):
        def letter(number, x, y):
            return {"seqno": number, "type": "f", "fill": (0, 0, 0), "items": [],
                    "bbox_pt": [x, y, x + 2, y + 8]}

        dash = {"seqno": 4, "type": "f", "fill": (0, 0, 0), "items": [["l", [0, 0], [1, 0]]] * 4,
                "bbox_pt": [19, 13.8, 21, 14.2]}
        before = [letter(number, x, 10) for number, x in enumerate((10, 13, 16), 1)]
        config = {"dash_width_pt": [2, 2.1], "dash_max_height_pt": .5, "glyph_height_pt": [7, 9],
                  "prefix_glyphs": 3, "serial_glyphs": [1, 2], "reach_pt": 20, "baseline_tolerance_pt": 1}
        for after_top, expected in ((10, [[1, 2, 3, 4, 5]]), (13.8, [])):
            with self.subTest(after_top=after_top):
                paths = [*before, dash, letter(5, 22, after_top)]
                runs = glyph_runs(paths, config, [0, 0, 100, 100], {(0, 0, 0)})
                self.assertEqual([[item["seqno"] for item in run] for run in runs], expected)

    def test_pdf_label_pattern_reads_optional_count_suffix(self):
        token = "QA01-01(14)"
        glyph_map = {f"G{i}": char for i, char in enumerate(token, 1)}
        region = {
            "page": 1,
            "routes": [{"source_ref": {"page": 1}, "source_polyline_pt": [[0, 0], [10, 0]]}],
            "labels": [{"glyphs": list(glyph_map), "dash_seqno": 1,
                        "source_ref": {"page": 1, "seqnos": [1], "bbox": [0, -1, 5, 1]}}],
            "calibration": {"label": {"match_distance_pt": 5, "match_margin_pt": 1}},
        }
        issues = []
        matched = associate_labels(region, glyph_map, issues)
        label, = matched[0]
        self.assertEqual(label["parsed_id"], "QA01-01")
        self.assertEqual(label["plan_count"], 14)
        self.assertEqual(issues, [])

    def test_pdf_plan_count_without_mppt_is_recorded_as_count_claim(self):
        token = "QA01-01(2)"
        glyph_map = {f"G{i}": char for i, char in enumerate(token, 1)}
        region = {
            "page": 1, "roof": None, "bounds_pt": [0, 0, 20, 20],
            "unrotated_to_display": [1, 0, 0, 1, 0, 0], "offset_x_pt": 0, "page_height_pt": 20,
            "source_module_count": 0, "modules": [],
            "routes": [{"source_ref": {"page": 1, "seqnos": [10]}, "source_polyline_pt": [[0, 0], [10, 0]],
                        "source_polyline_xy": [[0, 0], [10, 0]], "source_color": [0, 0, 0],
                        "ordered_module_ids": ["a", "b"]}],
            "labels": [{"glyphs": list(glyph_map), "dash_seqno": 1,
                        "source_ref": {"page": 1, "seqnos": [1], "bbox": [0, -1, 5, 1]}}],
            "unresolved": [],
            "calibration": {"label": {"match_distance_pt": 5, "match_margin_pt": 1}},
        }
        manifest = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [region]}, glyph_map)
        label, = manifest["labels"]
        self.assertEqual(label["expected_count"], 2)
        self.assertEqual(label["count_claims"], [
            {"count": 2, "label_text": token, "source_ref": label["source_ref"]}
        ])
        self.assertNotIn("electrical_assignment", label)

    def test_module_outlines_accept_rotated_quads_and_multiple_strokes(self):
        def quad(seq, stroke, corners):
            xs, ys = zip(*corners)
            return {"seqno": seq, "type": "s", "stroke": stroke, "fill": None,
                    "items": [["qu", *corners]], "bbox_pt": [min(xs), min(ys), max(xs), max(ys)]}
        paths = [quad(1, [1, 0, 0], [(10, 10), (30, 10), (30, 20), (10, 20)]),
                 quad(2, [0, 1, 0], [(30, 10), (40, 10), (40, 30), (30, 30)]),
                 {"seqno": 3, "type": "s", "stroke": [0, 0, 1], "fill": None,
                  "items": [["re", [50, 10, 70, 20], 1]], "bbox_pt": [50, 10, 70, 20]},
                 quad(4, [1, 0, 0], [(40, 40), (56, 52), (50, 60), (34, 48)]),
                 quad(5, [0, 1, 0], [(30.0001, 10), (30, 20), (10, 20), (10, 10)])]
        module = {"size_pt": [20, 10], "size_tolerance_pt": .01,
                  "strokes": [[1, 0, 0], [0, 1, 0], [0, 0, 1]]}
        outlines = module_outlines(paths, module, [0, 0, 100, 100])
        self.assertEqual([seqs for _, seqs, _ in outlines], [[1, 5], [2], [3], [4]])

    def test_pdf_label_pattern_accepts_digit_leading_string_id(self):
        token = "3AB01-1"
        glyph_map = {f"G{i}": char for i, char in enumerate(token, 1)}
        region = {
            "page": 1,
            "routes": [{"source_ref": {"page": 1}, "source_polyline_pt": [[0, 0], [10, 0]]}],
            "labels": [{"glyphs": list(glyph_map), "dash_seqno": 1,
                        "source_ref": {"page": 1, "bbox": [0, -1, 5, 1]}}],
            "calibration": {"label": {"match_distance_pt": 5, "match_margin_pt": 1}},
        }
        issues = []
        matched = associate_labels(region, glyph_map, issues)
        label, = matched[0]
        self.assertEqual(label["parsed_id"], token)
        self.assertEqual(issues, [])

    def test_pdf_label_count_resolves_near_tie_only_with_exclusive_paths(self):
        region = {
            "page": 1,
            "routes": [
                {"source_ref": {"page": 1, "seqnos": [i]},
                 "source_polyline_pt": [[0, y], [10, y]], "ordered_module_ids": modules}
                for i, y, modules in ((1, 9, ["a", "b"]), (2, 11, ["c", "d", "e"]), (3, 11.4, ["f"]))
            ],
            "labels": [{"native": True, "parsed_id": "A-1", "plan_count": 3, "label_text": "A-1(3)",
                        "source_ref": {"page": 1, "bbox": [3, 9, 5, 11]}}],
            "calibration": {"label": {"match_distance_pt": 6, "match_margin_pt": 1}},
        }
        issues = []
        matched = associate_labels(region, {}, issues)
        label, = matched[1]
        self.assertEqual(label["parsed_id"], "A-1")
        self.assertEqual(label["match_evidence"]["method"], "unique_nearby_declared_count")
        self.assertEqual([c["member_count"] for c in label["match_evidence"]["candidates"]], [2, 3, 1])
        self.assertFalse(issues)

        # Two exact counts leave the label unresolved, including a third path outside the former top two.
        region["routes"][2]["ordered_module_ids"] = ["f", "g", "h"]
        self.assertFalse(associate_labels(region, {}, issues))
        self.assertEqual(len(issues[-1]["candidate_paths"]), 3)

        region["routes"][2]["ordered_module_ids"] = ["a"]
        self.assertFalse(associate_labels(region, {}, issues))

        # A competing label with a direct unique match reserves the route.
        region["routes"].pop()
        region["labels"].append({"native": True, "parsed_id": "A-2", "label_text": "A-2",
                                 "source_ref": {"page": 1, "bbox": [3, 10.9, 5, 11.1]}})
        matched = associate_labels(region, {}, issues)
        self.assertEqual([row["parsed_id"] for row in matched[1]], ["A-2"])
        self.assertIn("A-1", issues[-1]["label_text"])

    def test_label_uses_a_unique_unclaimed_route_by_declared_count(self):
        region = {
            "page": 1,
            "routes": [{"source_ref": {"page": 1, "seqnos": [1]},
                        "source_polyline_pt": [[0, 0], [10, 0]], "ordered_module_ids": ["a", "b"]}],
            "labels": [{"native": True, "parsed_id": "A-1", "plan_count": 2, "label_text": "A-1(2)",
                        "source_ref": {"page": 1, "bbox": [3, 6, 5, 8]}}],
            "calibration": {"label": {"match_distance_pt": 5, "match_margin_pt": 2}},
        }
        issues = []
        label, = associate_labels(region, {}, issues)[0]
        self.assertEqual(label["match_evidence"]["method"], "unique_unclaimed_declared_count")
        self.assertFalse(issues)

        # The declared count has to agree with the route.
        region["labels"][0].update(plan_count=3, label_text="A-1(3)")
        issues = []
        self.assertFalse(associate_labels(region, {}, issues))
        self.assertEqual(issues[-1]["label_text"], "A-1(3)")

        # A route reserved by a directly matching label stays out of reach here.
        region["labels"] = [
            {"native": True, "parsed_id": "A-2", "plan_count": 2, "label_text": "A-2(2)",
             "source_ref": {"page": 1, "bbox": [3, -1, 5, 1]}},
            {"native": True, "parsed_id": "A-1", "plan_count": 2, "label_text": "A-1(2)",
             "source_ref": {"page": 1, "bbox": [3, 6, 5, 8]}},
        ]
        issues = []
        matched = associate_labels(region, {}, issues)
        self.assertEqual([row["parsed_id"] for row in matched[0]], ["A-2"])
        self.assertEqual(issues[-1]["label_text"], "A-1(2)")

    def test_label_uses_unique_bbox_when_the_center_is_outside_match_reach(self):
        region = {
            "page": 1,
            "routes": [
                {"source_ref": {"page": 1, "seqnos": [1]},
                 "source_polyline_pt": [[0, 0], [10, 0]], "ordered_module_ids": ["a", "b"]},
                {"source_ref": {"page": 1, "seqnos": [2]},
                 "source_polyline_pt": [[0, 2.2], [10, 2.2]], "ordered_module_ids": ["c"]},
            ],
            "labels": [{"native": True, "parsed_id": "A-1", "label_text": "A-1",
                        "source_ref": {"page": 1, "seqnos": [3], "bbox": [3, -6, 5, 1]}}],
            "calibration": {"label": {"match_distance_pt": 1, "match_margin_pt": 1}},
        }
        issues = []
        matched = associate_labels(region, {}, issues)
        reading, = matched[0]
        self.assertEqual(reading["match_evidence"]["method"], "unique_bbox")
        self.assertEqual(reading["match_evidence"]["candidates"][0]["distance_pt"], 0)
        self.assertFalse(issues)

        region["routes"][1]["source_polyline_pt"] = [[0, 1.5], [10, 1.5]]
        issues = []
        self.assertFalse(associate_labels(region, {}, issues))
        self.assertEqual(issues[-1]["reason"], "pdf_label_route_match")

        region["routes"][1]["source_polyline_pt"] = [[0, 2.2], [10, 2.2]]
        region["labels"][0].update(plan_count=2, label_text="A-1(2)")
        region["routes"][0]["ordered_module_ids"] = ["a"]
        issues = []
        self.assertFalse(associate_labels(region, {}, issues))
        self.assertEqual(issues[-1]["reason"], "pdf_label_route_match")

    def test_external_label_requires_one_unclaimed_cable_and_matching_count(self):
        route = {"source_ref": {"page": 1, "seqnos": [10]}, "source_polyline_pt": [[44, 0], [44, 20]],
                 "ordered_module_ids": ["a", "b"]}
        label = {"label_text": "AB01-02-MTTP3-02", "source_ref": {"page": 1, "bbox": [0, 8, 36, 12]}}
        region = {"page": 1, "routes": [route], "labels": [label],
                  "calibration": {"label": {"style": "fragmented_three_dashes", "match_distance_pt": 12,
                                            "match_margin_pt": 1}}}
        issues = []
        matched = associate_labels(region, {}, issues)
        self.assertFalse(issues)
        reading, = matched[0]
        self.assertEqual(reading["parsed_id"], "AB01-02")
        self.assertEqual(reading["match_evidence"]["method"], "unique_bbox_declared_count")
        self.assertEqual(reading["match_evidence"]["candidates"][0]["distance_pt"], 8)

        for routes in ([{**route, "ordered_module_ids": ["a"]}], [{**route, "ambiguous_crossings": [1]}],
                       [{**route, "source_polyline_pt": [[50, 0], [50, 20]]}],
                       [route, {**route, "source_polyline_pt": [[45, 0], [45, 20]], "ordered_module_ids": ["c"]}]):
            self.assertFalse(associate_labels({**region, "routes": routes}, {}, []))
        region["labels"].append({**label, "label_text": "AB01-03-MTTP3-02"})
        self.assertFalse(associate_labels(region, {}, issues))
        self.assertEqual(len(issues), 2)
        region["labels"][1]["source_ref"] = {"page": 1, "bbox": [42, 8, 46, 12]}
        matched = associate_labels(region, {}, issues)
        self.assertEqual([item["parsed_id"] for item in matched[0]], ["AB01-03"])
        self.assertEqual(issues[-1]["label_text"], label["label_text"])

    def test_endpoint_chain_keeps_crossing_separate_and_reports_branch(self):
        pairs = [((1, 10), (9, 10)), ((9, 10), (21, 10)), ((15, 2), (15, 18))]
        paths = []
        for seq, (start, end) in enumerate(pairs, 1):
            items = strip(start, end)
            paths.extend([path(seq * 2, "f", items[:3]), path(seq * 2 + 1, "f", items[3:])])
        result = recover(paths, "filled-triangles")
        self.assertEqual(result["unresolved"], [])
        self.assertCountEqual([sorted(p["seqnos"]) for p in result["candidates"]], [[2, 3, 4, 5], [6, 7]])
        self.assertEqual(result["candidates"][0]["page"], 4)

        branch = strip((9, 10), (9, 22))
        result = recover([*paths, path(8, "f", branch[:3]), path(9, "f", branch[3:])], "filled-triangles")
        candidate, = result["candidates"]
        self.assertEqual(candidate["seqnos"], [6, 7])
        issue, = result["unresolved"]
        self.assertEqual(issue["reason"], "endpoint_branch_or_loop")
        self.assertEqual(issue["seqnos"], [2, 3, 4, 5, 8, 9])

    def test_ribbon_follows_its_turn_and_preserves_disjoint_seam(self):
        turn = strip((10, 10), (1, 10)) + strip((10, 10), (10, 19))
        disjoint = strip((35, 15), (35, 20)) + strip((48, 15), (48, 20))
        result = recover([path(2, "fs", turn), path(3, "fs", disjoint)], "filled-stroked-ribbons")
        candidate, = result["candidates"]
        self.assertEqual(candidate["points_pt"], [(1, 10), (10, 10), (10, 19)])
        self.assertEqual(candidate["seqnos"], [2])
        issue, = result["unresolved"]
        self.assertEqual((issue["seqnos"], issue["reason"]), ([3], "ribbon_seam"))

    def test_paths_crossing_the_calibrated_bounds_are_reported(self):
        result = recover([path(10, "fs", strip((5, 10), (70, 10)))], "filled-stroked-ribbons")
        self.assertEqual(result["candidates"], [])
        issue, = result["unresolved"]
        self.assertEqual((issue["seqnos"], issue["reason"]), ([10], "clipped_by_bounds"))
        self.assertEqual(issue["bbox_pt"][0] < 0 or issue["bbox_pt"][2] > 60, True)

    def test_clipped_band_reports_bounds_and_marks_geometry_partial(self):
        page = {"page": 4, "display_bbox_pt": [0, 0, 60, 60], "words": [],
                "unrotated_to_display": [1, 0, 0, 1, 0, 0],
                "paths": [{"seqno": 1, "type": "s", "items": [["re", [5, 3, 7, 11]]], "bbox_pt": [5, 3, 7, 11],
                           "stroke": [0, 0, 0], "fill": None},
                          path(3, "fs", strip((1, 7), (70, 7)))]}
        region = {"page": 4, "region_id": "P4R1", "bounds_pt": page["display_bbox_pt"],
                  "module": {"size_pt": [2, 8], "stroke": [0, 0, 0], "size_tolerance_pt": .1},
                  "cable": {"encoding": "filled-stroked-ribbons", "fill": [[0, 0, 0]],
                            "width_range": [.8, 1.2], "min_span": 3, "join_tolerance": .3},
                  "label": {"style": "native_text", "id_pattern": "(S[0-9]+)"}}
        prepared = prepare_region(page, {"file": "fixture.pdf"}, region, 0, [], .1)
        clipped, = [issue for issue in prepared["unresolved"] if issue.get("reason") == "clipped_by_bounds"]
        self.assertEqual(clipped["source_ref"]["reason"], "clipped_by_bounds")
        self.assertIn("bbox_pt", clipped["description"])
        self.assertIn("Widen the region", clipped["description"])
        manifest = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [prepared]}, {})
        self.assertEqual(manifest["source"]["geometry_completeness"], "partial")

    def test_diagonal_filled_cable_crossing_bounds_is_reported_not_dropped(self):
        result = recover([path(10, "fs", strip((-10, -10), (30, 30)))], "filled-stroked-ribbons")
        self.assertEqual(result["candidates"], [])
        issue, = result["unresolved"]
        self.assertEqual((issue["seqnos"], issue["reason"]), ([10], "clipped_by_bounds"))

    def test_diagonal_filled_triangle_half_crossing_bounds_is_reported(self):
        result = recover([path(10, "f", strip((-10, -10), (30, 30))[:3])], "filled-triangles")
        self.assertEqual(result["candidates"], [])
        issue, = result["unresolved"]
        self.assertEqual((issue["seqnos"], issue["reason"]), ([10], "clipped_by_bounds"))

    def test_multi_strip_ribbon_crossing_bounds_uses_per_strip_width(self):
        turn = path(15, "fs", strip((5, 10), (40, 10)) + strip((40, 10), (70, 40)))
        result = recover([turn], "filled-stroked-ribbons")
        self.assertEqual(result["candidates"], [])
        issue, = result["unresolved"]
        self.assertEqual((issue["seqnos"], issue["reason"]), ([15], "clipped_by_bounds"))

    def test_large_filled_region_crossing_bounds_is_not_reported_as_a_cable(self):
        blob = path(10, "f", [["l", [-10, -10], [40, -10]], ["l", [40, -10], [40, 40]],
                               ["l", [40, 40], [-10, 40]], ["l", [-10, 40], [-10, -10]]])
        result = recover([blob], "filled-triangles")
        self.assertEqual((result["candidates"], result["unresolved"]), ([], []))

    def test_glyph_ids_follow_the_glyph_content(self):
        def rectangle(seq, width, height):
            x, y = 10, 10
            return path(seq, "f", [
                ["l", [x, y], [x + width, y]],
                ["l", [x + width, y], [x + width, y + height]],
                ["l", [x + width, y + height], [x, y + height]],
                ["l", [x, y + height], [x, y]],
            ])

        atlas = []
        first = record_glyph(rectangle(1, 2, 8), 1, atlas, .25)
        second = record_glyph(rectangle(2, 2, 8), 1, atlas, .25)
        third = record_glyph(rectangle(3, 8, 8), 1, atlas, .25)
        self.assertEqual(first, second)
        self.assertNotEqual(first, third)
        self.assertEqual(len(atlas), 2)
        self.assertTrue(first.startswith("G"))

    def test_repeated_outline_label_keeps_two_physical_cables(self):
        routes = []
        labels = []
        for seq, y, fill in [(11, 10, [1, 0, 1]), (22, 25, [1, 1, 0])]:
            points = [[1, y], [20, y]]
            routes.append({
                "source_ref": {"page": 4, "seqnos": [seq]}, "source_color": fill,
                "source_polyline_pt": points, "source_polyline_xy": points,
                "ordered_module_ids": [f"{seq}-1", f"{seq}-2"],
            })
            labels.append({"glyphs": ["G01", "G02", "G03", "G04", "G03"], "dash_seqno": seq + 3,
                           "source_ref": {"page": 4, "seqnos": [seq + 3], "bbox": [5, y - 4, 8, y - 1]}})
        region = {
            "page": 4, "roof": "fixture", "bounds_pt": [0, 0, 100, 100],
            "unrotated_to_display": [1, 0, 0, 1, 0, 0], "offset_x_pt": 0, "page_height_pt": 100,
            "source_module_count": 0, "modules": [], "routes": routes, "labels": labels, "unresolved": [],
            "calibration": {"label": {"match_distance_pt": 5, "match_margin_pt": 4}},
        }
        manifest = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [region]},
                                  {"G01": "N", "G02": "0", "G03": "1", "G04": "-"})
        self.assertEqual([l["label_text"] for l in manifest["labels"]], ["N01-1", "N01-1"])
        self.assertEqual(len({l["string_id"] for l in manifest["labels"]}), 2)
        self.assertTrue(all(l["original_string_id"] == "N01-1" for l in manifest["labels"]))
        self.assertTrue(all(i["reason"] == "duplicate_label" and i["original_string_id"] == "N01-1"
                            for i in manifest["unresolved"]))
        self.assertTrue(all(l["group_id"] is None for l in manifest["labels"]))
        self.assertEqual([r["ordered_module_ids"] for r in manifest["routes"]],
                         [["11-1", "11-2"], ["22-1", "22-2"]])
        self.assertEqual(len(manifest["unresolved"]), 2)
        misread = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [region]},
                                 {"G01": "1", "G02": "0", "G03": "1", "G04": "-"})
        self.assertTrue(all(label["group_id"] is None and label["label_text"] == "101-1"
                            for label in misread["labels"]))
        self.assertTrue(any(issue.get("label_text") == "101-1" for issue in misread["unresolved"]))

    def test_repeated_local_label_does_not_invent_group_from_neighbour_id(self):
        red = [1, 0, 0]
        region = wiring_region([
            {"sid": "S18", "color": red},
            {"sid": "K7", "text": "K7 original", "color": red},
            {"sid": "K7", "text": "K7 original", "color": red},
        ])
        manifest = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [region]}, {})
        self.assertEqual([label["label_text"] for label in manifest["labels"]],
                         ["S18", "K7 original", "K7 original"])
        self.assertTrue(all(label["group_id"] is None for label in manifest["labels"]))
        self.assertEqual([route["source_color"] for route in manifest["routes"]], [red, red, red])
        self.assertEqual([route["ordered_module_ids"] for route in manifest["routes"]],
                         [["M1-1", "M1-2"], ["M2-1", "M2-2"], ["M3-1", "M3-2"]])
        self.assertEqual([route["source_polyline_xy"] for route in manifest["routes"]],
                         [[[1, 10], [20, 10]], [[1, 20], [20, 20]], [[1, 30], [20, 30]]])
        self.assertEqual(len(manifest["unresolved"]), 2)
        for issue, label in zip(manifest["unresolved"], manifest["labels"][1:]):
            self.assertEqual(issue["label_text"], "K7 original")
            self.assertEqual(issue["candidate_group_ids"], [])
            self.assertEqual(issue["string_id"], label["string_id"])
            self.assertEqual(issue["source_ref"], label["source_ref"])
            self.assertEqual(label["source_ref"]["region_id"], "P10R1")
            self.assertEqual(issue["description"],
                             "String label K7 original repeats on separate cable paths.")

    def test_repeated_labels_keep_real_group_candidates_and_conflicts(self):
        red, green, blue = [1, 0, 0], [0, 1, 0], [0, 0, 1]
        region = wiring_region([
            {"sid": "G1-01", "color": red},
            {"sid": "LOCAL9", "color": red, "group_id": "INV-A"},
            {"sid": "S18", "color": red},
            {"sid": "K7", "color": red},
            {"sid": "K7", "color": red},
            {"sid": "G1-02", "color": red},
            {"sid": "G1-02", "color": red},
            {"sid": "H1-01", "color": green},
            {"sid": "H1-02", "color": green},
            {"sid": "H1-02", "color": green},
            {"sid": "LOCAL8", "color": blue, "group_id": "INV-B"},
            {"sid": "LOCAL8", "color": blue, "group_id": "INV-B"},
        ])
        manifest = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [region]}, {})
        labels = {label["string_id"]: label for label in manifest["labels"]}
        issues = {issue["string_id"]: issue for issue in manifest["unresolved"]}
        groups = {
            "K7": (sorted(sid for sid in labels if sid.startswith("K7@")), None, ["G1", "INV-A"]),
            "G1-02": (sorted(sid for sid in labels if sid.startswith("G1-02@")), None, ["G1", "INV-A"]),
            "H1-02": (sorted(sid for sid in labels if sid.startswith("H1-02@")), "H1", ["H1"]),
            "LOCAL8": (sorted(sid for sid in labels if sid.startswith("LOCAL8@")), "INV-B", []),
        }
        for name, (string_ids, expected_group, candidates) in groups.items():
            self.assertEqual(len(string_ids), 2, name)
            for sid in string_ids:
                self.assertEqual(labels[sid]["group_id"], expected_group)
                self.assertEqual(issues[sid]["candidate_group_ids"], candidates)
        self.assertIsNone(labels["S18"]["group_id"])
        self.assertEqual(labels["LOCAL9"]["group_id"], "INV-A")
        candidates = {group for issue in manifest["unresolved"]
                      for group in issue["candidate_group_ids"]}
        self.assertEqual(candidates, {"G1", "INV-A", "H1"})

    def test_segmented_module_outline_requires_closed_sides_of_same_color(self):
        strokes = []
        for seq, a, b, stroke in [
            (1, (2, 3), (6, 3), [1, 0, 0]), (2, (2, 11), (6, 11), [1, 0, 0]),
            (3, (2, 3), (2, 7), [1, 0, 0]), (4, (2, 7), (2, 11), [1, 0, 0]),
            (5, (6, 3), (6, 11), [0, 0, 1]),
        ]:
            strokes.append({**path(seq, "s", [["l", a, b]]), "stroke": stroke})
        self.assertEqual(rectangle_outlines(strokes, [0, 0, 20, 20], [[3.9, 4.1], [7.9, 8.1]]), [])
        strokes[-1]["stroke"] = [1, 0, 0]
        self.assertEqual(rectangle_outlines(strokes, [0, 0, 20, 20], [[3.9, 4.1], [7.9, 8.1]]),
                         [((2, 3, 6, 11), [1, 2, 3, 4, 5])])

    def test_outline_rounds_almost_axis_aligned_sides_before_clipping(self):
        strokes = [
            path(1, "s", [["l", (2, 2.9951), (6, 3.0049)]]),
            path(2, "s", [["l", (2, 11), (6, 11)]]),
            path(3, "s", [["l", (1.9951, 3), (2.0049, 11)]]),
            path(4, "s", [["l", (6, 3), (6, 11)]]),
        ]
        for side in strokes:
            side["stroke"] = [0, 0, 0]
        self.assertEqual(rectangle_outlines(strokes, [2, 3, 6, 11]), [((2, 3, 6, 11), [1, 2, 3, 4])])
        strokes[0]["items"] = [["l", (2, 2.9951), (6, 3.0051)]]
        self.assertEqual(rectangle_outlines(strokes, [2, 3, 6, 11]), [])

    def test_repeated_physical_labels_do_not_share_one_confirmed_pdf_terminal(self):
        ref = {"page": 2, "bbox": [1, 2, 3, 4]}
        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": f"QA01-01@P1-{i}", "group_id": "QA01", "source_ref": {"page": 1, "seqnos": [i]},
             "count_claims": [{"count": 16}], "electrical_assignment": {"mppt": "MPPT1", "claims": []}}
            for i in (10, 20)
        ]}
        attach_pdf_access(manifest, {"page": 2, "unresolved": [], "rows": [{
            "string_id": "QA01-01", "group_id": "QA01", "count": 16, "mppt": "MPPT1", "terminal": "03",
            "source_ref": ref, "count_source_ref": ref, "mppt_source_ref": ref, "terminal_source_ref": ref,
        }]})
        self.assertEqual(len(manifest["unresolved"]), 2)
        self.assertTrue(all(l["electrical_assignment"]["status"] == "conflict"
                            and l["electrical_assignment"]["terminal"] is None for l in manifest["labels"]))

    def test_repeated_physical_labels_can_use_separate_unambiguous_table_rows(self):
        labels = [{"string_id": f"G-1@P{page}", "group_id": "G", "source_ref": {"page": page, "seqnos": [1]},
                   "electrical_assignment": {"status": "confirmed", "mppt": f"MPPT{page}", "claims": []}}
                  for page in (1, 2)]
        rows = [{"string_id": "G-1", "group_id": "G", "mppt": f"MPPT{n}", "terminal": str(n),
                 "source_ref": {"page": 3, "bbox": [n, 10, n + 1, 11]}} for n in (1, 2)]
        manifest = {"source": {}, "unresolved": [], "labels": labels}
        attach_pdf_access(manifest, {"page": 3, "unresolved": [], "rows": rows})
        self.assertEqual([l["electrical_assignment"]["terminal"] for l in labels], ["1", "2"])
        self.assertEqual(manifest["unresolved"], [])

    def test_repeated_pdf_access_rows_confirm_agreeing_fields_and_keep_count_conflicts(self):
        label_ref = {"page": 1, "seqnos": [8]}
        refs = [{"page": page, "bbox": [2, 4, 6, 8]} for page in (2, 3)]
        for counts in ((12, 12), (12, 13)):
            with self.subTest(counts=counts):
                label = {"string_id": "G-1", "group_id": "G", "source_ref": label_ref}
                manifest = {"source": {}, "unresolved": [], "labels": [label]}
                tables = [
                    {"page": ref["page"], "unresolved": [], "rows": [
                        {"string_id": "G-1", "group_id": "G", "mppt": "MPPT2", "terminal": "3",
                         "count": count, "source_ref": ref, "count_source_ref": ref}]}
                    for ref, count in zip(refs, counts)]
                attach_pdf_access(manifest, tables)
                assignment = label["electrical_assignment"]
                self.assertEqual((assignment["status"], assignment["mppt"], assignment["terminal"]),
                                 ("confirmed", "MPPT2", "3"))
                self.assertEqual([claim["source_ref"] for claim in assignment["claims"]], refs)
                if len(set(counts)) > 1:
                    issue, = manifest["unresolved"]
                    self.assertEqual(issue["reason"], "pdf_access_count_conflict")
                    self.assertEqual(issue["source_refs"], refs)
                    self.assertIsNone(label["expected_count"])
                else:
                    self.assertFalse(manifest["unresolved"])

    def test_missing_table_row_preserves_the_mppt_printed_in_the_plan(self):
        ref = {"page": 1, "seqnos": [1]}
        claim = {"mppt": "MPPT1", "source_ref": ref}
        label = {"string_id": "G-1", "group_id": "G", "source_ref": ref,
                 "electrical_assignment": {"status": "confirmed", "mppt": "MPPT1",
                                           "terminal": None, "claims": [claim]}}
        manifest = {"source": {}, "unresolved": [], "labels": [label]}
        attach_pdf_access(manifest, {"page": 2, "unresolved": [], "rows": []})
        self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT1")
        self.assertEqual(label["electrical_assignment"]["claims"], [claim])
        self.assertIn("no corresponding access-table row", manifest["unresolved"][0]["description"])

    def test_unique_table_row_adds_mppt_to_a_plain_plan_label(self):
        ref = {"page": 2, "bbox": [2, 4, 6, 8]}
        label = {"string_id": "UNIT4-11", "group_id": "UNIT4", "source_ref": {"page": 1, "seqnos": [8]}}
        manifest = {"source": {}, "unresolved": [], "labels": [label]}
        attach_pdf_access(manifest, {"page": 2, "unresolved": [], "rows": [{
            "string_id": "UNIT4-11", "group_id": "UNIT4", "count": 12, "mppt": "MPPT7", "terminal": "2",
            "source_ref": ref, "count_source_ref": ref, "mppt_source_ref": ref, "terminal_source_ref": ref,
        }]})
        self.assertEqual(label["electrical_assignment"]["status"], "confirmed")
        self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT7")
        self.assertEqual(label["electrical_assignment"]["claims"][0]["source_ref"], ref)
        self.assertEqual(label["count_claims"], [{"count": 12, "source_ref": ref}])
        self.assertEqual(manifest["unresolved"], [])

    def test_access_table_reads_current_title_and_inverter_pattern(self):
        words = [
            ("直流配置表", 5, 5), ("UNIT4", 12, 10),
            ("MPPT编号", 5, 20), ("MPPT端子编号", 5, 30), ("组串编号", 5, 40), ("组串块数", 5, 50),
            ("MPPT7", 55, 20), ("2", 55, 30), ("11", 55, 40), ("12", 55, 50),
        ]
        page = {
            "page": 2, "display_bbox_pt": [0, 0, 100, 100],
            "words": [{"text": value, "bbox_pt": [x, y, x + 2, y + 2]} for value, x, y in words],
            "paths": [{"fill": (0, 0, 0), "items": [["re", [x, 19, x + .2, 23], 1]]} for x in (48, 62)],
        }
        parsed = parse_access_page(page, [40, 80], 0.5, 0.5, r"UNIT[0-9]+", "直流配置表")
        self.assertEqual(parsed["unresolved"], [])
        row, = parsed["rows"]
        self.assertEqual((row["string_id"], row["mppt"], row["terminal"], row["count"]),
                         ("UNIT4-11", "MPPT7", "2", 12))

        page["words"].append({"text": "3", "bbox_pt": [55.2, 30, 57.2, 32]})
        contested = parse_access_page(page, [40, 80], 0.5, 0.5, r"UNIT[0-9]+", "直流配置表")
        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": "UNIT4-11", "group_id": "UNIT4", "source_ref": {"page": 1, "seqnos": [1]}}
        ]}
        attach_pdf_access(manifest, contested)
        access = manifest["labels"][0]["electrical_assignment"]
        self.assertEqual((access["mppt"], access["terminal"]), ("MPPT7", None))
        self.assertEqual({claim["terminal"] for claim in access["claims"]}, {"2", "3"})
        self.assertTrue(all(claim["terminal_source_ref"]["page"] == 2 for claim in access["claims"]))

    def test_fragmented_three_dashes_requires_the_three_anchors(self):
        def piece(seq, x, y, width, height):
            return {"seqno": seq, "type": "f", "fill": (0, 0, 0),
                    "items": [["l", [x, y], [x + width, y]]] * 4,
                    "bbox_pt": [x, y, x + width, y + height]}

        paths = [
            piece(10, 100, 49.8, 2.8, .4),
            piece(11, 120.25, 46, 2, 8),
            piece(12, 140.25, 46, 2, 8),
            piece(15, 110.25, 46, 2, 8),
            piece(20, 130, 49.8, 2.8, .4),
            piece(30, 190, 49.8, 2.8, .4),
        ]
        paths.sort(key=lambda item: item["seqno"])
        config = {"dash_width_pt": [2, 3], "dash_max_height_pt": .5, "pitch_pt": 10,
                  "glyph_height_pt": 10, "dash_baseline_tolerance_pt": .5}
        runs = list(fragmented_runs(paths, config, [0, 0, 300, 100], {(0, 0, 0)}))
        self.assertEqual(len(runs), 1)
        bins, first = runs[0]
        self.assertEqual(first, 10)
        self.assertEqual([item["seqno"] for item in bins[4]], [10])
        self.assertEqual([item["seqno"] for item in bins[5]], [15])
        self.assertEqual([item["seqno"] for item in bins[7]], [20])
        self.assertEqual([item["seqno"] for item in bins[13]], [30])
        self.assertEqual(list(fragmented_runs([item for item in paths if item["seqno"] != 30],
                                               config, [0, 0, 300, 100], {(0, 0, 0)})), [])
        wrong = [dict(item) for item in paths]
        for item in wrong:
            if item["seqno"] == 20:
                item["bbox_pt"] = [140, 49.8, 142.8, 50.2]
        self.assertEqual(list(fragmented_runs(wrong, config, [0, 0, 300, 100], {(0, 0, 0)})), [])

    def test_fragmented_glyph_parts_share_one_atlas_template(self):
        def rectangle(seq, x, y):
            return {"seqno": seq, "type": "f", "fill": (0, 0, 0),
                    "items": [
                        ["l", [x, y], [x + 2, y]],
                        ["l", [x + 2, y], [x + 2, y + 8]],
                        ["l", [x + 2, y + 8], [x, y + 8]],
                        ["l", [x, y + 8], [x, y]],
                    ],
                    "bbox_pt": [x, y, x + 2, y + 8]}

        atlas = []
        self.assertIsNone(record_fragments([], 1, atlas, .25))
        first = record_fragments([rectangle(1, 10, 10), rectangle(2, 12, 10)], 1, atlas, .25)
        second = record_fragments([rectangle(3, 10, 10), rectangle(4, 12, 10)], 1, atlas, .25)
        self.assertEqual(first, second)
        self.assertEqual(len(atlas), 1)
        self.assertEqual(atlas[0]["uses"], 2)

    def test_pdf_without_independent_module_count_keeps_geometry_complete(self):
        def region(count):
            return {"page": 1, "roof": None, "bounds_pt": [0, 0, 10, 10],
                    "unrotated_to_display": [1, 0, 0, 1, 0, 0], "offset_x_pt": 0,
                    "page_height_pt": 10, "source_module_count": count, "modules": [],
                    "routes": [], "labels": [], "unresolved": [],
                    "calibration": {"label": {}}}

        complete = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [region(None)]}, {})
        self.assertEqual(complete["source"]["geometry_completeness"], "complete")
        self.assertEqual(complete["unresolved"], [])
        mismatch = build_manifest({"source": {"file": "fixture.pdf"}, "regions": [region(1)]}, {})
        self.assertEqual(mismatch["source"]["geometry_completeness"], "partial")


if __name__ == "__main__":
    unittest.main()
