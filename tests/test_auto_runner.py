"""Tests for the unattended AutoRunner and its VLM task boundaries."""

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

import ezdxf
import pymupdf

import pv_topology.workflow.pipeline as pipeline
import pv_topology
from pv_topology.model.vision_client import VisionNetworkError
from pv_topology.automation.prompts import PROMPT_VERSIONS
from pv_topology.automation.runner import (
    ACCESS_SYSTEM,
    ELECTRICAL_SYSTEM,
    GLYPH_SYSTEM,
    LABEL_SYSTEM,
    OVERLAP_SYSTEM,
    SCAN_SYSTEM,
    TRIAGE_SYSTEM,
    AutoRunner,
    _access_prompt,
    _label_payload,
    _normalized_bounds,
    _native_access_conflict,
    _triage_prompt,
)


def wiring_labeled_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        document.new_page(width=140, height=90)
        document.save(path)


def wiring_count_mismatch_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(4)", fontsize=8)
        document.save(path)


def vector_and_scanned_copy_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        pixmap = page.get_pixmap(matrix=pymupdf.Matrix(4, 4))
        scan = document.new_page(width=140, height=90)
        scan.insert_image(scan.rect, pixmap=pixmap)
        document.save(path)


def wiring_unlabeled_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        document.save(path)


def unlabeled_wiring_pages_pdf(path: Path, pages: int = 2) -> None:
    with pymupdf.open() as document:
        for _ in range(pages):
            page = document.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        document.save(path)


def two_labeled_pages_and_access_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        for label in ("Q1-01(2)", "Q1-02(2)"):
            page = document.new_page(width=140, height=90)
            for x in (32, 60):
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41), label, fontsize=8)
        document.new_page(width=140, height=90)
        document.save(path)


def access_pages_pdf(path: Path, pages: int = 2) -> None:
    with pymupdf.open() as document:
        for _ in range(pages):
            document.new_page(width=140, height=90)
        document.save(path)


def tall_access_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        document.new_page(width=220, height=600)
        document.save(path)


def overlap_wiring_pages_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        for count in (4, 2, 2):
            page = document.new_page(width=40 + 25 * count, height=90)
            for index in range(count):
                x = 20 + index * 25
                page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        document.save(path)


def blank_pages_pdf(path: Path, pages: int = 4) -> None:
    with pymupdf.open() as document:
        for _ in range(pages):
            document.new_page(width=100, height=60)
        document.save(path)


def wiring_and_access_dxf(path: Path) -> None:
    document = ezdxf.new()
    layout = document.modelspace()
    for name in ("modules", "cables", "labels"):
        document.layers.new(name)
    for x in (0, 60):
        layout.add_lwpolyline([(x, 0), (x + 40, 0), (x + 40, 10), (x, 10)],
                              close=True, dxfattribs={"layer": "modules"})
    layout.add_lwpolyline([(0, 5), (120, 5)], dxfattribs={"layer": "cables"})
    layout.add_text("INV1-01(2)", dxfattribs={"layer": "labels", "insert": (20, 15), "height": 2})
    for y in (40, 50, 60):
        layout.add_line((200, y), (240, y), dxfattribs={"layer": "grid"})
    for x in (200, 220, 240):
        layout.add_line((x, 40), (x, 60), dxfattribs={"layer": "grid"})
    layout.add_text("INV1逆变器接入组串参数", dxfattribs={"layer": "grid", "insert": (205, 65), "height": 2})
    layout.add_text("MPPT1", dxfattribs={"layer": "grid", "insert": (202, 45), "height": 2})
    layout.add_text("INV1-01", dxfattribs={"layer": "grid", "insert": (210, 45), "height": 2})
    layout.add_text("2块/串", dxfattribs={"layer": "counts", "insert": (225, 45), "height": 2})
    document.saveas(path)


def wiring_and_native_access_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        table = document.new_page(width=220, height=200)
        words = [
            ("逆变器接入表格", 5, 10), ("逆变器编号", 132, 10), ("Q1", 135, 35),
            ("MPPT编号", 5, 35), ("MPPT端子编号", 5, 47), ("组串编号", 5, 58), ("组串块数", 5, 69),
            ("MPPT1", 55, 35), ("2", 55, 47), ("01", 55, 58), ("2", 55, 69),
        ]
        for text, x, y in words:
            table.insert_text((x, y), text, fontsize=6, fontname="china-s")
        cell = next(word for word in table.get_text("words") if word[4] == "MPPT1")
        centre = (cell[1] + cell[3]) / 2
        for x in (cell[0] - 3, cell[2] + 3):
            table.draw_rect(pymupdf.Rect(x, centre - 2, x + 0.2, centre + 2), fill=(0, 0, 0), color=None)
        document.save(path)


