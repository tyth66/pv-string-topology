"""Exercise the distinction between a unique MPPT cell and a merged ambiguous cell."""
from pathlib import Path
import re
import tempfile
import unittest

import ezdxf

from inspect_source import inspect_dxf
from merge_cad_regions import merge_cad_regions
from read_dxf_access_tables import apply_access_tables, attach_access_tables, extract_tables
from review_dxf_candidates import propose


class AccessTableTests(unittest.TestCase):
    @staticmethod
    def access_table(string_id, count=2, mppt="MPPT1"):
        row = {"string_id": string_id, "label_handle": "R", "row_y_range": [0, 10],
               "count_candidates": [{"count": count, "text": f"{count}块/串", "handle": "C"}],
               "mppt_candidates": [{"mppt": mppt, "text": mppt, "handle": "M", "cell_y_range": [0, 10],
                                    "column_anchor_x": 1, "boundary_handles": ["H"]}]}
        return {"group_id": "G", "header_text": "G逆变器接入组串参数", "header_handle": "H",
                "top_line_handle": "H", "bounds": [0, 0, 100, 100],
                "mppt_cells": [row["mppt_candidates"][0]], "rows": [row]}

    def test_original_string_id_joins_single_renamed_label(self):
        ref = {"layout": "Model", "entity_handles": ["L1"]}
        manifest = {"source": {}, "unresolved": [], "labels": [{
            "string_id": "G-1@C1", "original_string_id": "G-1", "group_id": "G",
            "label_text": "G-1(2)", "expected_count": 2, "source_ref": ref,
        }], "routes": [{"string_id": "G-1@C1", "ordered_module_ids": ["a", "b"]}]}
        apply_access_tables(manifest, [self.access_table("G-1")], [], "Model", "01")
        label = manifest["labels"][0]
        self.assertEqual(label["electrical_assignment"]["status"], "confirmed")
        self.assertEqual(label["electrical_assignment"]["mppt"], "MPPT1")
        self.assertEqual(manifest["unresolved"], [])

    def test_table_group_needs_an_explicit_inverter_mapping(self):
        ref = {"layout": "Model", "entity_handles": ["L1"]}
        label = {"string_id": "G-1", "group_id": "G", "label_text": "G-1(2)",
                 "expected_count": 2, "source_ref": ref}
        manifest = {"source": {}, "unresolved": [], "labels": [label],
                    "routes": [{"string_id": "G-1", "ordered_module_ids": ["a", "b"]}]}
        apply_access_tables(manifest, [self.access_table("G-1")], [], "Model", "01")
        self.assertEqual(label["electrical_assignment"]["status"], "confirmed")
        self.assertNotIn("inverter_groups", manifest["source"])
        self.assertNotIn("mppt_inventory", manifest["source"])

        apply_access_tables(manifest, [self.access_table("G-1")], [], "Model", "01",
                            inverter_groups={"G": "INV-1"})
        group, = manifest["source"]["inverter_groups"]
        self.assertEqual((group["group_id"], group["inverter_id"]), ("G", "INV-1"))
        inventory, = manifest["source"]["mppt_inventory"]
        self.assertEqual((inventory["inverter_id"], inventory["mppt"]), ("INV-1", "MPPT1"))

    def test_same_original_string_in_two_regions_keeps_candidates_not_confirmation(self):
        ref = {"layout": "Model", "entity_handles": ["L1"]}
        labels = [{"string_id": f"G-1@{rid}", "original_string_id": "G-1", "group_id": "G",
                   "label_text": "G-1(2)", "expected_count": 2, "source_ref": ref} for rid in ("C1", "C2")]
        manifest = {"source": {}, "unresolved": [], "labels": labels, "routes": [
            {"string_id": label["string_id"], "ordered_module_ids": ["a", "b"]} for label in labels
        ]}
        apply_access_tables(manifest, [self.access_table("G-1")], [], "Model", "01")
        for label in labels:
            assignment = label["electrical_assignment"]
            self.assertEqual(assignment["status"], "unknown")
            self.assertIsNone(assignment["mppt"])
            self.assertEqual([claim["mppt"] for claim in assignment["claims"]], ["MPPT1"])
        messages = " ".join(issue["description"] for issue in manifest["unresolved"])
        self.assertIn("matches more than one extracted CAD string", messages)
        self.assertNotIn("No access-table row", messages)
        self.assertNotIn("has no extracted plan label", messages)

    def test_merged_region_labels_keep_original_id_for_access_join(self):
        def manifest(rid):
            modules = [{"module_id": f"{rid}-m{i}", "source_entity_handle": f"{rid}-h{i}",
                        "polygon": [[0, 0], [1, 0], [1, 1], [0, 1]]} for i in (1, 2)]
            return {"source": {"geometry_completeness": "complete", "label_completeness": "complete"},
                    "inventory": {"type": "explicit", "modules": modules},
                    "labels": [{"string_id": "G-1", "group_id": "G", "label_text": "G-1(2)",
                                "expected_count": 2, "source_ref": {"layout": "Model", "entity_handles": [f"{rid}-L"]}}],
                    "routes": [{"string_id": "G-1", "status": "traced",
                                "ordered_module_ids": [m["module_id"] for m in modules],
                                "source_entity_handles": [f"{rid}-W"]}],
                    "unresolved": []}
        merged = merge_cad_regions(
            [{"region_id": rid, "layout": "Model", "bounds": [0, 0, 10, 10], "mode": "cad_segmented"}
             for rid in ("C1", "C2")], [manifest("C1"), manifest("C2")])
        self.assertEqual([label["original_string_id"] for label in merged["labels"]], ["G-1", "G-1"])
        apply_access_tables(merged, [self.access_table("G-1")], [], "Model", "01")
        self.assertTrue(all(label["electrical_assignment"]["status"] == "unknown" for label in merged["labels"]))
        messages = " ".join(issue["description"] for issue in merged["unresolved"])
        self.assertIn("matches more than one extracted CAD string", messages)
        self.assertNotIn("No access-table row", messages)

    def test_header_accepts_hash_inverter_group(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        for y in (0, 10, 20):
            layout.add_line((10, y), (30, y), dxfattribs={"layer": "grid"})
        for x in (10, 20):
            layout.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
        layout.add_text("1#逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (15, 25)})
        layout.add_text("MPPT1", dxfattribs={"layer": "grid", "insert": (12, 15)})
        layout.add_text("1#-01", dxfattribs={"layer": "grid", "insert": (14, 15)})
        layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (18, 15)})
        tables, issues = extract_tables(layout, "grid", {"grid", "counts"}, 0.05)
        self.assertEqual(issues, [])
        table, = tables
        self.assertEqual(table["group_id"], "1#")
        row, = table["rows"]
        self.assertEqual(row["string_id"], "1#-01")
        self.assertEqual([c["count"] for c in row["count_candidates"]], [2])

    def test_table_bottom_ignores_a_vertical_extension_below_the_grid(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        for y in (0, 10, 20):
            layout.add_line((10, y), (30, y), dxfattribs={"layer": "grid"})
        for x in (10, 20):
            layout.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
        layout.add_line((15, -20), (15, 20), dxfattribs={"layer": "grid"})
        layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (15, 25)})
        layout.add_text("MPPT1", dxfattribs={"layer": "grid", "insert": (12, 15)})
        layout.add_text("INV1-01", dxfattribs={"layer": "grid", "insert": (14, 15)})
        layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (18, 15)})
        tables, issues = extract_tables(layout, "grid", {"grid", "counts"}, 0.05)
        self.assertEqual(issues, [])
        table, = tables
        self.assertEqual(table["bounds"], [10, 0, 30, 20])
        row, = table["rows"]
        self.assertEqual(row["string_id"], "INV1-01")

    def test_vertically_merged_mppt_cells_group_strings_by_nearest_label(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        layout.add_line((0, 40), (100, 40), dxfattribs={"layer": "grid"})
        layout.add_line((0, 0), (100, 0), dxfattribs={"layer": "grid"})
        for x in (0, 100):
            layout.add_line((x, 0), (x, 40), dxfattribs={"layer": "grid"})
        for y in (5, 10, 15, 20, 25, 30, 35):
            layout.add_line((0, y), (45, y), dxfattribs={"layer": "grid"})
            layout.add_line((55, y), (100, y), dxfattribs={"layer": "grid"})
        layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (50, 45)})
        for mppt, y in (("MPPT1", 27.5), ("MPPT2", 17.5), ("MPPT3", 7.5)):
            layout.add_text(mppt, dxfattribs={"layer": "grid", "insert": (50, y)})
        for index, y in enumerate((32, 27, 22, 17, 12, 7), 1):
            layout.add_text(f"INV1-0{index}", dxfattribs={"layer": "grid", "insert": (10, y)})
            layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (90, y)})
        tables, issues = extract_tables(layout, "grid", {"grid", "counts"}, 0.05)
        self.assertEqual(issues, [])
        table, = tables
        self.assertEqual(table["mppt_grouping"], "vertical_label_midpoint")
        self.assertEqual([row["string_id"] for row in table["rows"]],
                         [f"INV1-0{index}" for index in range(1, 7)])
        self.assertEqual([[cell["mppt"] for cell in row["mppt_candidates"]] for row in table["rows"]],
                         [["MPPT1"], ["MPPT1"], ["MPPT2"], ["MPPT2"], ["MPPT3"], ["MPPT3"]])

    def test_source_cell_boundaries_and_count_conflict(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        for y in (0, 10, 20, 30):
            layout.add_line((10 if y == 10 else 0, y), (30, y), dxfattribs={"layer": "grid"})
        for x in (10, 20):
            layout.add_line((x, 0), (x, 30), dxfattribs={"layer": "grid"})
        layout.add_text("INV7逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (15, 35)})
        for value, xy in [("MPPT1", (4, 25)), ("MPPT2", (3, 14)), ("MPPT3", (6, 6))]:
            layout.add_text(value, dxfattribs={"layer": "grid", "insert": xy})
        for i, y in enumerate((25, 15, 5), 1):
            layout.add_text(f"INV7-0{i}", dxfattribs={"layer": "grid", "insert": (14, y)})
            layout.add_text(f"{i + 14}块/串", dxfattribs={"layer": "counts", "insert": (24, y)})
        tables, issues = extract_tables(layout, "grid", {"grid"}, 0.05)
        self.assertEqual(len(tables[0]["rows"]), 3)
        self.assertIn("No access-table block counts", issues[0]["description"])
        manifest = {"source": {}, "unresolved": [], "labels": [
            {"string_id": f"INV7-0{i}", "expected_count": 15 if i < 3 else 17,
             "label_text": f"fixture label {i}", "source_ref": {"entity_handles": [f"{i:X}"]}}
            for i in (1, 2, 3)
        ]}
        attach_access_tables(manifest, layout, "grid", ["counts"], 0.05)
        one, two, three = manifest["labels"]
        self.assertEqual(one["electrical_assignment"]["mppt"], "MPPT1")
        for label in (two, three):
            reading = label["electrical_assignment"]
            self.assertIsNone(reading["mppt"])
            self.assertCountEqual([r["mppt"] for r in reading["claims"]], ["MPPT2", "MPPT3"])
        self.assertIsNone(two["expected_count"])
        self.assertEqual([c["count"] for c in two["count_claims"]], [15, 16])
        self.assertEqual(three["expected_count"], 17)
        self.assertEqual(len(manifest["unresolved"]), 3)
        merged, = manifest["source"]["access_tables"][0]["ambiguous_mppt_cells"]
        self.assertEqual(merged["string_ids"], ["INV7-02", "INV7-03"])
        for candidate in merged["candidates"]:
            self.assertEqual(candidate["cell_y_range"], (0, 20))
            self.assertEqual(len(candidate["boundary_handles"]), 2)

    def test_review_proposal_uses_source_intersection_order(self):
        modules = [
            {"module_id": "first", "polygon": [[5, -1], [7, -1], [7, 7], [5, 7]]},
            {"module_id": "second", "polygon": [[11, -1], [13, -1], [13, 1], [11, 1]]},
        ]
        manifest = {
            "inventory": {"modules": modules},
            "labels": [{"string_id": "G-1", "group_id": "G", "expected_count": 2}],
            "routes": [],
            "unresolved": [{
                "label_candidates": [{"string_id": "G-1"}],
                "candidate_paths": [{
                    "source_line_handle": "wire", "terminal_handles": ["positive", "negative"],
                    "direction_basis": "verified_polarity", "direction_evidence": "Named end blocks",
                    "source_polyline_xy": [[0, 0], [18, 0], [18, 10], [7.5, 10], [7.5, 1]],
                    "module_intersections": [{"module_id": "first", "stations": [5, 7]},
                                             {"module_id": "second", "stations": [11, 13]}],
                }],
            }],
        }
        table = {"tables": [{"group_id": "G", "header_handle": "header", "rows": [
            {"string_id": "G-1", "count_candidates": [{"count": 2}]}
        ]}]}
        result = propose(manifest, table)["wire"]
        self.assertEqual(result["ordered_module_ids"], ["first", "second"])
        self.assertEqual(result["direction_basis"], "verified_polarity")
        self.assertEqual(result["direction_evidence"], "Named end blocks")

    def test_review_proposal_excludes_modules_owned_by_locked_routes(self):
        modules = [
            {"module_id": mid, "polygon": [[x, 0], [x + 4, 0], [x + 4, 2], [x, 2]]}
            for mid, x in (("A", 0), ("B", 8), ("N", 16))
        ]
        manifest = {
            "inventory": {"modules": modules},
            "labels": [{"string_id": "G-1", "group_id": "G", "expected_count": 2}],
            "routes": [{"string_id": "L-1", "source_line_handle": "locked",
                        "source_polyline_xy": [[8, 1], [12, 1]],
                        "ordered_module_ids": ["B"]}],
            "unresolved": [{
                "label_candidates": [{"string_id": "G-1"}],
                "candidate_paths": [{
                    "source_line_handle": "wire", "terminal_handles": [],
                    "source_polyline_xy": [[0, 1], [20, 1]],
                    "module_intersections": [
                        {"module_id": "B", "center_offset": 0.0, "stations": [8, 12]},
                        {"module_id": "N", "center_offset": 0.0, "stations": [16, 20]},
                        {"module_id": "A", "center_offset": 0.0, "stations": [0, 4]},
                    ],
                }],
            }],
        }
        table = {"tables": [{"group_id": "G", "header_handle": "header", "rows": [
            {"string_id": "G-1", "count_candidates": [{"count": 2}]}
        ]}]}
        result = propose(manifest, table)["wire"]
        self.assertEqual(result["ordered_module_ids"], ["A", "N"])
        excluded, = result["excluded_bridge_intersections"]
        self.assertEqual((excluded["module_id"], excluded["owner"]), ("B", "L-1"))

    def test_layout_text_search_finds_count_layer_with_full_width_digits(self):
        doc = ezdxf.new()
        model = doc.modelspace()
        model.add_text("５块／串", dxfattribs={"layer": "count-text"})
        model.add_text("逆变器接入组串参数", dxfattribs={"layer": "grid"})
        model.add_line((0, 0), (2, 0), dxfattribs={"layer": "grid"})
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "table.dxf"
            doc.saveas(path)
            plan = inspect_dxf(path, "Model", [], ("TEXT", "LINE"), re.compile(r"[0-9]+\s*块\s*/\s*串"))
        selected, = plan["layouts"][0]["entities"]
        self.assertEqual((selected["text"], selected["layer"]), ("５块／串", "count-text"))
        self.assertEqual(plan["layouts"][0]["layer_type_counts"]["grid"]["LINE"], 1)
