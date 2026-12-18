"""Professional drawing observations formerly exercised only by scripted orchestration."""

import json
import tempfile
import unittest
from pathlib import Path

import ezdxf
import pymupdf

from pv_topology import tools
from pv_topology.automation.glyphs import glyph_atlas_jobs, read_glyph_map
from pv_topology.automation.prompts import GLYPH_SYSTEM, access_prompt, triage_prompt
from pv_topology.automation.tasks import label_payload
from pv_topology.contracts.geometry import normalized_bounds
from pv_topology.extract.access import native_access_conflict
from pv_topology.tools.inspection import cad_frame_candidates
from pv_topology.tools.survey import measure_batch, trial_plan, trial_summary


def wiring_labeled_pdf(path: Path) -> None:
    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        document.new_page(width=140, height=90)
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


class GlyphVLM:
    def __init__(self, glyphs):
        self.glyphs = glyphs

    def ask_json(self, *, system, prompt, images=None, max_tokens=None):
        if system != GLYPH_SYSTEM:
            raise AssertionError(f"unexpected system prompt: {system}")
        return {"glyphs": self.glyphs}


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = tools.TaskStore(self.root)

    def tearDown(self):
        self.temp.cleanup()

    def test_glyph_map_is_confirmed_by_two_reads(self):
        vlm = GlyphVLM(["N", "B"])
        mapping, reads = read_glyph_map(vlm.ask_json, [{"id": "G1"}, {"id": "G2"}], [b"atlas"])
        self.assertEqual(mapping, {"G1": "N", "G2": "B"})
        self.assertEqual(reads, 2)

    def test_glyph_map_reads_prepared_glyph_atlas(self):
        task_id = "a" * 32
        region = self.store.runs / task_id / "regions" / "P1-R1"
        region.mkdir(parents=True)
        (region / "atlas.png").write_bytes(b"atlas")
        (region / "prepared.json").write_text(json.dumps({
            "glyphs": [{"id": "G1"}, {"id": "G2"}],
            "glyph_review_sheets": ["atlas.png"],
        }), encoding="utf-8")
        result = {"label_candidates": 1, "region_results": {
            "P1-R1": {"role": "wiring", "status": "done"}}}
        job, = glyph_atlas_jobs(self.store, task_id, result)
        mapping, reads = read_glyph_map(GlyphVLM(["N", "1"]).ask_json, job.glyphs, job.images)
        self.assertEqual(mapping, {"G1": "N", "G2": "1"})
        self.assertEqual(reads, 2)

    def test_native_access_conflict_detects_compound_string_ids(self):
        rows = [
            {"string_id": "S1", "mppt": "MPPT1"},
            {"string_id": "S1", "mppt": "MPPT2"},
            {"string_id": "S2", "mppt": "MPPT1"},
        ]
        conflict = native_access_conflict(rows)
        self.assertEqual(conflict["compound_strings"], 1)
        self.assertIn("S1", conflict["sample"])
        self.assertIsNone(native_access_conflict([
            {"string_id": "S1", "mppt": "MPPT1"},
            {"string_id": "S2", "mppt": "MPPT1"},
        ]))

    def test_triage_prompt_separates_layout_from_wiring(self):
        prompt = triage_prompt([{"unit_id": "P1", "kind": "page", "signals": {}}])
        self.assertIn("组件布置图", prompt)
        self.assertIn("沿组件阵列标有组串编号", prompt)
        self.assertIn("单线系统图不是 access", prompt)
        self.assertIn("不要标 wiring", prompt)

    def test_access_prompt_includes_native_conflict_hint(self):
        prompt = access_prompt(1, {"sample": {"S1": [["Q1", None, "MPPT1", "1"],
                                                       ["Q1", None, "MPPT2", "2"]]}})
        self.assertIn("S1", prompt)
        self.assertIn("不要把相邻 MPPT 列混入", prompt)

    def test_region_bbox_conversion_handles_pdf_and_cad_axes(self):
        outer = [0.0, 0.0, 200.0, 100.0]
        self.assertEqual(normalized_bounds([250, 250, 750, 750], outer, y_up=False),
                         [50.0, 25.0, 150.0, 75.0])
        self.assertEqual(normalized_bounds([0, 0, 1000, 500], outer, y_up=True),
                         [0.0, 50.0, 200.0, 100.0])
        self.assertIsNone(normalized_bounds([100, 100, 50, 50], outer, y_up=False))
        self.assertIsNone(normalized_bounds([0, 0, 1001, 500], outer, y_up=False))

    def test_label_payload_extracts_count_and_identifier(self):
        self.assertEqual(label_payload({"found": True, "label_text": "Q1-01(2)"}),
                         ("Q1-01", "Q1-01(2)", 2))
        self.assertEqual(label_payload({"found": True, "string_id": "S01", "count": "14"}),
                         ("S01", None, 14))
        self.assertIsNone(label_payload({"found": False}))
        self.assertIsNone(label_payload({"found": True, "label_text": None, "string_id": ""}))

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
        frames = cad_frame_candidates(unit)
        self.assertEqual([frame["bbox"] for frame in frames], [[0.0, 0.0, 10.0, 10.0], [20.0, 0.0, 30.0, 10.0]])

    def trial(self, name):
        task = tools.discover(self.store, name)["task_id"]
        units = self.store.read_artifact(task, "units")
        plan = trial_plan(task, self.store.read_task(task), units["units"], inputs={"schema_version": "2.0"})
        batch = measure_batch(plan, self.root / "measure", plan.regions)
        result = trial_summary(plan, [batch])
        self.assertEqual(units, self.store.read_artifact(task, "units"))
        self.assertEqual({r["role"] for r in result["regions"] if r["status"] == "done"},
                         {"wiring", "access"}, result["regions"])
        return result["topology"]["connection_observations"][0]

    def test_native_pdf_access_without_model(self):
        wiring_and_native_access_pdf(self.root / "native.pdf")
        row = self.trial("native.pdf")
        self.assertEqual((row["inverter_id"], row["mppt"], row["terminal"]), ("Q1", "MPPT1", "2"))

    def test_cad_wiring_and_access_without_model(self):
        wiring_and_access_dxf(self.root / "booklet.dxf")
        row = self.trial("booklet.dxf")
        self.assertEqual((row["string_id"], row["mppt"]), ("INV1-01", "MPPT1"))
        self.assertNotEqual(row["inverter_status"], "confirmed")


def test_tall_access_one_observation_and_boundary_rows(tmp_path):
    from pv_topology.interfaces import operations

    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=1800)
        for y in range(40, 1800, 40):
            page.insert_text((20, y), f"MPPT1  Q1-{y}")
        doc.save(tmp_path / "table.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "table.pdf")["task_id"]
    token = operations.bound_store.set(store)
    try:
        head, *images = operations.view_unit(task, "P1")
    finally:
        operations.bound_store.reset(token)
    meta = json.loads(head.text)
    assert meta["overlapping_tiles"] == len(images) > 1
    assert len(store.read_artifact(task, "units")["views"]) == 1
    a, b, blank = ({"string_id": key} for key in ("A", "B", None))
    access = {"row_tiles": [[a, a, b], [a, b, blank], [blank, b]], "source_ref": meta["source_ref"]}
    tools.classify_units(store, task, {"P1": dict(decision="reference", roles=["access"],
                                                  reason="Table with overlapping rows", access=access)})
    saved = store.read_artifact(task, "units")["decisions"]["P1"]["access"]
    assert saved["rows"] == [a, a, b, blank, blank, b]
    assert "row_tiles" not in saved
