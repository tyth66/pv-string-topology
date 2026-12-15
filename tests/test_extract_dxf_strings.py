#!/usr/bin/env python3
"""Exercise DXF extraction from an actual file through the CLI."""
from argparse import Namespace
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import ezdxf
from shapely.geometry import LineString, Point, box

from pv_topology.extract.discovery import cad_candidates
from pv_topology.extract.cad.segmented import scan, trace
from pv_topology.extract.cad.strings import match_routes
from pv_topology.topology.compile import compile_manifest
from pv_topology.workflow.pipeline import _coverage
from pv_topology.workflow.units import _drawing_document, _read_last_drawing, build_units
from pv_topology.extract.access.region import read_region_access


def _labels(*specs):
    return [(Point(x, y), {"string_id": string_id, "expected_count": count,
                           "source_ref": {"layout": "Model", "layer": "labels",
                                          "entity_handles": [string_id]}})
            for string_id, (x, y), count in specs]


class DxfExtractionTests(unittest.TestCase):
    def test_segmented_order_follows_passage_when_an_earlier_wire_leg_misses_the_panel(self):
        modules = [("A", box(0, 0, 20, 4)), ("B", box(23, 0, 43, 4))]
        points = [(10, 4.1), (22, 4.1), (23, 2), (43, 2), (44, -2), (1, -2), (1, 5)]
        segments = list(zip(points, points[1:]))
        labels = [(Point(points[0]), {"string_id": "S1"})]
        args = Namespace(join_tolerance=.01, min_intersection=1, max_center_offset=10,
                         min_members=2, match_distance=1, match_margin=.1)
        issues = []
        route, = trace(modules, labels, segments, list("abcdef"), args, issues)
        self.assertEqual(issues, [])
        self.assertEqual(route["ordered_module_ids"], ["B", "A"])

    def test_polyline_uses_the_center_crossing_when_the_same_panel_is_crossed_twice(self):
        modules = [("first_box", box(5, 10, 7, 18)), ("second_box", box(11, 3, 13, 11))]
        wire = LineString([(1, 10.5), (18, 10.5), (18, 14), (2, 14)])
        labels = [(Point(5, 10.5), {"string_id": "S1", "expected_count": 2})]
        issues = []
        route, = match_routes(modules, [("wire", wire)], [], labels, None, issues)
        self.assertEqual(issues, [])
        self.assertEqual(route["ordered_module_ids"], ["second_box", "first_box"])

    def test_margin_only_ambiguity_binds_to_the_free_nearest_label(self):
        modules = [("A", box(0, -5, 10, 5)), ("B", box(20, -5, 30, 5)), ("C", box(35, 28, 45, 38))]
        wires = [("P", LineString([(-5, 0), (45, 0)])), ("Q", LineString([(40, 25), (40, 35)]))]
        labels = _labels(("A-01", (0, 15), 2), ("B-01", (40, 19), 1))
        issues = []
        routes = match_routes(modules, wires, [], labels, None, issues,
                              label_distance=100, label_margin=5)
        self.assertEqual(issues, [])
        routed = {route["string_id"]: route for route in routes}
        self.assertEqual(sorted(routed), ["A-01", "B-01"])
        self.assertEqual(routed["A-01"]["status"], "inferred")
        self.assertEqual(routed["A-01"]["ordered_module_ids"], ["A", "B"])
        self.assertEqual(routed["A-01"]["source_line_handle"], "P")
        self.assertEqual(routed["A-01"]["source_polyline_xy"], [(-5.0, 0.0), (45.0, 0.0)])
        self.assertIn("inferred", routed["A-01"]["trace_evidence"][1])
        self.assertEqual(routed["B-01"]["status"], "traced")
        self.assertEqual(routed["B-01"]["ordered_module_ids"], ["C"])

    def test_pending_paths_that_share_a_nearest_label_stay_unresolved(self):
        modules = [("A", box(0, -5, 10, 5)), ("B", box(20, -5, 30, 5)), ("C", box(35, 28, 45, 38)),
                   ("D", box(0, -45, 10, -35)), ("E", box(20, -45, 30, -35))]
        wires = [("P", LineString([(-5, 0), (45, 0)])),
                 ("P2", LineString([(-5, -40), (45, -40)])),
                 ("Q", LineString([(40, 25), (40, 35)]))]
        labels = _labels(("A-01", (0, 15), 2), ("B-01", (40, 19), 1))
        issues = []
        routes = match_routes(modules, wires, [], labels, None, issues,
                              label_distance=100, label_margin=5)
        self.assertEqual({route["string_id"] for route in routes}, {"B-01"})
        ambiguous = [issue for issue in issues
                     if issue["description"].endswith("has no unique nearby label.")]
        self.assertEqual({issue["candidate_paths"][0]["source_line_handle"] for issue in ambiguous},
                         {"P", "P2"})

    def test_pending_path_stays_unresolved_when_its_nearest_label_is_already_claimed(self):
        modules = [("A", box(0, -5, 10, 5)), ("B", box(20, -5, 30, 5)), ("C", box(35, 28, 45, 38)),
                   ("H", box(-5, 32, 5, 42)), ("I", box(-5, 44, 5, 54))]
        wires = [("P", LineString([(-5, 0), (45, 0)])),
                 ("Q1", LineString([(0, 30), (0, 50)])),
                 ("Q2", LineString([(40, 25), (40, 35)]))]
        labels = _labels(("A-01", (0, 15), 2), ("B-01", (40, 19), 1))
        issues = []
        routes = match_routes(modules, wires, [], labels, None, issues,
                              label_distance=100, label_margin=5)
        routed = {route["string_id"]: route for route in routes}
        self.assertEqual(sorted(routed), ["A-01", "B-01"])
        self.assertEqual(routed["A-01"]["ordered_module_ids"], ["H", "I"])
        self.assertEqual(routed["B-01"]["ordered_module_ids"], ["C"])
        unresolved = [issue for issue in issues
                      if issue["description"].endswith("has no unique nearby label.")]
        self.assertEqual([issue["candidate_paths"][0]["source_line_handle"] for issue in unresolved],
                         ["P"])

    def test_pending_path_with_no_claimed_competitor_stays_unresolved(self):
        modules = [("A", box(0, -5, 10, 5)), ("B", box(20, -5, 30, 5))]
        labels = _labels(("A-01", (0, 15), 2), ("B-01", (40, 15), 2))
        issues = []
        routes = match_routes(modules, [("P", LineString([(-5, 0), (45, 0)]))], [], labels, None,
                              issues, label_distance=100, label_margin=5)
        self.assertEqual(routes, [])
        self.assertEqual([issue["description"] for issue in issues],
                         ["Cable P has no unique nearby label."])

    def test_pending_path_that_covers_the_wrong_module_count_stays_unresolved(self):
        modules = [("A", box(0, -5, 10, 5)), ("B", box(20, -5, 30, 5))]
        labels = _labels(("A-01", (0, 15), 3))
        issues = []
        routes = match_routes(modules, [("P", LineString([(-5, 0), (45, 0)]))], [], labels, None,
                              issues, label_distance=100, label_margin=5)
        self.assertEqual(routes, [])
        issue, = issues
        self.assertEqual(issue["declared_count"], 3)
        self.assertEqual(issue["candidate_module_ids"], ["A", "B"])

    def test_margin_binding_is_rejected_when_it_would_share_a_terminal_with_a_reliable_route(self):
        modules = [("C", box(10, -4, 20, 4)), ("A", box(-4, 8, 4, 16)), ("B", box(-4, 20, 4, 28))]
        wires = [("Q", LineString([(0, 0), (30, 0)])), ("P", LineString([(0, 0), (0, 30)]))]
        terminals = [("TA", "pos", Point(0, 0), 0.5), ("TB", "neg", Point(30, 0), 0.5),
                     ("TC", "neg", Point(0, 30), 0.5)]
        labels = _labels(("A-01", (20, 20), 2), ("B-01", (22, 3), 1))
        issues = []
        routes = match_routes(modules, wires, terminals, labels, ["pos", "neg"], issues,
                              label_distance=100, label_margin=5)
        routed = {route["string_id"]: route for route in routes}
        self.assertEqual(sorted(routed), ["B-01"])
        self.assertEqual(routed["B-01"]["ordered_module_ids"], ["C"])
        self.assertEqual(routed["B-01"]["terminal_handles"], ["TA", "TB"])
        unresolved = [issue for issue in issues
                      if issue["description"].endswith("has no unique nearby label.")]
        self.assertEqual([issue["candidate_paths"][0]["source_line_handle"] for issue in unresolved],
                         ["P"])

    def test_margin_binding_is_rejected_when_its_nearest_label_is_used_by_a_conflicting_route(self):
        modules = [("a1", box(-15, -15, 0, -5)), ("a2", box(5, -15, 20, -5)),
                   ("b1", box(-15, -25, 0, -15)), ("b2", box(5, -25, 20, -15)),
                   ("c1", box(-15, 15, 20, 25)),
                   ("p1", box(85, -5, 95, 5)), ("p2", box(105, -5, 115, 5))]
        wires = [("M1", LineString([(-10, -10), (10, -10)])),
                 ("M2", LineString([(-10, -20), (10, -20)])),
                 ("M3", LineString([(-5, 20), (5, 20)])),
                 ("P", LineString([(90, 0), (110, 0)]))]
        labels = _labels(("A-01", (0, 0), 2), ("B-01", (0, 8), 1))
        issues = []
        routes = match_routes(modules, wires, [], labels, None, issues,
                              label_distance=100, label_margin=5)
        self.assertEqual([route["string_id"] for route in routes], ["B-01"])
        unresolved = [issue for issue in issues
                      if issue["description"].endswith("has no unique nearby label.")]
        self.assertEqual([issue["candidate_paths"][0]["source_line_handle"] for issue in unresolved],
                         ["P"])

    def test_segmented_scan_accepts_repeated_first_vertex_and_fullwidth_label(self):
        doc = ezdxf.new()
        for name in ("modules", "labels"):
            doc.layers.new(name)
        model = doc.modelspace()
        for x in (0, 60):
            model.add_lwpolyline([(x, 0), (x + 20, 0), (x + 20, 10), (x, 10), (x, 0)],
                                 dxfattribs={"layer": "modules"})
        model.add_text("A-01（3）", dxfattribs={"layer": "labels", "insert": (10, 13)})
        args = Namespace(bounds=[-5, -5, 90, 20], label_layer=["labels"], module_layer="modules",
                         module_block=None, module_size=[10, 20], size_tolerance=0.1,
                         wire_layer="cables", wire_color=3)
        modules, labels, _, _, issues = scan(
            model, args, re.compile(r"(?P<group>A)-[0-9]+\([0-9]+\)"))
        self.assertEqual(issues, [])
        self.assertEqual(len(modules), 2)
        self.assertEqual(len(labels), 1)
        self.assertEqual((labels[0][1]["string_id"], labels[0][1]["expected_count"]), ("A-01", 3))
        self.assertEqual(labels[0][1]["label_text"], "A-01（3）")

    def test_segmented_modules_are_cropped_after_transforming_the_block_outline(self):
        doc = ezdxf.new()
        block = doc.blocks.new("panel")
        block.add_lwpolyline([(20, 40), (40, 40), (40, 50), (20, 50)], close=True)
        model = doc.modelspace()
        insert = model.add_blockref("panel", (600, -100), dxfattribs={"rotation": 90, "layer": "modules"})
        args = Namespace(bounds=[548, -85, 565, -55], label_layer=["labels"], module_layer="modules",
                         module_block="panel", module_size=[10, 20], size_tolerance=0.1, wire_layer="cables")
        modules, _, _, _, issues = scan(model, args, re.compile(r"(?P<group>A)-[0-9]+"))
        self.assertEqual(issues, [])
        (handle, panel), = modules
        self.assertEqual(handle, insert.dxf.handle)
        self.assertEqual(tuple(round(v) for v in panel.bounds), (550, -80, 560, -60))

    def test_segmented_unmatched_label_text_is_recorded(self):
        doc = ezdxf.new()
        doc.layers.new("labels")
        model = doc.modelspace()
        model.add_text("NOT-A-STRING", dxfattribs={"layer": "labels", "insert": (10, 13)})
        args = Namespace(bounds=[-5, -5, 90, 20], label_layer=["labels"], module_layer="modules",
                         module_block=None, module_size=[10, 20], size_tolerance=0.1,
                         wire_layer="cables", wire_color=3)
        modules, labels, _, _, issues = scan(model, args, re.compile(r"(?P<group>A)-[0-9]+"))
        self.assertEqual((modules, labels), ([], []))
        issue, = issues
        self.assertEqual(issue["source_section"], "label")
        self.assertEqual(issue["label_text"], "NOT-A-STRING")

    def test_segmented_unmatched_label_outside_bounds_is_ignored(self):
        doc = ezdxf.new()
        doc.layers.new("labels")
        model = doc.modelspace()
        model.add_text("NOT-A-STRING", dxfattribs={"layer": "labels", "insert": (100, 13)})
        args = Namespace(bounds=[-5, -5, 90, 20], label_layer=["labels"], module_layer="modules",
                         module_block=None, module_size=[10, 20], size_tolerance=0.1,
                         wire_layer="cables", wire_color=3)
        modules, labels, _, _, issues = scan(
            model, args, re.compile(r"(?P<group>A)-[0-9]+"))
        self.assertEqual((modules, labels, issues), ([], [], []))

    def test_segmented_unmatched_labels_can_be_ignored_for_mixed_layers(self):
        doc = ezdxf.new()
        doc.layers.new("labels")
        model = doc.modelspace()
        model.add_text("NOT-A-STRING", dxfattribs={"layer": "labels", "insert": (10, 13)})
        args = Namespace(bounds=[-5, -5, 90, 20], label_layer=["labels"], module_layer="modules",
                         module_block=None, module_size=[10, 20], size_tolerance=0.1,
                         wire_layer="cables", wire_color=3, label_unmatched="ignore")
        modules, labels, _, _, issues = scan(
            model, args, re.compile(r"(?P<group>A)-[0-9]+"))
        self.assertEqual((modules, labels, issues), ([], [], []))

    def test_segmented_scan_keeps_short_segments_of_a_shared_layer_cable(self):
        doc = ezdxf.new()
        doc.layers.new("cables")
        model = doc.modelspace()
        model.add_lwpolyline([(0, 0), (10, 0), (10.2, 0)],
                             dxfattribs={"layer": "cables", "color": 3})
        args = Namespace(bounds=[-1, -1, 20, 5], label_layer=["labels"], module_layer="cables",
                         module_block=None, module_size=[10, 20], size_tolerance=0.1,
                         wire_layer="cables", wire_color=3)
        _, _, segments, handles, issues = scan(model, args, re.compile(r"(?P<group>A)-[0-9]+"))
        self.assertEqual(issues, [])
        self.assertEqual(len(segments), 2)
        self.assertEqual(len(set(handles)), 1)

    def test_polyline_without_terminal_blocks_traces_a_canonical_route(self):
        doc = ezdxf.new()
        for name in ("modules", "cables", "labels"):
            doc.layers.new(name)
        model = doc.modelspace()
        for x in (0, 60):
            model.add_lwpolyline([(x, 0), (x + 40, 0), (x + 40, 10), (x, 10)],
                                 close=True, dxfattribs={"layer": "modules"})
        model.add_lwpolyline([(0, 5), (100, 5)], dxfattribs={"layer": "cables"})
        model.add_text("A-01(2)", dxfattribs={"layer": "labels", "insert": (20, 30)})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "terminal-free.dxf"
            doc.saveas(path)
            base = [sys.executable, "-m", "pv_topology.extract.cad.strings", str(path), "--bounds", "-5", "-5", "110", "40",
                    "--module-layer", "modules", "--wire-layer", "cables", "--label-layer", "labels"]
            default = subprocess.run(base, capture_output=True, text=True)
            self.assertEqual(default.returncode, 0, default.stderr)
            self.assertEqual(json.loads(default.stdout)["routes"], [])
            accepted = subprocess.run([*base, "--label-distance", "50", "--label-margin", "1"],
                                      capture_output=True, text=True)
            self.assertEqual(accepted.returncode, 0, accepted.stderr)
            manifest = json.loads(accepted.stdout)
            route, = manifest["routes"]
            self.assertEqual(route["status"], "traced")
            self.assertEqual(route["direction_basis"], "canonical")
            self.assertEqual(route["terminal_handles"], [])

    def test_discovery_keeps_insert_anchor_samples(self):
        doc = ezdxf.new()
        doc.blocks.new("terminal")
        doc.modelspace().add_blockref("terminal", (5, 6), dxfattribs={"layer": "cables"})
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "insert.dxf"
            doc.saveas(drawing)
            hints = cad_candidates(drawing)
            layout, = [item for item in hints["layouts"] if item["layout"] == "Model"]
            entry, = [item for item in layout["insert_candidates"] if item["layer"] == "cables"]
            self.assertEqual(entry["samples"][0], [5.0, 6.0])

    def test_discovery_reports_repeated_component_frames_and_their_counts(self):
        doc = ezdxf.new()
        for name in ("components", "frames", "notes"):
            doc.layers.new(name)
        model = doc.modelspace()
        for frame in range(2):
            left = frame * 120
            model.add_lwpolyline([(left, 0), (left + 100, 0), (left + 100, 80), (left, 80)],
                                 close=True, dxfattribs={"layer": "frames"})
            for index in range(12):
                x, y = left + 5 + index % 3 * 12, 5 + index // 3 * 8
                model.add_lwpolyline([(x, y), (x + 10, y), (x + 10, y + 4), (x, y + 4)],
                                     close=True, dxfattribs={"layer": "components"})
            model.add_lwpolyline([(left + 5, 60), (left + 25, 60), (left + 25, 70), (left + 5, 70)],
                                 close=True, dxfattribs={"layer": "notes"})
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "frames.dxf"
            doc.saveas(drawing)
            hints = cad_candidates(drawing)
            layout, = [item for item in hints["layouts"] if item["layout"] == "Model"]
            frames = layout["frame_candidates"]
            self.assertEqual([(frame["bbox"], frame["component_like"], frame["same_size_frames"],
                               frame["same_component_frames"])
                              for frame in frames],
                             [([0.0, 0.0, 100.0, 80.0], 12, 2, 2),
                              ([120.0, 0.0, 220.0, 80.0], 12, 2, 2)])
            unit = next(unit for unit in build_units(hints) if unit["source_ref"]["layout"] == "Model")
            self.assertEqual(unit["signals"]["module_like"], 24)
            self.assertEqual(unit["signals"]["frame_candidates"], frames)

    def test_discovery_reports_per_frame_line_layers(self):
        doc = ezdxf.new()
        for name in ("components", "frames", "cables"):
            doc.layers.new(name)
        model = doc.modelspace()
        for frame in range(2):
            left = frame * 120
            model.add_lwpolyline([(left, 0), (left + 100, 0), (left + 100, 80), (left, 80)],
                                 close=True, dxfattribs={"layer": "frames"})
            for index in range(12):
                x, y = left + 5 + index % 3 * 12, 5 + index // 3 * 8
                model.add_lwpolyline([(x, y), (x + 10, y), (x + 10, y + 4), (x, y + 4)],
                                     close=True, dxfattribs={"layer": "components"})
            for row in range(5):
                model.add_line((left + 5, 30 + row * 4), (left + 95, 30 + row * 4),
                               dxfattribs={"layer": "cables"})
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "counts.dxf"
            doc.saveas(drawing)
            hints = cad_candidates(drawing)
            layout, = [item for item in hints["layouts"] if item["layout"] == "Model"]
            frames = layout["frame_candidates"]
            self.assertEqual(len(frames), 2)
            for frame in frames:
                self.assertEqual(frame["line_layers"], [{"layer": "cables", "count": 5}])

    def test_discovery_locates_access_tables_with_original_headers_and_layers(self):
        doc = ezdxf.new()
        for name in ("grid", "counts"):
            doc.layers.new(name)
        model = doc.modelspace()

        def table(left, group):
            for y in (0, 10, 20):
                model.add_line((left + 10, y), (left + 30, y), dxfattribs={"layer": "grid"})
            for x in (left + 10, left + 20):
                model.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
            model.add_text(f"{group}逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (left + 15, 25)})
            model.add_text("MPPT1", dxfattribs={"layer": "grid", "insert": (left + 12, 15)})
            model.add_text(f"{group}-01", dxfattribs={"layer": "grid", "insert": (left + 14, 15)})
            model.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (left + 18, 15)})

        table(0, "A1")
        table(40, "A2")
        with tempfile.TemporaryDirectory() as directory, mock.patch(
                "ezdxf.recover.readfile", wraps=ezdxf.recover.readfile) as readfile:
            drawing = Path(directory) / "access-tables.dxf"
            doc.saveas(drawing)
            hints = cad_candidates(drawing)
            self.assertEqual(readfile.call_count, 1)
            document_cache = {}
            adopted = []
            for index, candidate in enumerate(hints["layouts"][0]["access_table_candidates"], 1):
                adopted.append(read_region_access(drawing, {
                    "source_id": "main", "region_id": f"access-{index}", "layout": "Model",
                    "bounds": candidate["bbox"],
                    "access": {"access_table_layer": "grid", "access_text_layer": ["counts", "grid"]},
                }, document_cache=document_cache))
            self.assertEqual(readfile.call_count, 2)
        layout, = [item for item in hints["layouts"] if item["layout"] == "Model"]
        self.assertEqual([candidate["header_text"] for candidate in layout["access_table_candidates"]],
                         ["A1逆变器接入组串参数", "A2逆变器接入组串参数"])
        for candidate, left in zip(layout["access_table_candidates"], (0, 40)):
            self.assertLessEqual(candidate["bbox"][0], left + 10)
            self.assertEqual(candidate["bbox"][1], 0)
            self.assertGreaterEqual(candidate["bbox"][2], left + 30)
            self.assertGreater(candidate["bbox"][3], 20)
        self.assertEqual([[row["string_id"] for row in table["rows"]] for table in adopted],
                         [["A1-01"], ["A2-01"]])
        self.assertEqual([[row["count"] for row in table["rows"]] for table in adopted], [[2], [2]])
        self.assertEqual(layout["access_layer_candidates"]["access_text_layer_candidates"], ["counts", "grid"])
        self.assertEqual(layout["access_layer_candidates"]["access_table_layer_candidates"], ["grid"])
        self.assertEqual(layout["access_layer_candidates"]["evidence"]["count_layers"], {"counts": 2})
        unit = next(unit for unit in build_units(hints) if unit["source_ref"]["layout"] == "Model")
        self.assertEqual(unit["signals"]["access_table_candidates"], layout["access_table_candidates"])
        self.assertEqual(unit["signals"]["access_layer_candidates"], layout["access_layer_candidates"])

    def test_access_candidate_failures_are_isolated_and_duplicates_are_removed(self):
        doc = ezdxf.new()
        for name in ("bad-grid", "grid-a", "grid-b"):
            doc.layers.new(name)
        model = doc.modelspace()
        model.add_text("BAD逆变器接入组串参数", dxfattribs={"layer": "bad-grid", "insert": (15, 25)})
        model.add_text("A1逆变器接入组串参数", dxfattribs={"layer": "grid-a", "insert": (15, 25)})
        model.add_text("A1逆变器接入组串参数", dxfattribs={"layer": "grid-b", "insert": (15, 25)})
        model.add_line((10, 20), (30, 20), dxfattribs={"layer": "bad-grid"})
        model.add_line((10, 20), (30, 20), dxfattribs={"layer": "grid-a"})
        model.add_line((10, 20), (30, 20), dxfattribs={"layer": "grid-b"})
        table = {"header_text": "A1逆变器接入组串参数", "bounds": [10, 0, 30, 20]}

        def extract_tables(_layout, layer, _text_layers, _tolerance):
            if layer == "bad-grid":
                raise ValueError("malformed grid")
            return [table], []

        with tempfile.TemporaryDirectory() as directory, mock.patch(
                "pv_topology.extract.access.dxf_tables.extract_tables", side_effect=extract_tables):
            drawing = Path(directory) / "candidate-errors.dxf"
            doc.saveas(drawing)
            hints = cad_candidates(drawing)
        layout, = [item for item in hints["layouts"] if item["layout"] == "Model"]
        candidate, = layout["access_table_candidates"]
        self.assertEqual(candidate, {"header_text": "A1逆变器接入组串参数", "bbox": [10.0, 0.0, 30.0, 20.0]})
        error, = layout["access_table_candidate_errors"]
        self.assertIn("bad-grid: ValueError: malformed grid", error)

    def test_cad_coverage_explains_only_complete_nonoverlapping_drawing_frames(self):
        frames = [{"handle": f"F{index}", "bbox": [left, 0, left + 100, 80], "component_like": 12}
                  for index, left in enumerate((0, 120, 240), 1)]
        frames.append({"handle": "F2DUP", "bbox": [120, 0, 220, 80], "component_like": 12})
        unit = {"unit_id": "L1", "kind": "layout", "source_ref": {"layout": "Model"},
                "signals": {"array_like": 36, "frame_candidates": frames}, "suggested": {"roles": ["wiring"]}}
        wiring = {"unit_id": "L1", "region_id": "L1-R1", "role": "wiring", "bounds": [0, 0, 100, 80]}
        duplicate = {"unit_id": "L1", "region_id": "L1-R3", "role": "drawing", "bounds": [120, 0, 220, 80]}
        ledger = {"units": [unit], "decisions": {"L1": {
            "roles": ["wiring", "drawing"], "decision": "extract", "reason": "one wiring frame and repeated drawings",
            "regions": [{"unit_id": "L1", "region_id": "L1-R2", "role": "drawing", "bounds": [0, 0, 100, 80]},
                        duplicate, {**duplicate, "region_id": "L1-R4"}]}},
            "regions": [wiring]}
        args = (ledger, [], {}, {"summary": {"module_count": 12, "string_count": 1}},
                {"L1": {"status": "done", "modules": 12}})
        issue, = [item for item in _coverage(*args) if item["type"] == "unexplained_array"]
        self.assertEqual((issue["explained"], issue["unexplained"]), (12, 12))
        ledger["decisions"]["L1"]["regions"].append(
            {"unit_id": "L1", "region_id": "L1-R5", "role": "drawing", "bounds": [240, 0, 340, 80]})
        self.assertNotIn("unexplained_array", {item["type"] for item in _coverage(*args)})

    def test_cad_coverage_counts_unique_component_centers_outside_wiring(self):
        doc = ezdxf.new()
        for name in ("组件", "其他"):
            doc.layers.new(name)
        model = doc.modelspace()

        def module(x, y):
            model.add_lwpolyline([(x - 4, y - 2), (x + 4, y - 2), (x + 4, y + 2), (x - 4, y + 2)],
                                 close=True, dxfattribs={"layer": "组件"})

        for center in ((5, 5), (15, 5), (5, 15)):
            module(*center)
        for center in ((105, 5), (115, 5), (105, 15)):
            module(*center)
        module(205, 5)
        model.add_lwpolyline([(101, 8), (121, 8), (121, 18), (101, 18)],
                             close=True, dxfattribs={"layer": "组件"})
        model.add_lwpolyline([(111, 1), (119, 1), (119, 5), (111, 5)],
                             close=True, dxfattribs={"layer": "其他"})
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "coverage.dxf"
            doc.saveas(drawing)
            frames = [{"handle": "B1", "bbox": [100, 0, 120, 20], "component_like": 3},
                      {"handle": "B2", "bbox": [101, 0, 119, 20], "component_like": 3}]
            unit = {"unit_id": "L1", "kind": "layout", "source_ref": {"layout": "Model"},
                    "signals": {"array_like": 7, "module_like": 7, "module_layer": "组件",
                                "frame_candidates": frames},
                    "suggested": {"roles": ["wiring"]}}
            wiring = {"unit_id": "L1", "region_id": "L1-R1", "role": "wiring", "bounds": [0, 0, 20, 20]}
            decision = {"roles": ["wiring", "drawing"], "decision": "extract", "reason": "one wiring array",
                        "regions": [{"unit_id": "L1", "region_id": "L1-R2", "role": "drawing", "bounds": [0, 0, 20, 20]},
                                    {"unit_id": "L1", "region_id": "L1-R3", "role": "drawing", "bounds": [100, 0, 120, 20]},
                                    {"unit_id": "L1", "region_id": "L1-R4", "role": "drawing", "bounds": [100, 0, 120, 20]}]}
            ledger = {"units": [unit], "decisions": {"L1": decision}, "regions": [wiring]}
            args = (ledger, [], {}, {"summary": {"module_count": 3, "string_count": 1}},
                    {"L1": {"status": "done", "modules": 3}})
            legacy = _coverage(*args)
            self.assertNotIn("unexplained_array", {item["type"] for item in legacy})
            issue, = [item for item in _coverage(*args, drawings={"main": drawing})
                      if item["type"] == "unexplained_array"]
            self.assertEqual((issue["explained"], issue["unexplained"]), (3, 1))
            decision["regions"].append(
                {"unit_id": "L1", "region_id": "L1-R5", "role": "drawing", "bounds": [200, 0, 220, 20]})
            self.assertNotIn("unexplained_array",
                             {item["type"] for item in _coverage(*args, drawings={"main": drawing})})

    def test_cad_coverage_reuses_warm_drawing_document(self):
        doc = ezdxf.new()
        doc.layers.new("组件")
        model = doc.modelspace()
        model.add_lwpolyline([(1, 1), (9, 1), (9, 5), (1, 5)],
                             close=True, dxfattribs={"layer": "组件"})
        with tempfile.TemporaryDirectory() as directory:
            drawing = Path(directory) / "warm.dxf"
            doc.saveas(drawing)
            _read_last_drawing.cache_clear()
            _drawing_document(drawing)
            unit = {"unit_id": "L1", "kind": "layout", "source_ref": {"layout": "Model"},
                    "signals": {"array_like": 1, "module_like": 1, "module_layer": "组件",
                                "frame_candidates": []},
                    "suggested": {"roles": ["wiring"]}}
            wiring = {"unit_id": "L1", "region_id": "L1-R1", "role": "wiring", "bounds": [0, 0, 10, 10]}
            ledger = {"units": [unit], "decisions": {"L1": {
                "roles": ["wiring", "drawing"], "decision": "extract", "reason": "warm document reuse",
                "regions": [{"unit_id": "L1", "region_id": "L1-R2", "role": "drawing",
                             "bounds": [0, 0, 10, 10]}]}}, "regions": [wiring]}
            args = (ledger, [], {}, {"summary": {"module_count": 1, "string_count": 1}},
                    {"L1": {"status": "done", "modules": 1}})
            with mock.patch("ezdxf.recover.readfile", side_effect=AssertionError("unexpected readfile")):
                self.assertNotIn("unexplained_array",
                                 {item["type"] for item in _coverage(*args, drawings={"main": drawing})})

    def test_end_module_bridge_is_excluded_by_exclusive_ownership(self):
        doc = ezdxf.new()
        for name in ("modules", "cables", "labels"):
            doc.layers.new(name)
        model = doc.modelspace()
        for x in (0, 10, 20):
            model.add_lwpolyline([(x, 0), (x + 10, 0), (x + 10, 10), (x, 10)],
                                 close=True, dxfattribs={"layer": "modules"})
        model.add_lwpolyline([(0, 5), (20, 5)], dxfattribs={"layer": "cables"})
        model.add_lwpolyline([(10, 5), (30, 5)], dxfattribs={"layer": "cables"})
        model.add_text("A-01(2)", dxfattribs={"layer": "labels", "insert": (2, 8)})
        model.add_text("B-01(1)", dxfattribs={"layer": "labels", "insert": (20, 6)})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bridge.dxf"
            doc.saveas(path)
            run = subprocess.run([sys.executable, "-m", "pv_topology.extract.cad.strings", str(path),
                                  "--bounds", "-5", "-5", "45", "20",
                                  "--module-layer", "modules", "--wire-layer", "cables",
                                  "--label-layer", "labels", "--label-margin", "1"],
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stderr)
            manifest = json.loads(run.stdout)
            self.assertEqual(manifest["unresolved"], [])
            routes = {route["string_id"]: route for route in manifest["routes"]}
            self.assertEqual(routes["A-01"]["ordered_module_ids"],
                             [module["module_id"] for module in manifest["inventory"]["modules"][:2]])
            self.assertEqual(routes["B-01"]["ordered_module_ids"],
                             [manifest["inventory"]["modules"][2]["module_id"]])
            self.assertEqual(routes["B-01"]["bridge_exclusions"][0]["module_id"],
                             manifest["inventory"]["modules"][1]["module_id"])

    def test_explicitly_closed_outlines_and_transformed_terminals(self):
        doc = ezdxf.new()
        for name in ("modules", "cables", "labels"):
            doc.layers.new(name)
        model = doc.modelspace()
        handles = []
        for x in (0, 120, 470):
            # This drawing style repeats the first vertex without setting the closed flag.
            module = model.add_lwpolyline([(x, 0), (x + 100, 0), (x + 100, 180),
                                           (x, 180), (x, 0)], dxfattribs={"layer": "modules"})
            handles.append(module.dxf.handle)
        model.add_lwpolyline([(66, 90), (504, 90)], dxfattribs={"layer": "cables"})
        model.add_text("QA01-01（3）", dxfattribs={"layer": "labels", "insert": (150, 108), "height": 14})
        terminals = []
        for name, center_x in (("positive", 520), ("negative", 50)):
            block = doc.blocks.new(name, base_point=(40, 40))
            block.add_circle((140, 90), 16)
            # The insertion point is neither the circle center nor the line endpoint.
            terminals.append(model.add_blockref(name, (center_x - 100, 40), dxfattribs={"layer": "cables"}))

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "test.dxf"
            doc.saveas(path)
            command = [
                sys.executable, "-m", "pv_topology.extract.cad.strings", str(path), "--bounds", "-10", "-10", "580", "200",
                "--module-layer", "modules", "--wire-layer", "cables",
                "--label-layer", "labels", "--label-layer", "cables",
                "--terminal-blocks", "positive", "negative",
            ]
            proc = subprocess.run(command, check=True, capture_output=True, text=True)
            clipped_command = command.copy()
            clipped_command[clipped_command.index("--bounds") + 3] = "545"
            clipped_run = subprocess.run(clipped_command, check=True, capture_output=True, text=True)
            clipped, = [issue for issue in json.loads(clipped_run.stdout)["unresolved"]
                        if issue.get("reason") == "clipped_by_bounds"]
            self.assertEqual(clipped["entity_bounds"], [470, 0, 570, 180])
            self.assertEqual(clipped["source_ref"]["entity_handles"], [handles[-1]])
            output_dir = Path(directory) / "topology"
            subprocess.run([*command, "--out-dir", str(output_dir)], check=True, capture_output=True, text=True)
            repeated = subprocess.run([*command, "--out-dir", str(output_dir)], capture_output=True, text=True)
            self.assertNotEqual(repeated.returncode, 0)
            saved = json.loads((output_dir / "extraction_manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(saved, json.loads(proc.stdout))
            self.assertEqual(compile_manifest(saved)["summary"]["series_edge_count"], 2)
            other_label = model.add_text("QA01-02（3）", dxfattribs={
                "layer": "cables", "insert": (150, 108), "height": 14,
            })
            doc.saveas(path)
            competing = subprocess.run(command, check=True, capture_output=True, text=True)
            model.delete_entity(other_label)
            other_line = model.add_lwpolyline([(66, 90), (504, 90)], dxfattribs={"layer": "cables"})
            doc.saveas(path)
            shared = subprocess.run(command, check=True, capture_output=True, text=True)
            model.delete_entity(other_line)
            model.delete_entity(terminals[1])
            doc.saveas(path)
            open_ended = subprocess.run(command, check=True, capture_output=True, text=True)
        manifest = json.loads(proc.stdout)
        self.assertEqual(manifest["unresolved"], [])
        route, = manifest["routes"]
        self.assertEqual(route["direction_basis"], "verified_polarity")
        self.assertEqual(route["ordered_module_ids"], list(reversed(handles)))
        self.assertEqual(route["transitions"][0]["kind"], "cross-gap")
        self.assertEqual(manifest["labels"][0]["label_text"], "QA01-01（3）")
        ambiguous = json.loads(competing.stdout)
        self.assertEqual(ambiguous["routes"], [])
        issue, = ambiguous["unresolved"]
        self.assertCountEqual(issue["candidate_string_ids"], ["QA01-01", "QA01-02"])
        self.assertCountEqual([c["source_ref"]["layer"] for c in issue["label_candidates"]], ["labels", "cables"])
        self.assertTrue(all(c["expected_count"] == 3 and c["distance_to_cable"] > 0
                            for c in issue["label_candidates"]))
        candidate, = issue["candidate_paths"]
        self.assertEqual(candidate["ordered_module_ids"], route["ordered_module_ids"])
        self.assertEqual(candidate["terminal_handles"], route["terminal_handles"])
        self.assertEqual(candidate["direction_basis"], "verified_polarity")
        self.assertEqual(candidate["direction_evidence"], route["direction_evidence"])
        intersections = candidate["module_intersections"]
        self.assertEqual([item["module_id"] for item in intersections], list(reversed(handles)))
        self.assertTrue(all(item["length"] > 0 and item["center_offset"] == 0 for item in intersections))
        self.assertEqual([item["stations"] for item in intersections],
                         sorted(item["stations"] for item in intersections))

        overlap = json.loads(shared.stdout)
        self.assertEqual(overlap["routes"], [])
        self.assertEqual(len(overlap["unresolved"]), 2)
        for issue in overlap["unresolved"]:
            self.assertEqual(issue["shared_entities"]["module_ids"], route["ordered_module_ids"])
            self.assertEqual(issue["shared_entities"]["terminal_handles"], route["terminal_handles"])

        detached = json.loads(open_ended.stdout)
        self.assertEqual(detached["routes"], [])
        issue, = detached["unresolved"]
        candidate, = issue["candidate_paths"]
        self.assertEqual(candidate["source_line_handle"], route["source_line_handle"])
        self.assertEqual(candidate["terminal_candidates"], [
            [], [{"handle": route["terminal_handles"][0], "block": "positive"}],
        ])


if __name__ == "__main__":
    unittest.main()
