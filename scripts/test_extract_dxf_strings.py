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

import ezdxf
from shapely.geometry import LineString, Point, box

from discover_topology import cad_candidates
from extract_dxf_segmented import scan, trace
from extract_dxf_strings import match_routes
from inspect_source import source_info
from render_dxf_source_overlay import render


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
        self.assertEqual(labels[0][1]["string_id"], "A-01(3)")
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
            script = Path(__file__).with_name("extract_dxf_strings.py")
            base = [sys.executable, str(script), str(path), "--bounds", "-5", "-5", "110", "40",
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

    def test_dxf_overlay_renders_module_outlines_and_routes(self):
        doc = ezdxf.new()
        doc.modelspace().add_lwpolyline([(0, 0), (10, 0), (10, 5), (0, 5)],
                                        close=True, dxfattribs={"layer": "modules"})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            drawing = root / "overlay.dxf"
            doc.saveas(drawing)
            manifest = {
                "source": {"name": "overlay.dxf", "sha256": source_info(drawing)["sha256"],
                           "layout": "Model", "coordinate_frame": "drawing_xy",
                           "crop_xy": [0, 0, 10, 5]},
                "inventory": {"modules": [{"module_id": "M1",
                                           "polygon": [[1, 1], [9, 1], [9, 4], [1, 4]]}]},
                "routes": [{"string_id": "A-1", "source_polyline_xy": [[1, 2.5], [9, 2.5]]}],
            }
            output = render(drawing, manifest, root / "overlay", 200)
            self.assertTrue(output.is_file())
            self.assertGreater(output.stat().st_size, 1000)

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
            script = Path(__file__).with_name("extract_dxf_strings.py")
            run = subprocess.run([sys.executable, str(script), str(path),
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
            script = Path(__file__).with_name("extract_dxf_strings.py")
            command = [
                sys.executable, str(script), str(path), "--bounds", "-10", "-10", "580", "200",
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
            bundled = subprocess.run([*command, "--out-dir", str(output_dir)], check=True, capture_output=True, text=True)
            repeated = subprocess.run([*command, "--out-dir", str(output_dir)], capture_output=True, text=True)
            self.assertNotEqual(repeated.returncode, 0)
            self.assertEqual((output_dir / "extraction_manifest.json").read_text(encoding="utf-8"), proc.stdout)
            self.assertEqual(json.loads(bundled.stdout)["status"], "complete")
            self.assertTrue((output_dir / "topology_preview.svg").read_text(encoding="utf-8").startswith("<svg"))
            report = json.loads((output_dir / "validation_report.json").read_text(encoding="utf-8"))
            self.assertEqual(report["summary"]["series_edge_count"], 2)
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
