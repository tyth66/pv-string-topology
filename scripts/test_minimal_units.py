import json
import tempfile
import unittest
from pathlib import Path

from minimal_units import build_units, classify_units


DISCOVERY = {"mode": "pdf", "pages": [
    {"page": 1, "bounds_pt": [0, 0, 100, 100],
     "outline_clusters": [{"size_pt": [20, 10], "count": 60}],
     "linework_signatures": [{"count": 120}], "string_label_count": 0,
     "access_headings": [], "mppt_port_mentions": 0, "system_tokens": 0,
     "word_count": 10, "raster_coverage_fraction": 0, "stroke_paths": 120,
     "filled_rect_count": 0, "visual_hash": "0", "topology_title_hints": []},
    {"page": 2, "bounds_pt": [0, 0, 100, 100],
     "outline_clusters": [], "linework_signatures": [], "string_label_count": 0,
     "access_headings": ["组串编号", "MPPT"], "mppt_port_mentions": 4, "system_tokens": 0,
     "word_count": 30, "raster_coverage_fraction": 0, "stroke_paths": 0,
     "filled_rect_count": 0, "visual_hash": "1", "topology_title_hints": []},
]}


class UnitLedgerTests(unittest.TestCase):
    def test_pdf_units_carry_signals_and_suggestions(self):
        units = build_units(DISCOVERY)
        self.assertEqual([unit["unit_id"] for unit in units], ["P1", "P2"])
        self.assertEqual(units[0]["suggested"]["roles"], ["wiring"])
        self.assertEqual(units[0]["suggested"]["decision"], "extract")
        self.assertEqual(units[1]["suggested"]["roles"], ["access"])
        self.assertEqual(units[1]["suggested"]["decision"], "reference")

    def test_cad_layout_counts_modules_wires_and_labels(self):
        discovery = {"mode": "cad", "layouts": [{
            "layout": "Model", "outline_candidates": [{"layer": "组件", "count": 100}],
            "wire_candidates": [{"layer": "0直流电缆", "count": 70}],
            "string_anchors": [{"text": "A-01"}],
            "text_candidates": [{"role": "access_header", "layer": "01", "count": 6, "samples": []}],
        }]}
        unit = build_units(discovery)[0]
        self.assertEqual(unit["signals"]["module_layer"], "组件")
        self.assertEqual(unit["signals"]["module_like"], 100)
        self.assertEqual(unit["signals"]["label_count"], 1)
        self.assertEqual(unit["suggested"]["decision"], "extract")

    def test_decisions_are_validated_and_written(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / "units.json").write_text(json.dumps({"units": build_units(DISCOVERY), "decisions": {}}))
            summary = classify_units(directory, {
                "P1": {"roles": ["wiring"], "decision": "extract", "reason": "modules"},
                "P2": {"roles": ["access"], "decision": "reference", "duplicate_of": "P1",
                       "access": {"title": "直流配置表"}},
            })
            self.assertEqual((summary["extract"], summary["reference"]), (1, 1))
            ledger = json.loads((directory / "units.json").read_text())
            self.assertEqual(ledger["decisions"]["P2"]["duplicate_of"], "P1")
            self.assertEqual(ledger["decisions"]["P2"]["access"]["title"], "直流配置表")
            with self.assertRaises(ValueError):
                classify_units(directory, {"P1": {"roles": ["cover"], "decision": "ignore"}})


if __name__ == "__main__":
    unittest.main()
