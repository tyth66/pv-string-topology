"""Tests for the multi-booklet benchmark runner."""

import json
import tempfile
import unittest
from pathlib import Path

from pv_topology.evaluation.benchmark import load_manifest, run_benchmark
from io import StringIO
from unittest.mock import patch

import pytest
pytest.importorskip("opensandbox")

from pv_agent.delivery import Review
from pv_agent.fact_baseline import fact_delivery
from pv_topology.contracts.bundle import read_delivery_directory
from pv_topology.evaluation.topology_eval import main as score
from pv_topology import tools
from pv_topology.workflow.engine_facts import export_engine_facts
from pv_topology.workflow.fact_validation import validate
from pv_topology.workspace.engine_proofs import load_engine_proofs
from pv_topology.workspace.fact_sources import observe_drawing, review_sources, task_inventory
from test_professional_observations import wiring_labeled_pdf
from test_minimal_pipeline import wiring_config


async def reviewed_booklet(root, source, references, settings, expected, thread, progress):
    store = tools.TaskStore(root)
    task = tools.discover(store, source, references)["task_id"]
    _, view = tools.view_unit(store, task, "P1")
    tools.view_unit(store, task, "P2")
    tools.classify_units(store, task, {
        "P1": {"decision": "extract", "roles": ["wiring"], "reason": "wiring"},
        "P2": {"decision": "ignore", "roles": [], "reason": "blank"},
    })
    tools.extract(store, task, wiring_config())
    issues = tools.read_artifact(store, task, "issues")["issues"]
    tools.extract(store, task, {"corrections": [
        dict(type="unresolved", issue_id=i["issue_id"], checked_refs=[view["source_ref"]],
             reason="No equipment labels on the wiring page or blank second page") for i in issues
    ]})
    exported = export_engine_facts(store, task)
    raw = json.dumps(exported["facts"])
    proofs = load_engine_proofs(store.root / "facts", raw)
    context = task_inventory(store.read_task(task))
    report = validate(raw, context=context, task_id=task, engine_proofs=proofs)
    views = [observe_drawing(store.root / "facts", context, task, unit)[0]["view_id"]
             for unit in context.units()]
    reviewed = review_sources(store.root / "facts", context, raw, task_id=task, view_ids=views,
                              basis="Reviewed paths", expected_count=expected, facts_digest=report.facts_digest)
    if "review_id" not in reviewed:
        return Review(problems=[{"type": "review_blocked", "detail": str(reviewed.get("blocking"))}])
    delivery = fact_delivery(store, task, expected, raw, reviewed["review_id"], None, settings=settings)
    return Review([], delivery)


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_manifest_booklet_is_run_and_scored_against_truth(self):
        wiring_labeled_pdf(self.root / "book.pdf")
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
        with patch("pv_agent.cli.run_station_agent", reviewed_booklet):
            summary = run_benchmark(entries, manifest_dir=self.root, budget_seconds=60)
        self.assertEqual(summary["booklets"], 1)
        self.assertEqual(summary["finished"], 1, summary)
        item = summary["results"][0]
        self.assertEqual(item["name"], "sample")
        self.assertEqual(item["status"], "completed_with_unresolved")
        directory = Path(item["bundle_path"])
        self.assertEqual(len(list(directory.glob("*.json"))), 5)
        with patch("sys.stdout", new_callable=StringIO) as output:
            self.assertEqual(score([str(directory), str(self.root / "truth.json")]), 0)
        self.assertEqual(json.loads(output.getvalue()), item["metrics"])
        with self.assertRaisesRegex(ValueError, "version differs"):
            read_delivery_directory(directory, version="another-run")
        (directory / "issues.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            score([str(directory), str(self.root / "truth.json")])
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
        summary = run_benchmark([{"name": "missing", "source": "missing.pdf"}], manifest_dir=self.root)
        self.assertEqual(summary["finished"], 0)
        item = summary["results"][0]
        self.assertEqual(item["status"], "failed")
        self.assertIn("Drawing not found", item["error"])
        self.assertNotIn("metrics", summary)


if __name__ == "__main__":
    unittest.main()


def test_local_agent_without_delivery_keeps_consumption_and_no_package(tmp_path, monkeypatch):
    from pv_agent.cli import run_local
    from test_agent_runtime import RecordingModel

    source = tmp_path / "book.pdf"
    wiring_labeled_pdf(source)
    model = RecordingModel(responses=["尚未交付"] * 5)
    from pi_script import script
    monkeypatch.setattr("pv_agent.pi_booklet.pi_executable", lambda settings: "pi")
    monkeypatch.setattr("pv_agent.pi_booklet._run_pi", script(model))
    result = run_local(source, {}, workspace=tmp_path / "runs", budget_seconds=60)
    assert result["status"] == "incomplete", result
    assert result["vlm_calls"] == len(model.calls) > 0
    assert "bundle_path" not in result
    assert json.loads(Path(result["report_path"]).read_text()) == result
