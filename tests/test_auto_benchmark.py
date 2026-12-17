"""Tests for the multi-booklet benchmark runner."""

import json
import tempfile
import unittest
from pathlib import Path

import pv_topology.workflow.pipeline as pipeline
from pv_topology.evaluation.benchmark import load_manifest, run_benchmark
from test_auto_runner import ScriptedVLM, wiring_unlabeled_pdf


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.saved = (pipeline.WORKSPACE, pipeline.RUNS)
        pipeline.WORKSPACE = self.root
        pipeline.RUNS = self.root / "runs"

    def tearDown(self):
        pipeline.WORKSPACE, pipeline.RUNS = self.saved
        self.temp.cleanup()

    def test_manifest_booklet_is_run_and_scored_against_truth(self):
        wiring_unlabeled_pdf(self.root / "book.pdf")
        truth = {
            "modules": [{"id": "T1", "center": [42, 45]}, {"id": "T2", "center": [70, 45]}],
            "strings": [{"id": "S1", "module_ids": ["T1", "T2"]}],
        }
        (self.root / "truth.json").write_text(json.dumps(truth), encoding="utf-8")
        manifest = {"booklets": [
            {"name": "sample", "source": "book.pdf", "truth": "truth.json"},
        ]}
        (self.root / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
        entries = load_manifest(self.root / "manifest.json")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组件组串接线图"},
        ]}
        vlm = ScriptedVLM(triage, label={"found": True, "label_text": "Q1-01(2)", "string_id": "Q1-01",
                                         "count": 2})
        summary = run_benchmark(entries, vlm, manifest_dir=self.root,
                                runner_kwargs={"budget_seconds": 60.0})
        self.assertEqual(summary["booklets"], 1)
        self.assertEqual(summary["finished"], 1)
        item = summary["results"][0]
        self.assertEqual(item["name"], "sample")
        self.assertEqual(item["status"], "completed_with_unresolved")
        self.assertGreater(item["vlm_calls"], 0)
        metrics = item["metrics"]
        self.assertEqual(metrics["modules"]["matched"], 2)
        self.assertEqual(metrics["modules"]["recall"], 1.0)
        self.assertEqual(metrics["strings"]["member_exact"], 1)
        self.assertEqual(metrics["strings"]["edge_f1"], 1.0)
        self.assertEqual(metrics["full_truth"]["strings"]["strict_matched"], 1)
        self.assertEqual(metrics["full_truth"]["strings"]["strict_f1"], 1.0)
        aggregate = summary["metrics"]
        self.assertEqual(aggregate["booklets"], 1)
        self.assertEqual(aggregate["modules"]["recall"], 1.0)
        self.assertEqual(aggregate["modules"]["matched"], 2)
        self.assertEqual(aggregate["strings"]["member_exact"], 1)
        self.assertEqual(aggregate["strings"]["edge_f1"], 1.0)
        self.assertEqual(aggregate["full_truth"]["strings"]["strict_matched"], 1)
        self.assertEqual(aggregate["full_truth"]["strings"]["strict_f1"], 1.0)

    def test_missing_source_is_recorded_as_failed_booklet(self):
        triage = {"units": []}
        summary = run_benchmark([{"name": "missing", "source": "missing.pdf"}], ScriptedVLM(triage),
                                manifest_dir=self.root, runner_kwargs={"budget_seconds": 60.0})
        self.assertEqual(summary["finished"], 0)
        item = summary["results"][0]
        self.assertEqual(item["status"], "failed")
        self.assertIn("Drawing not found", item["error"])
        self.assertNotIn("metrics", summary)


if __name__ == "__main__":
    unittest.main()
