"""Tests for pv_topology package contracts and task workspace storage."""

import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import pymupdf

import pv_topology.topology.compile as minimal_compile
import pv_topology.workflow.pipeline as pipeline
from pv_topology.contracts import (
    ARTIFACT_PATHS,
    ARTIFACT_SCHEMA_VERSIONS,
    TASK_SCHEMA_VERSION,
    stamp_artifact,
    validate_artifact,
    validate_task_record,
)
from pv_topology.workspace import TaskStore, write_json_atomic


class ContractVersionTests(unittest.TestCase):
    def test_task_versions_accept_legacy_and_current_but_not_future(self):
        self.assertEqual(validate_task_record({"source": "book.pdf"}), 0)
        self.assertEqual(validate_task_record({"schema_version": TASK_SCHEMA_VERSION}), TASK_SCHEMA_VERSION)
        with self.assertRaisesRegex(ValueError, "schema_version 99"):
            validate_task_record({"schema_version": 99})
        with self.assertRaisesRegex(ValueError, "invalid schema_version"):
            validate_task_record({"schema_version": "1"})
        with self.assertRaisesRegex(ValueError, "Unknown role"):
            validate_artifact("unknown", {})

    def test_artifact_stamping_only_versions_json_object_roles(self):
        self.assertEqual(stamp_artifact("task", {"source": "book.pdf"}),
                         {"source": "book.pdf", "schema_version": TASK_SCHEMA_VERSION})
        self.assertEqual(ARTIFACT_SCHEMA_VERSIONS["task"], TASK_SCHEMA_VERSION)
        labels = {"P1": [{"route_id": "r1"}]}
        self.assertIs(stamp_artifact("labels", labels), labels)
        self.assertEqual(validate_artifact("labels", labels), 0)
        self.assertEqual(ARTIFACT_PATHS["task"], "task.json")


class TaskStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = TaskStore(self.root)
        self.task_id = self.store.new_task_id()
        self.store.task_directory(self.task_id, create=True)

    def tearDown(self):
        self.temp.cleanup()

    def test_artifact_paths_versions_and_result_invalidation(self):
        self.assertEqual(self.store.write_artifact(self.task_id, "task", {"source": "book.pdf"}),
                         {"source": "book.pdf", "schema_version": TASK_SCHEMA_VERSION})
        self.assertEqual(self.store.read_artifact(self.task_id, "task")["schema_version"], TASK_SCHEMA_VERSION)
        for role, relative in ARTIFACT_PATHS.items():
            path = self.store.artifact_path(self.task_id, role)
            self.assertEqual(path, self.store.runs / self.task_id / relative)
        self.store.write_json(self.store.artifact_path(self.task_id, "units"), {"units": [], "decisions": {}})
        self.store.write_artifact(self.task_id, "result", {"status": "completed"})
        self.store.write_artifact(self.task_id, "topology", {"strings": []})
        self.store.write_artifact(self.task_id, "manifest", {"routes": []})
        self.store.invalidate_results(self.task_id)
        for role in ("result", "topology", "manifest", "issues"):
            self.assertFalse(self.store.artifact_path(self.task_id, role).exists())
        self.assertTrue(self.store.artifact_path(self.task_id, "task").is_file())
        self.assertTrue(self.store.artifact_path(self.task_id, "units").is_file())
        with self.assertRaisesRegex(ValueError, "has not been produced"):
            self.store.read_artifact(self.task_id, "result")
        with self.assertRaisesRegex(ValueError, "Unknown role"):
            self.store.artifact_path(self.task_id, "not-a-role")
        with self.assertRaisesRegex(ValueError, "Unknown task_id"):
            self.store.task_directory("f" * 32)

    def test_atomic_json_write_keeps_previous_file_on_failure(self):
        target = self.root / "nested" / "result.json"
        minimal_compile.write_json(target, {"ok": True})
        before = target.read_text(encoding="utf-8")
        self.assertEqual(json.loads(before), {"ok": True})
        self.assertTrue(before.endswith("\n"))
        with self.assertRaises(ValueError):
            write_json_atomic(target, {"bad": float("nan")})
        self.assertEqual(target.read_text(encoding="utf-8"), before)
        self.assertEqual([path.name for path in target.parent.iterdir() if path.name.startswith(".")], [])

    def test_task_lock_serializes_concurrent_writers(self):
        first_entered = threading.Event()
        second_entered = threading.Event()
        release = threading.Event()

        def hold_first():
            with self.store.lock(self.task_id):
                first_entered.set()
                release.wait(2)

        def hold_second():
            with self.store.lock(self.task_id):
                second_entered.set()

        first = threading.Thread(target=hold_first)
        second = threading.Thread(target=hold_second)
        first.start()
        self.assertTrue(first_entered.wait(2))
        second.start()
        self.assertFalse(second_entered.wait(0.1))
        release.set()
        second.join(2)
        first.join(2)
        self.assertTrue(second_entered.is_set())
        self.assertFalse(first.is_alive() or second.is_alive())


class PipelineWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.workspace = mock.patch.object(pipeline, "WORKSPACE", self.root)
        self.runs = mock.patch.object(pipeline, "RUNS", self.root / "runs")
        self.workspace.start()
        self.runs.start()

    def tearDown(self):
        self.runs.stop()
        self.workspace.stop()
        self.temp.cleanup()

    def test_discover_writes_versioned_artifacts_and_store_reads_legacy_tasks(self):
        with pymupdf.open() as document:
            document.new_page(width=40, height=40)
            document.save(self.root / "blank.pdf")
        found = pipeline.discover("blank.pdf")
        task_id = found["task_id"]
        store = pipeline.task_store()
        for role in ("task", "discovery", "units", "corrections"):
            data = json.loads(store.artifact_path(task_id, role).read_text(encoding="utf-8"))
            self.assertEqual(data["schema_version"], ARTIFACT_SCHEMA_VERSIONS[role])
        self.assertEqual(store.read_task(task_id)["schema_version"], TASK_SCHEMA_VERSION)
        legacy_id = "a" * 32
        legacy_dir = store.task_directory(legacy_id, create=True)
        (legacy_dir / "task.json").write_text(json.dumps({"source": "old.pdf", "drawing": "old.pdf"}), encoding="utf-8")
        self.assertEqual(store.read_task(legacy_id)["source"], "old.pdf")
        future_id = "b" * 32
        future_dir = store.task_directory(future_id, create=True)
        (future_dir / "task.json").write_text(json.dumps({"source": "new.pdf", "schema_version": 99}), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "not supported"):
            store.read_task(future_id)

    def test_extract_stamps_result_artifacts_and_returns_versioned_result(self):
        with pymupdf.open() as document:
            document.new_page(width=40, height=40)
            document.save(self.root / "blank.pdf")
        found = pipeline.discover("blank.pdf")
        result = pipeline.extract(found["task_id"])
        self.assertEqual(result["schema_version"], TASK_SCHEMA_VERSION)
        store = pipeline.task_store()
        for role in ("corrections", "manifest", "topology", "issues", "result"):
            self.assertEqual(store.read_artifact(found["task_id"], role)["schema_version"],
                             ARTIFACT_SCHEMA_VERSIONS[role])


if __name__ == "__main__":
    unittest.main()