class ScriptedVLM:
    def __init__(self, triage, access=None, label=None, electrical=None):
        self.triage = triage
        self.access = access
        self.label = label
        self.electrical = electrical
        self.calls = []

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        self.calls.append({"system": system, "prompt": prompt, "images": len(images or [])})
        if system == TRIAGE_SYSTEM:
            return self.triage
        if system == ACCESS_SYSTEM:
            return self.access
        if system == LABEL_SYSTEM:
            return self.label.pop(0) if isinstance(self.label, list) else self.label
        if system == ELECTRICAL_SYSTEM:
            return self.electrical
        raise AssertionError(f"unexpected system prompt: {system}")


class ConcurrentTriageVLM:
    def __init__(self, unit_ids):
        self.unit_ids = list(unit_ids)
        self.lock = threading.Lock()
        self.active = 0
        self.max_active = 0
        self.calls = 0

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system != TRIAGE_SYSTEM:
            raise AssertionError(f"unexpected system prompt: {system}")
        with self.lock:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        time.sleep(0.05)
        with self.lock:
            self.active -= 1
        return {"units": [
            {"unit_id": unit_id, "decision": "reference", "roles": ["notes"], "reason": "空白页"}
            for unit_id in self.unit_ids
        ]}


class ConcurrentLabelVLM:
    def __init__(self, unit_ids):
        self.unit_ids = list(unit_ids)
        self.lock = threading.Lock()
        self.active_label = 0
        self.max_active_label = 0
        self.label_calls = 0

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == TRIAGE_SYSTEM:
            return {"units": [
                {"unit_id": unit_id, "decision": "extract", "roles": ["wiring"],
                 "reason": "组件组串接线图"}
                for unit_id in self.unit_ids
            ]}
        if system == LABEL_SYSTEM:
            with self.lock:
                self.label_calls += 1
                self.active_label += 1
                self.max_active_label = max(self.max_active_label, self.active_label)
            time.sleep(0.05)
            with self.lock:
                self.active_label -= 1
            return {"found": True, "label_text": "Q1-01(2)", "string_id": "Q1-01", "count": 2}
        if system == ELECTRICAL_SYSTEM:
            return {"found": False}
        raise AssertionError(f"unexpected system prompt: {system}")


class ConcurrentElectricalVLM:
    def __init__(self):
        self.lock = threading.Lock()
        self.active_electrical = 0
        self.max_active_electrical = 0

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == TRIAGE_SYSTEM:
            return {"units": [
                {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "接线图"},
                {"unit_id": "P2", "decision": "extract", "roles": ["wiring"], "reason": "接线图"},
                {"unit_id": "P3", "decision": "extract", "roles": ["access"], "reason": "接入表"},
            ]}
        if system == ACCESS_SYSTEM:
            return {"columns": ["group_id", "inverter_id", "mppt", "terminal", "string_id", "count"],
                    "rows": [["Q1", None, "MPPT1", "PV1", "Q1-91", 2],
                             ["Q1", None, "MPPT2", "PV2", "Q1-92", 2]]}
        if system == ELECTRICAL_SYSTEM:
            with self.lock:
                self.active_electrical += 1
                self.max_active_electrical = max(self.max_active_electrical, self.active_electrical)
            time.sleep(0.05)
            with self.lock:
                self.active_electrical -= 1
            terminal = "PV1" if "Q1-01" in prompt else "PV2"
            return {"found": True, "inverter_id": "Q1", "mppt": "MPPT1", "terminal": terminal}
        raise AssertionError(f"unexpected system prompt: {system}")


class ConcurrentAccessVLM:
    def __init__(self, unit_ids):
        self.unit_ids = list(unit_ids)
        self.lock = threading.Lock()
        self.active_access = 0
        self.max_active_access = 0

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == TRIAGE_SYSTEM:
            return {"units": [
                {"unit_id": unit_id, "decision": "extract", "roles": ["access"], "reason": "逆变器接入表"}
                for unit_id in self.unit_ids
            ]}
        if system == ACCESS_SYSTEM:
            with self.lock:
                self.active_access += 1
                self.max_active_access = max(self.max_active_access, self.active_access)
            time.sleep(0.05)
            with self.lock:
                self.active_access -= 1
            return {"columns": ["group_id", "inverter_id", "mppt", "terminal", "string_id", "count"],
                    "rows": [["Q1", None, "MPPT1", "PV1", "Q1-01", 16]]}
        if system == ELECTRICAL_SYSTEM:
            return {"found": False}
        if system == LABEL_SYSTEM:
            return {"found": False}
        raise AssertionError(f"unexpected system prompt: {system}")


class SlicedAccessVLM:
    def __init__(self, rows=None):
        self.access_image_counts = []
        self.rows = rows if rows is not None else [["Q1", None, "MPPT1", "PV1", "Q1-01", 16]]

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == TRIAGE_SYSTEM:
            return {"units": [
                {"unit_id": "P1", "decision": "extract", "roles": ["access"], "reason": "逆变器接入表"},
            ]}
        if system == ACCESS_SYSTEM:
            self.access_image_counts.append(len(images or []))
            return {"columns": ["group_id", "inverter_id", "mppt", "terminal", "string_id", "count"],
                    "rows": self.rows}
        if system in (ELECTRICAL_SYSTEM, LABEL_SYSTEM):
            return {"found": False}
        raise AssertionError(f"unexpected system prompt: {system}")


