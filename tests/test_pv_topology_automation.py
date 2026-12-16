"""Tests for automation prompt/parser modules and compatibility aliases."""

import unittest
from pathlib import Path

import pv_topology.automation.runner as auto_runner
import pv_topology
from pv_topology.automation.consistency import read_consistent, read_keyed_consistent, read_majority_sequence
from pv_topology.automation.prompts import (
    ACCESS_SYSTEM,
    ELECTRICAL_SYSTEM,
    GLYPH_SYSTEM,
    LABEL_SYSTEM,
    OVERLAP_SYSTEM,
    PROMPT_VERSIONS,
    SCAN_SYSTEM,
    TRIAGE_SYSTEM,
    access_prompt,
    outline_prompt,
    triage_prompt,
)
from pv_topology.automation.tasks import (
    access_payload,
    electrical_payload,
    glyph_payload,
    label_payload,
    overlap_payload,
    outline_payload,
    scan_payload,
    triage_payload,
)
from pv_topology.extract.access import native_access_conflict
from pv_topology.extract.glyph.runs import glyph_text


class AutomationPackageTests(unittest.TestCase):
    def test_core_extraction_and_compile_modules_do_not_import_model_clients(self):
        root = Path(__file__).resolve().parents[1] / "pv_topology"
        modules = (
            "workflow/pipeline.py", "workflow/units.py", "topology/compile.py", "extract/calibration.py",
            "extract/region_extraction.py", "topology/corrections.py", "topology/merge.py",
            "topology/checks.py", "extract/pdf/strings.py", "extract/pdf/linework.py",
            "extract/cad/strings.py", "extract/cad/segmented.py", "extract/access/pdf_tables.py",
            "extract/access/dxf_tables.py", "extract/access/region.py",
        )
        for name in modules:
            text = (root / name).read_text(encoding="utf-8")
            self.assertNotIn("vision_client", text, name)
            self.assertNotIn("pv_topology.automation", text, name)
            self.assertNotIn("pv_topology.model", text, name)

    def test_prompt_versions_and_compatibility_exports(self):
        self.assertEqual(set(PROMPT_VERSIONS), {"triage", "access", "label", "electrical", "overlap", "scan", "glyph", "outline"})
        self.assertTrue(all(isinstance(version, int) and version > 0 for version in PROMPT_VERSIONS.values()))
        self.assertEqual(auto_runner.PROMPT_VERSIONS, PROMPT_VERSIONS)
        self.assertEqual(auto_runner.PIPELINE_VERSION, pv_topology.__version__)
        self.assertIs(auto_runner.TRIAGE_SYSTEM, TRIAGE_SYSTEM)
        self.assertIs(auto_runner.ACCESS_SYSTEM, ACCESS_SYSTEM)
        self.assertIs(auto_runner.LABEL_SYSTEM, LABEL_SYSTEM)
        self.assertIs(auto_runner.ELECTRICAL_SYSTEM, ELECTRICAL_SYSTEM)
        self.assertIs(auto_runner.OVERLAP_SYSTEM, OVERLAP_SYSTEM)
        self.assertIs(auto_runner.SCAN_SYSTEM, SCAN_SYSTEM)
        self.assertIs(auto_runner.GLYPH_SYSTEM, GLYPH_SYSTEM)
        self.assertIs(auto_runner._triage_prompt, triage_prompt)
        self.assertIs(auto_runner._access_prompt, access_prompt)
        self.assertIs(auto_runner._label_payload, label_payload)
        self.assertIs(auto_runner._native_access_conflict, native_access_conflict)

    def test_task_payload_parsers_keep_existing_contract(self):
        self.assertEqual(label_payload({"found": True, "label_text": "Q1-01(2)"}),
                         ("Q1-01", "Q1-01(2)", 2))
        self.assertIsNone(label_payload({"found": False}))
        columns, rows = access_payload({"rows": [{"string_id": "S1"}]})
        self.assertIsNone(columns)
        self.assertEqual(rows, [{"string_id": "S1"}])
        self.assertEqual(access_payload({"columns": ["string_id"], "rows": [["S1"]]}),
                         (["string_id"], [["S1"]]))
        self.assertEqual(electrical_payload({"found": True, "mppt": "MPPT1", "terminal": 2}),
                         {"mppt": "MPPT1", "terminal": "2"})
        self.assertEqual(glyph_payload({"glyphs": ["N", "1"]}, 2), ["N", "1"])
        self.assertEqual(glyph_payload({"glyphs": ["N", "\u2014"]}, 2), ["N", "-"])
        self.assertEqual(glyph_text(["G1", "G2", "G3"], {"G1": "N", "G2": "\u2014", "G3": "\u2212"}), "N--")
        self.assertIsNone(glyph_payload({"glyphs": ["N"]}, 2))
        self.assertEqual(outline_payload({"items": [
            {"index": 2, "is_module": False, "reason": "屋面构筑物"},
            {"index": 1, "is_module": True, "reason": "组件"},
        ]}, 2), [{"is_module": True, "reason": "组件"}, {"is_module": False, "reason": "屋面构筑物"}])
        self.assertIsNone(outline_payload({"items": [{"index": 1, "is_module": "yes", "reason": "x"}]}, 1))
        self.assertIn("候选轮廓", outline_prompt(2))
        self.assertEqual(overlap_payload({"units": [{"unit_id": "P1", "decision": "extract"}]}, ["P1"]),
                         {"P1": {"decision": "extract", "duplicate_of": None, "reason": "重叠页复核"}})
        self.assertIsNone(native_access_conflict([{"string_id": "S1", "mppt": "MPPT1"}]))

    def test_triage_and_scan_payload_parsers(self):
        parsed, errors = triage_payload({"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring", "wiring", "unknown"],
             "reason": "接线图", "regions": [
                 {"role": "wiring", "bounds": [0, 0, 10, 10]},
                 {"role": "access", "bbox": [1, 1, 2, 2]},
                 {"role": "invalid", "bounds": [0, 0, 1, 1]},
             ]},
            {"unit_id": "P2", "decision": "bogus"},
            "not-an-object",
        ]}, {"P1", "P2"})
        self.assertEqual(parsed["P1"]["roles"], ["wiring"])
        self.assertEqual(parsed["P1"]["regions"], [
            {"role": "wiring", "bounds": [0, 0, 10, 10]},
            {"role": "access", "bounds": [1, 1, 2, 2]},
        ])
        self.assertEqual(len(errors), 2)
        scan, error = scan_payload({"units": [
            {"unit_id": "P1", "decision": "reference"},
            {"unit_id": "P2", "decision": "extract", "reason": "完整阵列"},
        ]}, ["P1", "P2"])
        self.assertIsNone(error)
        self.assertEqual(scan["P2"]["decision"], "extract")
        self.assertEqual(scan_payload({"units": []}, ["P1"]), (None, "scan review omitted candidates"))
        self.assertEqual(scan_payload({}, ["P1"]), (None, "scan review response has no units array"))

    def test_consistency_helpers_require_repeated_or_majority_agreement(self):
        values = iter(["a", "a", "b"])
        self.assertEqual(read_consistent(lambda: next(values)), ("a", 2))
        values = iter(["a", "b", "a"])
        self.assertEqual(read_consistent(lambda: next(values)), ("a", 3))
        values = iter(["a", "b", "c"])
        self.assertEqual(read_consistent(lambda: next(values)), (None, 3))
        values = iter([["N", "B"], ["N", "C"], ["N", "C"]])
        self.assertEqual(read_majority_sequence(lambda: next(values), 2), (["N", "C"], 3))
        values = iter([["N", "B"], ["N", "C"], ["N", "B"]])
        self.assertEqual(read_majority_sequence(lambda: next(values), 2), (["N", "B"], 3))
        values = iter([["N", "B"], None, ["N", "C"]])
        self.assertEqual(read_majority_sequence(lambda: next(values), 2), (None, 3))
        values = iter([("id", "txt", 2), ("id", "other", 2), ("id", "x", 3)])
        self.assertEqual(read_keyed_consistent(lambda: next(values),
                                               lambda value: (value[0], value[2])),
                         (("id", "other", 2), 2))
        values = iter([None, ("a", "k1"), ("b", "k1")])
        self.assertEqual(read_keyed_consistent(lambda: next(values),
                                               lambda item: item[1] if item else None,
                                               attempts=3, ignore_none=True),
                         (("b", "k1"), 3))
        values = iter([None, None])
        self.assertEqual(read_keyed_consistent(lambda: next(values), lambda value: None,
                                               attempts=3, ignore_none=False), (None, 2))


if __name__ == "__main__":
    unittest.main()
