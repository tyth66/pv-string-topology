"""Exercise the distinction between a unique MPPT cell and a merged ambiguous cell."""
from pathlib import Path
import re
import tempfile
import unittest

import ezdxf

from pv_topology.extract.sources import inspect_dxf
from pv_topology.extract.cad.merge_regions import merge_cad_regions
from pv_topology.extract.access.dxf_tables import (
    BLANK_ROW_NOTE,
    _sequence_mppt_candidates,
    _sequence_mppt_evidence,
    access_rows,
    apply_access_tables,
    attach_access_tables,
    extract_tables,
)


class AccessTableTests(unittest.TestCase):
    @staticmethod
    def access_table(string_id, count=2, mppt="MPPT1"):
        row = {"string_id": string_id, "label_handle": "R", "row_y_range": [0, 10],
               "label_layer": "01",
               "count_candidates": [{"count": count, "text": f"{count}块/串", "handle": "C", "layer": "07-文字"}],
               "mppt_candidates": [{"mppt": mppt, "text": mppt, "handle": "M", "cell_y_range": [0, 10],
                                    "layer": "01", "column_anchor_x": 1, "boundary_handles": ["H"]}]}
        return {"group_id": "G", "header_text": "G逆变器接入组串参数", "header_handle": "H",
                "header_layer": "01", "top_line_handle": "H", "bounds": [0, 0, 100, 100],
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

    def test_cell_refs_use_each_text_entity_layer(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        for y in (0, 10, 20):
            layout.add_line((10, y), (30, y), dxfattribs={"layer": "grid"})
        for x in (10, 20):
            layout.add_line((x, 0), (x, 20), dxfattribs={"layer": "grid"})
        layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (15, 25)})
        layout.add_text("MPPT1", dxfattribs={"layer": "mppt", "insert": (12, 15)})
        layout.add_text("INV1-01", dxfattribs={"layer": "labels", "insert": (14, 15)})
        layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (18, 15)})
        tables, issues = extract_tables(layout, "grid", {"grid", "mppt", "labels", "counts"}, 0.05)
        self.assertEqual(issues, [])
        row, = access_rows("Model", "grid", tables, {})
        for key, layer in (("label_source_ref", "labels"), ("block_source_ref", "grid"),
                           ("mppt_source_ref", "mppt"), ("count_source_ref", "counts")):
            self.assertEqual(row[key]["layer"], layer)
            self.assertEqual(len(row[key]["entity_handles"]), 1)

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
        self.assertEqual(one["count_claims"][-1]["source_ref"]["layer"], "counts")
        self.assertEqual(three["expected_count"], 17)
        self.assertEqual(len(manifest["unresolved"]), 3)
        merged, = manifest["source"]["access_tables"][0]["ambiguous_mppt_cells"]
        self.assertEqual(merged["string_ids"], ["INV7-02", "INV7-03"])
        for candidate in merged["candidates"]:
            self.assertEqual(candidate["cell_y_range"], (0, 20))
            self.assertEqual(len(candidate["boundary_handles"]), 2)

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

    @staticmethod
    def sequence_table(layout, header="序号", sequences=(1, 2, 3, 4), unlabelled_count=None):
        for y in (0, 20, 30, 40, 50):
            layout.add_line((0, y), (100, y), dxfattribs={"layer": "grid"})
        layout.add_line((0, 10), (10, 10), dxfattribs={"layer": "grid"})
        for x in (0, 10, 20, 100):
            layout.add_line((x, 0), (x, 50), dxfattribs={"layer": "grid"})
        layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (50, 55)})
        if header is not None:
            layout.add_text(header, dxfattribs={"layer": "grid", "insert": (5, 45)})
        for seq, y in zip(sequences, (35, 25, 15, 5), strict=True):
            layout.add_text(str(seq), dxfattribs={"layer": "grid", "insert": (5, y)})
        for index, y in enumerate((35, 25), 1):
            layout.add_text(f"INV1-0{index}", dxfattribs={"layer": "grid", "insert": (60, y)})
            layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (85, y)})
        for mppt, y in (("MPPT1", 35), ("MPPT2", 25), ("MPPT3", 5), ("MPPT4", 15)):
            layout.add_text(mppt, dxfattribs={"layer": "grid", "insert": (35, y)})
        if unlabelled_count is not None:
            layout.add_text(unlabelled_count, dxfattribs={"layer": "counts", "insert": (90, 15)})

    def test_sequence_column_recovers_blank_rows_and_assigns_nearest_mppt(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        self.sequence_table(layout)
        tables, issues = extract_tables(layout, "grid", {"grid", "counts"}, 0.05)
        self.assertEqual(issues, [])
        table, = tables
        self.assertEqual(table["physical_row_count"], 4)
        self.assertEqual([row["seq"] for row in table["rows"]], [1, 2, 3, 4])
        self.assertEqual([row["string_id"] for row in table["rows"]], ["INV1-01", "INV1-02", None, None])
        for row, expected in zip(table["rows"][2:], ("MPPT4", "MPPT3"), strict=True):
            self.assertTrue(row["blank"])
            self.assertNotIn("reserved", row)
            self.assertEqual(row["blank_note"], BLANK_ROW_NOTE)
            self.assertEqual(row["count_candidates"], [])
            self.assertEqual([cell["mppt"] for cell in row["mppt_candidates"]], [expected])
            self.assertEqual((row["mppt_status"], row["mppt_basis"]),
                             ("inferred", "nearest_mppt_text_center"))
            self.assertTrue(row["sequence_handle"])
            self.assertEqual(len(row["row_boundary_handles"]), 2)

        rows = access_rows("Model", "grid", tables, {}, source_id="main", region_id="R1")
        self.assertEqual([row["seq"] for row in rows], [1, 2, 3, 4])
        self.assertEqual([row.get("mppt") for row in rows], ["MPPT1", "MPPT2", "MPPT4", "MPPT3"])
        for row in rows[2:]:
            self.assertTrue(row["blank"])
            self.assertNotIn("reserved", row)
            self.assertEqual(row["blank_note"], BLANK_ROW_NOTE)
            self.assertIsNone(row["string_id"])
            self.assertIsNone(row["terminal"])
            self.assertIsNone(row["count"])
            self.assertNotIn("label_source_ref", row)
            self.assertEqual((row["mppt_status"], row["mppt_basis"]),
                             ("inferred", "nearest_mppt_text_center"))
            self.assertTrue(row["mppt_source_ref"]["entity_handles"])
            self.assertIn(row["sequence_source_ref"]["entity_handles"][0], row["source_ref"]["entity_handles"])
            self.assertTrue(set(row["row_source_ref"]["entity_handles"]) <= set(row["source_ref"]["entity_handles"]))

    def test_sequence_candidates_use_the_grid_cell_and_keep_near_equidistant_candidates(self):
        cells = [
            {"mppt": "MPPT3", "anchor_y": 10, "text_center_y": 10,
             "grid_cell_y_range": (0, 20), "cell_y_range": (0, 10)},
            {"mppt": "MPPT4", "anchor_y": 12, "text_center_y": 12,
             "grid_cell_y_range": (0, 20), "cell_y_range": (10, 20)},
            {"mppt": "MPPT5", "anchor_y": 11.2, "text_center_y": 11.2,
             "grid_cell_y_range": (30, 50), "cell_y_range": (0, 20)},
        ]
        self.assertEqual(_sequence_mppt_candidates(cells, 11.2, 1.0), cells[:2])
        self.assertEqual(_sequence_mppt_candidates(cells, 12.0, 1.0), [cells[1]])
        self.assertEqual(_sequence_mppt_candidates(cells, 25.0, 1.0), [])
        candidates, status, basis = _sequence_mppt_evidence(cells, 11.2, [5, 15], 0.05)
        self.assertEqual((candidates, status, basis),
                         (cells[:2], "unresolved", "ambiguous_mppt_text_centers"))
        candidates, status, basis = _sequence_mppt_evidence(cells, 12.0, [5, 15], 0.05)
        self.assertEqual((candidates, status, basis),
                         ([cells[1]], "inferred", "nearest_mppt_text_center"))

    def test_sequence_blank_row_with_one_grid_mppt_keeps_direct_evidence(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        for y in (0, 20, 30):
            layout.add_line((0, y), (100, y), dxfattribs={"layer": "grid"})
        layout.add_line((0, 10), (10, 10), dxfattribs={"layer": "grid"})
        for x in (0, 10, 20, 100):
            layout.add_line((x, 0), (x, 30), dxfattribs={"layer": "grid"})
        layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (50, 35)})
        layout.add_text("序号", dxfattribs={"layer": "grid", "insert": (5, 25)})
        layout.add_text("1", dxfattribs={"layer": "grid", "insert": (5, 15)})
        layout.add_text("2", dxfattribs={"layer": "grid", "insert": (5, 5)})
        layout.add_text("MPPT1", dxfattribs={"layer": "grid", "insert": (35, 10)})
        layout.add_text("INV1-01", dxfattribs={"layer": "grid", "insert": (60, 15)})
        layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (85, 15)})
        tables, issues = extract_tables(layout, "grid", {"grid", "counts"}, 0.05)
        self.assertEqual(issues, [])
        table, = tables
        self.assertEqual([row["string_id"] for row in table["rows"]], ["INV1-01", None])
        blank = table["rows"][1]
        self.assertTrue(blank["blank"])
        self.assertNotIn("reserved", blank)
        self.assertEqual(blank["blank_note"], BLANK_ROW_NOTE)
        self.assertEqual([cell["mppt"] for cell in blank["mppt_candidates"]], ["MPPT1"])
        self.assertEqual((blank["mppt_status"], blank["mppt_basis"]), ("confirmed", "single_mppt_text"))
        blank_row, = access_rows("Model", "grid", tables, {})[1:]
        self.assertTrue(blank_row["blank"])
        self.assertNotIn("reserved", blank_row)
        self.assertEqual((blank_row["mppt"], blank_row["mppt_status"], blank_row["mppt_basis"]),
                         ("MPPT1", "confirmed", "single_mppt_text"))

    def test_access_rows_keep_legacy_reserved_rows_distinct_from_blanks(self):
        table = self.access_table("G-1")
        base = {"label_handle": None, "label_layer": None, "row_y_range": [0, 10],
                "row_boundary_handles": [], "count_candidates": [], "mppt_candidates": []}
        table["rows"].extend([
            {**base, "string_id": None, "blank": True, "blank_note": BLANK_ROW_NOTE},
            {**base, "string_id": None, "reserved": True, "reserved_note": "Printed as reserved in the source."},
        ])
        rows = access_rows("Model", "grid", [table], {})
        self.assertTrue(rows[1]["blank"])
        self.assertNotIn("reserved", rows[1])
        self.assertEqual(rows[1]["blank_note"], BLANK_ROW_NOTE)
        self.assertTrue(rows[2]["reserved"])
        self.assertNotIn("blank", rows[2])
        self.assertEqual(rows[2]["reserved_note"], "Printed as reserved in the source.")

    def test_sequence_recovery_falls_back_without_complete_native_row_evidence(self):
        cases = (
            ("missing header", {"header": None}),
            ("duplicate numbers", {"sequences": (1, 2, 2, 4)}),
            ("count without label", {"unlabelled_count": "2块/串"}),
        )
        for message, options in cases:
            with self.subTest(message=message):
                doc = ezdxf.new()
                layout = doc.modelspace()
                self.sequence_table(layout, **options)
                tables, _ = extract_tables(layout, "grid", {"grid", "counts"}, 0.05)
                table, = tables
                self.assertNotIn("physical_row_count", table)
                self.assertFalse(any(row.get("blank") or row.get("reserved") for row in table["rows"]))

    def test_selected_bounds_use_line_tolerance_at_native_grid_edges(self):
        doc = ezdxf.new()
        layout = doc.modelspace()
        self.sequence_table(layout)
        tables, issues = extract_tables(
            layout, "grid", {"grid", "counts"}, 0.05, bounds=[1e-8, 1e-8, 100 + 1e-8, 60])
        self.assertEqual(issues, [])
        table, = tables
        self.assertEqual(table["physical_row_count"], 4)
        self.assertEqual([row["seq"] for row in table["rows"]], [1, 2, 3, 4])