class OverlapVLM:
    def __init__(self):
        self.overlap_calls = 0
        self.overlap_images = 0

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == TRIAGE_SYSTEM:
            return {"units": [
                {"unit_id": f"P{index}", "decision": "extract", "roles": ["wiring"], "reason": "接线图"}
                for index in (1, 2, 3)
            ]}
        if system == OVERLAP_SYSTEM:
            self.overlap_calls += 1
            self.overlap_images = len(images or [])
            return {"units": [
                {"unit_id": "P1", "decision": "extract", "duplicate_of": None, "reason": "覆盖全部组件"},
                {"unit_id": "P2", "decision": "reference", "duplicate_of": None, "reason": "总图已覆盖"},
                {"unit_id": "P3", "decision": "reference", "duplicate_of": None, "reason": "总图已覆盖"},
            ]}
        if system in (LABEL_SYSTEM, ELECTRICAL_SYSTEM):
            return {"found": False}
        raise AssertionError(f"unexpected system prompt: {system}")


class UnstableOverlapVLM(OverlapVLM):
    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == OVERLAP_SYSTEM:
            self.overlap_calls += 1
            self.overlap_images = len(images or [])
            choices = (
                ("extract", "reference", "reference"),
                ("extract", "extract", "reference"),
                ("reference", "extract", "reference"),
            )
            decisions = choices[min(self.overlap_calls - 1, len(choices) - 1)]
            return {"units": [
                {"unit_id": f"P{index}", "decision": decision, "duplicate_of": None, "reason": "重叠判断"}
                for index, decision in enumerate(decisions, 1)
            ]}
        return super().ask_json(system=system, prompt=prompt, images=images, max_tokens=max_tokens)


class FailingOverlapVLM(OverlapVLM):
    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == OVERLAP_SYSTEM:
            self.overlap_calls += 1
            raise VisionNetworkError("overlap timeout")
        return super().ask_json(system=system, prompt=prompt, images=images, max_tokens=max_tokens)


class ScanReviewVLM:
    def __init__(self):
        self.scan_calls = 0
        self.scan_images = 0

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system == TRIAGE_SYSTEM:
            return {"units": [
                {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "矢量接线图"},
                {"unit_id": "P2", "decision": "extract", "roles": ["wiring"], "reason": "扫描接线图"},
            ]}
        if system == SCAN_SYSTEM:
            self.scan_calls += 1
            self.scan_images = len(images or [])
            return {"units": [
                {"unit_id": "P2", "decision": "reference", "reason": "仅局部示意，不可逐串提取"},
            ]}
        if system in (LABEL_SYSTEM, ELECTRICAL_SYSTEM):
            return {"found": False}
        raise AssertionError(f"unexpected system prompt: {system}")


class GlyphVLM:
    def __init__(self, glyphs):
        self.glyphs = glyphs

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system != GLYPH_SYSTEM:
            raise AssertionError(f"unexpected system prompt: {system}")
        return {"glyphs": self.glyphs}


class AutoRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.saved = (pipeline.WORKSPACE, pipeline.RUNS)
        pipeline.WORKSPACE = self.root
        pipeline.RUNS = self.root / "runs"

    def tearDown(self):
        pipeline.WORKSPACE, pipeline.RUNS = self.saved
        self.temp.cleanup()

    def test_two_page_pdf_completes_with_vlm_access_transcription(self):
        wiring_labeled_pdf(self.root / "booklet.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组件组串接线图"},
            {"unit_id": "P2", "decision": "extract", "roles": ["access"], "reason": "逆变器接入表"},
        ]}
        access = {"columns": ["group_id", "inverter_id", "mppt", "terminal", "string_id", "count"],
                  "rows": [["Q1", None, "MPPT1", "PV1", "Q1-01", 2]]}
        vlm = ScriptedVLM(triage, access=access)
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("booklet.pdf")
        self.assertEqual(report["result"]["status"], "completed", report)
        self.assertEqual(report["vlm_calls"], 3)
        self.assertEqual(len(report["triage_errors"]), 0)
        topology = pipeline.read_artifact(report["task_id"], "topology")
        self.assertEqual([string["string_id"] for string in topology["strings"]], ["Q1-01"])
        connection = topology["electrical_topology"]["string_connections"][0]
        self.assertEqual((connection["inverter_id"], connection["mppt"], connection["terminal"]),
                         ("Q1", "MPPT1", "PV1"))
        self.assertEqual(connection["terminal_status"], "confirmed")
        saved = json.loads((pipeline.RUNS / report["task_id"] / "auto_report.json").read_text())
        self.assertEqual(saved["result"]["status"], "completed")

    def test_single_pdf_wiring_region_uses_full_page_bounds(self):
        wiring_labeled_pdf(self.root / "booklet.pdf")
        triage = {"units": [{
            "unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组串接线图",
            "regions": [{"role": "wiring", "bounds": [100, 100, 500, 500]}],
        }]}
        runner = AutoRunner(ScriptedVLM(triage), budget_seconds=60.0)
        report = runner.run_file("booklet.pdf")
        units = pipeline.read_artifact(report["task_id"], "units")
        bounds = units["decisions"]["P1"]["regions"][0]["bounds"]
        self.assertEqual(bounds, [0.0, 0.0, 140.0, 90.0])

    def test_missing_label_is_read_from_crop_and_corrected(self):
        wiring_unlabeled_pdf(self.root / "unlabeled.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组件组串接线图"},
        ]}
        label = {"found": True, "label_text": "Q1-01(2)", "string_id": "Q1-01", "count": 2}
        vlm = ScriptedVLM(triage, label=label)
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("unlabeled.pdf")
        self.assertEqual(len(report["label_attempts"]), 1)
        self.assertTrue(report["label_attempts"][0]["found"])
        self.assertEqual(len(report["rounds"]), 1)
        self.assertEqual(report["result"]["status"], "completed_with_unresolved")
        self.assertEqual(report["unresolved_deferred"], 3)
        self.assertNotIn("missing_label", report["issues_by_type"])
        self.assertIn("missing_mppt", report["issues_by_type"])
        task = report["task_id"]
        topology = pipeline.read_artifact(task, "topology")
        self.assertEqual([string["string_id"] for string in topology["strings"]], ["Q1-01"])
        self.assertEqual(topology["strings"][0]["ordered_module_ids"], ["P1-Q0", "P1-Q1"])
        self.assertEqual(topology["strings"][0]["edges"], [["P1-Q0", "P1-Q1"]])
        label_call = vlm.calls[-1]
        self.assertEqual(label_call["system"], LABEL_SYSTEM)
        self.assertEqual(label_call["images"], 1)

    def test_unreadable_label_and_missing_device_fields_are_deferred_after_review(self):
        wiring_unlabeled_pdf(self.root / "unreadable.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组件组串接线图"},
        ]}
        vlm = ScriptedVLM(triage, label={"found": False})
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("unreadable.pdf")
        self.assertEqual(report["result"]["status"], "completed_with_unresolved")
        self.assertEqual(report["unresolved_deferred"], 5)
        self.assertEqual(report["issues_by_type"]["missing_label"], {"open": 0, "unresolved": 1})
        self.assertIn("missing_mppt", report["issues_by_type"])
        self.assertEqual(report["issues_by_type"]["no_labels"], {"open": 0, "unresolved": 1})

    def test_conflicting_label_reads_are_not_used_as_a_correction(self):
        wiring_unlabeled_pdf(self.root / "conflict.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组件组串接线图"},
        ]}
        label = [
            {"found": True, "label_text": "Q1-01(2)", "string_id": "Q1-01", "count": 2},
            {"found": True, "label_text": "Q1-02(2)", "string_id": "Q1-02", "count": 2},
            {"found": True, "label_text": "Q1-03(2)", "string_id": "Q1-03", "count": 2},
        ]
        vlm = ScriptedVLM(triage, label=label)
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("conflict.pdf")
        self.assertEqual(report["label_attempts"][0]["reads"], 3)
        self.assertFalse(report["label_attempts"][0]["found"])
        self.assertEqual(report["result"]["status"], "completed_with_unresolved")
        self.assertEqual(report["issues_by_type"]["missing_label"], {"open": 0, "unresolved": 1})
        topology = pipeline.read_artifact(report["task_id"], "topology")
        self.assertNotIn(topology["strings"][0]["string_id"], {"Q1-01", "Q1-02", "Q1-03"})

    def test_invalid_triage_leaves_units_pending(self):
        wiring_unlabeled_pdf(self.root / "pending.pdf")
        vlm = ScriptedVLM({"units": []})
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("pending.pdf")
        self.assertEqual(report["result"]["status"], "needs_classification")
        self.assertEqual([unit for unit in report["result"]["pending_units"]], ["P1"])
        self.assertEqual(report["vlm_calls"], 2)
        self.assertTrue(report["triage_errors"])

    def test_zero_budget_stops_before_model_calls(self):
        wiring_unlabeled_pdf(self.root / "budget.pdf")
        vlm = ScriptedVLM({"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "接线图"}]})
        runner = AutoRunner(vlm, budget_seconds=0.0)
        report = runner.run_file("budget.pdf")
        self.assertTrue(report["budget_exhausted"])
        self.assertEqual(report["vlm_calls"], 0)
        self.assertEqual(report["result"]["status"], "needs_classification")
        self.assertEqual(vlm.calls, [])

    def test_triage_batches_use_parallel_model_calls(self):
        blank_pages_pdf(self.root / "parallel.pdf", pages=4)
        vlm = ConcurrentTriageVLM(["P1", "P2", "P3", "P4"])
        runner = AutoRunner(vlm, budget_seconds=60.0, triage_batch_size=1, concurrency=4)
        report = runner.run_file("parallel.pdf")
        self.assertGreaterEqual(vlm.max_active, 2)
        self.assertEqual(report["vlm_calls"], 4)
        self.assertEqual(report["triage_errors"], [])
        self.assertEqual(report["classification"]["pending"], 0)

    def test_missing_label_reads_use_parallel_model_calls(self):
        unlabeled_wiring_pages_pdf(self.root / "two-unlabeled.pdf", pages=2)
        vlm = ConcurrentLabelVLM(["P1", "P2"])
        runner = AutoRunner(vlm, budget_seconds=60.0, concurrency=4)
        report = runner.run_file("two-unlabeled.pdf")
        self.assertGreaterEqual(vlm.max_active_label, 2)
        self.assertGreaterEqual(vlm.label_calls, 4)
        self.assertEqual(len(report["label_attempts"]), 2)
        self.assertEqual(report["triage_errors"], [])

    def test_electrical_field_lookups_use_parallel_model_calls(self):
        two_labeled_pages_and_access_pdf(self.root / "two-labels.pdf")
        vlm = ConcurrentElectricalVLM()
        runner = AutoRunner(vlm, budget_seconds=60.0, concurrency=4)
        report = runner.run_file("two-labels.pdf")
        self.assertGreaterEqual(vlm.max_active_electrical, 2)
        self.assertEqual(report["triage_errors"], [])
        topology = pipeline.read_artifact(report["task_id"], "topology")
        connections = {row["string_id"]: row
                       for row in topology["electrical_topology"]["string_connections"]}
        self.assertEqual(set(connections), {"Q1-01", "Q1-02"})
        for string_id, connection in connections.items():
            expected_terminal = "PV1" if string_id == "Q1-01" else "PV2"
            self.assertEqual((connection["mppt"], connection["terminal"]),
                             ("MPPT1", expected_terminal))
            self.assertEqual(connection["terminal_status"], "confirmed")

    def test_access_table_transcriptions_use_parallel_model_calls(self):
        access_pages_pdf(self.root / "two-tables.pdf", pages=2)
        vlm = ConcurrentAccessVLM(["P1", "P2"])
        runner = AutoRunner(vlm, budget_seconds=60.0, concurrency=4)
        report = runner.run_file("two-tables.pdf")
        self.assertGreaterEqual(vlm.max_active_access, 2)
        self.assertEqual(report["triage_errors"], [])
        self.assertEqual(report["access_errors"], [])

    def test_tall_access_table_is_sent_as_overlapping_slices(self):
        tall_access_pdf(self.root / "tall-table.pdf")
        vlm = SlicedAccessVLM()
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("tall-table.pdf")
        self.assertEqual(report["triage_errors"], [])
        self.assertEqual(report["access_errors"], [])
        self.assertGreaterEqual(len(vlm.access_image_counts), 2)
        self.assertTrue(all(count > 1 for count in vlm.access_image_counts))
        self.assertEqual(report["access_tables"], 1)

    def test_tiled_access_table_deduplicates_adjacent_nonblank_rows(self):
        tall_access_pdf(self.root / "tall-duplicates.pdf")
        rows = [
            ["Q1", None, "MPPT1", "PV1", "Q1-01", 16],
            ["Q1", None, "MPPT1", "PV1", "Q1-01", 16],
            ["Q1", None, "MPPT2", "PV2", None, 0],
            ["Q1", None, "MPPT3", "PV3", None, 0],
        ]
        vlm = SlicedAccessVLM(rows=rows)
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("tall-duplicates.pdf")
        self.assertEqual(report["access_errors"], [])
        manifest = pipeline.read_artifact(report["task_id"], "manifest")
        self.assertEqual([row.get("string_id") for row in manifest.get("access_rows", [])],
                         ["Q1-01", None, None])

    def test_overlap_review_is_resolved_by_model_and_reclassified(self):
        overlap_wiring_pages_pdf(self.root / "overlap.pdf")
        vlm = OverlapVLM()
        report = AutoRunner(vlm, budget_seconds=60.0).run_file("overlap.pdf")
        self.assertEqual(vlm.overlap_calls, 2)
        self.assertEqual(report["overlap_reads"], 2)
        self.assertEqual(vlm.overlap_images, 3)
        self.assertEqual(report["overlap_review"]["overview"], "P1")
        self.assertEqual(report["overlap_resolution"]["P2"]["decision"], "reference")
        ledger = pipeline.read_artifact(report["task_id"], "units")
        self.assertEqual(ledger["decisions"]["P1"]["decision"], "extract")
        self.assertEqual(ledger["decisions"]["P2"]["decision"], "reference")
        self.assertEqual(ledger["decisions"]["P3"]["decision"], "reference")

    def test_unstable_overlap_review_falls_back_to_overview_counts(self):
        overlap_wiring_pages_pdf(self.root / "overlap-fallback.pdf")
        vlm = UnstableOverlapVLM()
        report = AutoRunner(vlm, budget_seconds=60.0).run_file("overlap-fallback.pdf")
        self.assertTrue(report.get("overlap_fallback"))
        self.assertEqual(report["overlap_resolution"]["P1"]["decision"], "extract")
        self.assertEqual(report["overlap_resolution"]["P2"]["decision"], "reference")
        ledger = pipeline.read_artifact(report["task_id"], "units")
        self.assertEqual(ledger["decisions"]["P1"]["decision"], "extract")
        self.assertEqual(ledger["decisions"]["P2"]["decision"], "reference")
        self.assertEqual(ledger["decisions"]["P3"]["decision"], "reference")

    def test_failed_overlap_review_model_call_uses_counts_fallback(self):
        overlap_wiring_pages_pdf(self.root / "overlap-timeout.pdf")
        vlm = FailingOverlapVLM()
        report = AutoRunner(vlm, budget_seconds=60.0).run_file("overlap-timeout.pdf")
        self.assertTrue(report.get("overlap_fallback"))
        self.assertEqual(report["overlap_resolution"]["P1"]["decision"], "extract")
        ledger = pipeline.read_artifact(report["task_id"], "units")
        self.assertEqual(ledger["decisions"]["P2"]["decision"], "reference")

    def test_unhandled_deferrable_issue_is_closed_as_unresolved(self):
        wiring_count_mismatch_pdf(self.root / "count.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "接线图"},
        ]}
        vlm = ScriptedVLM(triage, label={"found": False}, electrical={"found": False})
        report = AutoRunner(vlm, budget_seconds=60.0).run_file("count.pdf")
        self.assertEqual(report["result"]["status"], "completed_with_unresolved")
        self.assertEqual(report["issues_by_type"]["pdf_plan_count"], {"open": 0, "unresolved": 1})

    def test_scan_review_can_downgrade_schematic_page_to_reference(self):
        vector_and_scanned_copy_pdf(self.root / "scan-review.pdf")
        vlm = ScanReviewVLM()
        report = AutoRunner(vlm, budget_seconds=60.0).run_file("scan-review.pdf")
        self.assertEqual(vlm.scan_calls, 1)
        self.assertEqual(vlm.scan_images, 1)
        ledger = pipeline.read_artifact(report["task_id"], "units")
        self.assertEqual(ledger["decisions"]["P2"]["decision"], "reference")
        self.assertEqual(ledger["decisions"]["P2"]["roles"], ["system"])
        self.assertEqual(report["result"]["pending_units"], [])

    def test_glyph_map_is_confirmed_by_two_reads(self):
        vlm = GlyphVLM(["N", "B"])
        runner = AutoRunner(vlm, budget_seconds=60.0)
        runner._started = runner._now()
        mapping, reads = runner._glyph_map_for_job([{"id": "G1"}, {"id": "G2"}], [b"atlas"])
        self.assertEqual(mapping, {"G1": "N", "G2": "B"})
        self.assertEqual(reads, 2)

    def test_glyph_map_reads_prepared_glyph_atlas(self):
        task_id = "a" * 32
        region = pipeline.RUNS / task_id / "regions" / "P1-R1"
        region.mkdir(parents=True)
        (region / "atlas.png").write_bytes(b"atlas")
        (region / "prepared.json").write_text(json.dumps({
            "glyphs": [{"id": "G1"}, {"id": "G2"}],
            "glyph_review_sheets": ["atlas.png"],
        }), encoding="utf-8")
        result = {"label_candidates": 1, "region_results": {
            "P1-R1": {"role": "wiring", "status": "done"}}}
        report = {}
        vlm = GlyphVLM(["N", "1"])
        runner = AutoRunner(vlm, budget_seconds=60.0)
        runner._started = runner._now()
        mapping = runner._resolve_glyph_map(task_id, result, report)
        self.assertEqual(mapping, {"G1": "N", "G2": "1"})
        self.assertEqual(report["glyph_mapping"]["glyphs"], 2)

    def test_native_access_conflict_detects_compound_string_ids(self):
        rows = [
            {"string_id": "S1", "mppt": "MPPT1"},
            {"string_id": "S1", "mppt": "MPPT2"},
            {"string_id": "S2", "mppt": "MPPT1"},
        ]
        conflict = _native_access_conflict(rows)
        self.assertEqual(conflict["compound_strings"], 1)
        self.assertIn("S1", conflict["sample"])
        self.assertIsNone(_native_access_conflict([
            {"string_id": "S1", "mppt": "MPPT1"},
            {"string_id": "S2", "mppt": "MPPT1"},
        ]))

    def test_conflicting_vlm_access_table_is_rejected(self):
        access_pages_pdf(self.root / "conflicting-table.pdf", pages=1)
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["access"], "reason": "接入表"},
        ]}
        access = {
            "columns": ["group_id", "inverter_id", "mppt", "terminal", "string_id", "count"],
            "rows": [
                ["Q1", None, "MPPT1", "1", "Q1-01", 2],
                ["Q1", None, "MPPT2", "2", "Q1-01", 2],
            ],
        }
        vlm = ScriptedVLM(triage, access=access, label={"found": False}, electrical={"found": False})
        report = AutoRunner(vlm, budget_seconds=60.0).run_file("conflicting-table.pdf")
        self.assertTrue(any("conflicting" in error.get("error", "") for error in report["access_errors"]))

    def test_triage_prompt_separates_layout_from_wiring(self):
        prompt = _triage_prompt([{"unit_id": "P1", "kind": "page", "signals": {}}])
        self.assertIn("组件布置图", prompt)
        self.assertIn("沿组件阵列标有组串编号", prompt)
        self.assertIn("单线系统图不是 access", prompt)
        self.assertIn("不要标 wiring", prompt)

    def test_access_prompt_includes_native_conflict_hint(self):
        prompt = _access_prompt(1, {"sample": {"S1": [["Q1", None, "MPPT1", "1"],
                                                       ["Q1", None, "MPPT2", "2"]]}})
        self.assertIn("S1", prompt)
        self.assertIn("不要把相邻 MPPT 列混入", prompt)

    def test_region_bbox_conversion_handles_pdf_and_cad_axes(self):
        outer = [0.0, 0.0, 200.0, 100.0]
        self.assertEqual(_normalized_bounds([250, 250, 750, 750], outer, y_up=False),
                         [50.0, 25.0, 150.0, 75.0])
        self.assertEqual(_normalized_bounds([0, 0, 1000, 500], outer, y_up=True),
                         [0.0, 50.0, 200.0, 100.0])
        self.assertIsNone(_normalized_bounds([100, 100, 50, 50], outer, y_up=False))
        self.assertIsNone(_normalized_bounds([0, 0, 1001, 500], outer, y_up=False))

    def test_label_payload_extracts_count_and_identifier(self):
        self.assertEqual(_label_payload({"found": True, "label_text": "Q1-01(2)"}),
                         ("Q1-01", "Q1-01(2)", 2))
        self.assertEqual(_label_payload({"found": True, "string_id": "S01", "count": "14"}),
                         ("S01", None, 14))
        self.assertIsNone(_label_payload({"found": False}))
        self.assertIsNone(_label_payload({"found": True, "label_text": None, "string_id": ""}))

    def test_electrical_fields_are_read_from_access_table_view(self):
        wiring_labeled_pdf(self.root / "mismatch.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组件组串接线图"},
            {"unit_id": "P2", "decision": "extract", "roles": ["access"], "reason": "逆变器接入表"},
        ]}
        access = {"columns": ["group_id", "inverter_id", "mppt", "terminal", "string_id", "count"],
                  "rows": [["Q1", None, "MPPT1", "PV1", "Q1-99", 2]]}
        electrical = {"found": True, "inverter_id": "Q1", "mppt": "MPPT1", "terminal": "PV1"}
        vlm = ScriptedVLM(triage, access=access, electrical=electrical)
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("mismatch.pdf")
        self.assertEqual(report["result"]["status"], "completed_with_unresolved")
        self.assertEqual(report["unresolved_deferred"], 2)
        self.assertEqual(report["issues_by_type"]["access_row_missing"], {"open": 0, "unresolved": 1})
        self.assertEqual(report["issues_by_type"]["access_row_unmatched"], {"open": 0, "unresolved": 1})
        self.assertNotIn("missing_mppt", report["issues_by_type"])
        self.assertNotIn("missing_terminal", report["issues_by_type"])
        fields = {attempt.get("field") for attempt in report["electrical_attempts"] if attempt["found"]}
        self.assertEqual(fields, {"mppt", "terminal"})
        self.assertEqual(report["vlm_calls"], 4)
        topology = pipeline.read_artifact(report["task_id"], "topology")
        connection = topology["electrical_topology"]["string_connections"][0]
        self.assertEqual((connection["inverter_id"], connection["mppt"], connection["terminal"]),
                         ("Q1", "MPPT1", "PV1"))
        self.assertEqual(connection["mppt_status"], "confirmed")
        self.assertEqual(connection["terminal_status"], "confirmed")

    def test_conflicted_string_ids_blocks_auto_electrical_corrections(self):
        document = {"issues": [
            {"type": "access_table_conflict", "string_id": "NB1"},
            {"type": "access_row_missing", "string_id": "NB3"},
            {"type": "missing_mppt", "string_id": "NB2"},
            {"type": "shared_access_row", "string_id": "NB4"},
            {"type": "access_row_unmatched", "string_id": None},
        ]}
        self.assertEqual(AutoRunner._conflicted_string_ids(document), {"NB1", "NB4"})

    def test_cad_layout_wiring_and_access_table_are_triaged_and_extracted(self):
        wiring_and_access_dxf(self.root / "booklet.dxf")
        triage = {"units": [
            {"unit_id": "L1", "decision": "extract", "roles": ["wiring", "access"],
             "reason": "组件组串接线和逆变器接入表"},
            {"unit_id": "L2", "decision": "ignore", "roles": [], "reason": "空白布局"},
        ]}
        vlm = ScriptedVLM(triage)
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("booklet.dxf")
        self.assertEqual(report["result"]["status"], "completed_with_unresolved")
        self.assertEqual(report["triage_errors"], [])
        self.assertEqual(report["access_errors"], [])
        self.assertEqual(len(vlm.calls), 1)
        self.assertEqual(report["issues_by_type"]["inferred_inverter"], {"open": 0, "unresolved": 1})
        self.assertEqual(report["issues_by_type"]["missing_terminal"], {"open": 0, "unresolved": 1})
        topology = pipeline.read_artifact(report["task_id"], "topology")
        self.assertEqual([string["string_id"] for string in topology["strings"]], ["INV1-01"])
        connection = topology["electrical_topology"]["string_connections"][0]
        self.assertEqual((connection["inverter_id"], connection["mppt"], connection["terminal"]),
                         (None, "MPPT1", None))
        self.assertEqual(connection["inverter_candidate"], "INV1")
        self.assertEqual(topology["strings"][0]["evidence_status"]["inverter_id"], "unresolved")
        self.assertEqual(connection["inverter_status"], "unresolved")
        self.assertEqual(connection["mppt_status"], "confirmed")
        self.assertEqual(topology["electrical_topology"]["mppts"], [])
        self.assertEqual(topology["summary"]["strings_with_inverter"], 0)

    def test_cad_frame_candidates_filter_and_dedupe(self):
        unit = {"unit_id": "L1", "kind": "layout", "signals": {
            "module_layer": "组件",
            "frame_candidates": [
                {"layer": "组件", "component_like": 24, "bbox": [0, 0, 10, 10]},
                {"layer": "0", "component_like": 100, "bbox": [0, 0, 10, 10]},
                {"layer": "0", "component_like": 100, "bbox": [0, 0, 10, 10]},
                {"layer": "0", "component_like": 10, "bbox": [20, 0, 30, 10]},
                {"layer": "0", "component_like": 90, "bbox": [20, 0, 30, 10]},
            ],
        }}
        frames = AutoRunner(None)._cad_frame_candidates(unit)
        self.assertEqual([frame["bbox"] for frame in frames], [[0.0, 0.0, 10.0, 10.0], [20.0, 0.0, 30.0, 10.0]])

    def test_native_pdf_access_table_prefers_program_parse_over_vlm(self):
        wiring_and_native_access_pdf(self.root / "native.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "组件组串接线图"},
            {"unit_id": "P2", "decision": "extract", "roles": ["access"], "reason": "逆变器接入表"},
        ]}
        vlm = ScriptedVLM(triage)
        runner = AutoRunner(vlm, budget_seconds=60.0)
        report = runner.run_file("native.pdf")
        self.assertEqual(report["result"]["status"], "completed", report)
        self.assertEqual(len(vlm.calls), 1)
        self.assertEqual(report["access_native"], 1)
        self.assertEqual(report["access_errors"], [])
        topology = pipeline.read_artifact(report["task_id"], "topology")
        self.assertEqual([string["string_id"] for string in topology["strings"]], ["Q1-01"])
        connection = topology["electrical_topology"]["string_connections"][0]
        self.assertEqual((connection["inverter_id"], connection["mppt"], connection["terminal"]),
                         ("Q1", "MPPT1", "2"))

    def test_auto_report_records_model_and_prompt_versions(self):
        wiring_unlabeled_pdf(self.root / "meta.pdf")
        triage = {"units": [
            {"unit_id": "P1", "decision": "extract", "roles": ["wiring"], "reason": "接线图"},
        ]}
        vlm = ScriptedVLM(triage, label={"found": False}, electrical={"found": False})
        vlm.model = "deepseek-flash"
        report = AutoRunner(vlm, budget_seconds=60.0).run_file("meta.pdf")
        self.assertEqual(report["model"], "deepseek-flash")
        self.assertEqual(report["pipeline_version"], pv_topology.__version__)
        self.assertEqual(report["prompt_versions"], PROMPT_VERSIONS)
        self.assertIn("issue_groups", report)
        self.assertEqual(report["issue_groups"]["issues_total"],
                         sum(entry["open"] + entry["unresolved"] for entry in report["issues_by_type"].values()))


if __name__ == "__main__":
    unittest.main()
