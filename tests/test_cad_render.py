import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ezdxf
from ezdxf.entities import Insert
from PIL import Image

from pv_topology.tools import booklet
from pv_topology.workflow.units import render_layout
from pv_topology.workspace import TaskStore


HAS_MPL = importlib.util.find_spec("matplotlib") is not None


def _has_color(png, channel):
    pixels = Image.open(io.BytesIO(png)).convert("RGB").tobytes()
    for offset in range(0, len(pixels), 3):
        red, green, blue = pixels[offset], pixels[offset + 1], pixels[offset + 2]
        if channel == "green" and green > red + 8 and green > blue + 8:
            return True
        if channel == "blue" and blue > red + 8 and blue > green + 8:
            return True
        if channel == "magenta" and red > green + 20 and blue > green + 20:
            return True
    return False


def _write_sign_doc(path):
    document = ezdxf.new()
    document.layers.add("WIRE", color=5)
    document.layers.add("SIGN", color=3)
    plus = document.blocks.new("PLUS")
    plus.add_circle((10, 0), radius=1.5, dxfattribs={"layer": "0"})
    plus.add_line((8.5, 0), (11.5, 0), dxfattribs={"layer": "0"})
    plus.add_line((10, -1.5), (10, 1.5), dxfattribs={"layer": "0"})
    minus = document.blocks.new("MINUS")
    minus.add_circle((10, 0), radius=1.5, dxfattribs={"layer": "0"})
    minus.add_line((8.5, 0), (11.5, 0), dxfattribs={"layer": "0"})
    model = document.modelspace()
    model.add_line((2, 2), (16, 2), dxfattribs={"layer": "WIRE"})
    model.add_blockref("PLUS", (-5, 0), dxfattribs={
        "layer": "SIGN", "xscale": 1.2, "yscale": 1.2, "rotation": 30})
    model.add_blockref("MINUS", (25, 5), dxfattribs={
        "layer": "SIGN", "rotation": 180})
    model.add_blockref("PLUS", (1000, 1000), dxfattribs={"layer": "SIGN"})
    document.saveas(path)
    return path


@unittest.skipUnless(HAS_MPL, "matplotlib is not installed")
class CadRenderTests(unittest.TestCase):
    def test_crop_renders_all_visible_texts_without_silent_truncation(self):
        import matplotlib.axes

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "texts.dxf"
            document = ezdxf.new()
            model = document.modelspace()
            for index in range(340):
                model.add_text(f"T{index:03d}", dxfattribs={
                    "insert": (1 + (index % 20), 1 + (index // 20)), "height": 0.4})
            for index in range(40):
                model.add_text(f"OUT{index:02d}", dxfattribs={
                    "insert": (40 + index, 30), "height": 0.4})
            document.saveas(path)
            original_text = matplotlib.axes.Axes.text
            with mock.patch.object(matplotlib.axes.Axes, "text", autospec=True,
                                   side_effect=original_text) as draw_text:
                data, meta = render_layout(path, "Model", bounds=[0, 0, 25, 22])
            labels = [call.args[3] for call in draw_text.call_args_list]
            self.assertEqual(len(labels), 340)
            self.assertEqual(set(labels), {f"T{index:03d}" for index in range(340)})
            self.assertFalse(any(label.startswith("OUT") for label in labels))
            self.assertEqual(meta["texts_visible"], 340)
            self.assertEqual(meta["texts_rendered"], 340)
            self.assertEqual(meta["texts_omitted"], 0)
            self.assertTrue(data.startswith(b"\x89PNG"))

    def test_crop_expands_transformed_circle_blocks_with_direct_wire(self):
        with tempfile.TemporaryDirectory() as root:
            path = _write_sign_doc(Path(root) / "signs.dxf")
            with mock.patch.object(Insert, "virtual_entities", autospec=True,
                                   side_effect=Insert.virtual_entities) as expand:
                data, meta = render_layout(path, "Model", bounds=[0, 0, 18, 10])
            self.assertEqual(expand.call_count, 2)
            self.assertEqual(
                sorted(call.args[0].dxf.name for call in expand.call_args_list), ["MINUS", "PLUS"])
            self.assertEqual(meta["blocks_expanded"], 2)
            self.assertEqual(meta["layers"], 2)
            self.assertEqual(meta["bounds"], [0, 0, 18, 10])
            self.assertTrue(_has_color(data, "green"))
            self.assertTrue(_has_color(data, "blue"))

    def test_crop_overlay_keeps_bounds_and_expanded_geometry(self):
        with tempfile.TemporaryDirectory() as root:
            path = _write_sign_doc(Path(root) / "overlay.dxf")
            bounds = [0, 0, 18, 10]
            plain, _ = render_layout(path, "Model", bounds=bounds)
            data, meta = render_layout(
                path, "Model", bounds=bounds,
                overlay=[{"bbox": [1, 1, 17, 9], "color": "#ff00ff"}])
            self.assertEqual(meta["bounds"], bounds)
            self.assertEqual(meta["overlays"], 1)
            self.assertEqual(meta["blocks_expanded"], 2)
            self.assertFalse(_has_color(plain, "magenta"))
            self.assertTrue(_has_color(data, "green"))
            self.assertTrue(_has_color(data, "blue"))
            self.assertTrue(_has_color(data, "magenta"))

    def test_crop_uses_block_geometry_bounds_not_insert_anchor(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "anchor-inside.dxf"
            document = ezdxf.new()
            document.layers.add("SIGN", color=3)
            block = document.blocks.new("FAR_CIRCLE")
            block.add_circle((100, 100), radius=1, dxfattribs={"layer": "0"})
            document.modelspace().add_blockref("FAR_CIRCLE", (5, 5), dxfattribs={"layer": "SIGN"})
            document.saveas(path)
            with mock.patch.object(Insert, "virtual_entities", autospec=True,
                                   side_effect=Insert.virtual_entities) as expand:
                data, meta = render_layout(path, "Model", bounds=[0, 0, 18, 10])
            self.assertEqual(expand.call_count, 0)
            self.assertEqual(meta["blocks_expanded"], 0)
            self.assertFalse(_has_color(data, "green"))

    def test_viewport_renders_circle_block_with_outside_anchor_and_skips_offscreen(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "viewport.dxf"
            document = ezdxf.new()
            document.layers.add("WIRE", color=5)
            document.layers.add("SIGN", color=3)
            block = document.blocks.new("CIRCLE_ONLY")
            block.add_circle((105, 102.5), radius=1, dxfattribs={"layer": "0"})
            model = document.modelspace()
            model.add_blockref("CIRCLE_ONLY", (-100, -100), dxfattribs={"layer": "SIGN"})
            for index in range(50):
                model.add_blockref("CIRCLE_ONLY", (1000 + index * 20, 1000),
                                   dxfattribs={"layer": "SIGN"})
            model.add_line((0, 1), (10, 1), dxfattribs={"layer": "WIRE"})
            sheet = document.layouts.get("Layout1")
            sheet.add_viewport(center=(50, 50), size=(20, 10), view_center_point=(5, 2.5),
                               view_height=10, status=1)
            document.saveas(path)
            with mock.patch.object(Insert, "virtual_entities", autospec=True,
                                   side_effect=Insert.virtual_entities) as expand:
                data, meta = render_layout(path, "Layout1")
            self.assertEqual(expand.call_count, 1)
            self.assertEqual(meta["blocks_expanded"], 1)
            self.assertEqual(meta["viewports"], 1)
            self.assertEqual(meta["layers"], 2)
            self.assertTrue(_has_color(data, "green"))
            self.assertTrue(_has_color(data, "blue"))

    def test_uncropped_model_with_direct_geometry_keeps_block_expansion_bounded(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "full.dxf"
            document = ezdxf.new()
            block = document.blocks.new("CIRCLE_ONLY")
            block.add_circle((0, 0), radius=1)
            model = document.modelspace()
            model.add_line((0, 0), (20, 0), dxfattribs={"layer": "WIRE"})
            for index in range(20):
                model.add_blockref("CIRCLE_ONLY", (index, 5), dxfattribs={"layer": "SIGN"})
            document.saveas(path)
            with mock.patch.object(Insert, "virtual_entities", autospec=True,
                                   side_effect=Insert.virtual_entities) as expand:
                _, meta = render_layout(path, "Model")
            self.assertEqual(expand.call_count, 0)
            self.assertEqual(meta["blocks_expanded"], 0)

    def test_view_unit_surfaces_render_counts_and_keeps_source_identity(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "unit.dxf"
            document = ezdxf.new()
            model = document.modelspace()
            model.add_text("R1", dxfattribs={"insert": (5, 5), "height": 1})
            model.add_text("OUTSIDE", dxfattribs={"insert": (50, 50), "height": 1})
            document.saveas(path)
            store = TaskStore(Path(root) / "task")
            task_id = store.new_task_id()
            store.task_directory(task_id, create=True)
            store.write_artifact(task_id, "task", {
                "source": str(path), "drawing": str(path), "references": {},
                "sources": {"main": {"source": str(path), "drawing": str(path)}},
            })
            store.write_artifact(task_id, "units", {
                "units": [{"unit_id": "L1", "kind": "layout",
                           "source_ref": {"source_id": "main", "layout": "Model"},
                           "signals": {}, "suggested": {"roles": ["wiring"]}}],
                "decisions": {}, "views": [],
            })
            bounds = [0.123456, -0.654321, 19.987654, 9.321098]
            data, meta = booklet.view_unit(store, task_id, "L1", bbox=bounds)
            self.assertTrue(data.startswith(b"\x89PNG"))
            self.assertEqual(meta["texts_visible"], 1)
            self.assertEqual(meta["texts_rendered"], 1)
            self.assertEqual(meta["texts_omitted"], 0)
            self.assertEqual(meta["blocks_expanded"], 0)
            self.assertEqual(meta["bounds"], bounds)
            self.assertEqual(meta["source_ref"], {
                "source_id": "main", "unit_id": "L1", "layout": "Model",
                "coordinate_frame": "drawing_xy", "bbox": bounds,
            })
            ledger = store.read_artifact(task_id, "units")
            self.assertEqual(ledger["views"], [{
                "unit_id": "L1", "source_ref": meta["source_ref"], "full": False, "overlay": False,
            }])

    def test_render_layout_closes_figure_when_saving_raises(self):
        import matplotlib.figure
        import matplotlib.pyplot as plt

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "failure.dxf"
            document = ezdxf.new()
            document.modelspace().add_line((0, 0), (10, 5))
            document.saveas(path)
            with mock.patch.object(matplotlib.figure.Figure, "savefig",
                                   side_effect=RuntimeError("render failed")), \
                    mock.patch.object(plt, "close", wraps=plt.close) as close:
                with self.assertRaisesRegex(RuntimeError, "render failed"):
                    render_layout(path, "Model")
            self.assertEqual(close.call_count, 1)

    def test_repeated_render_unit_uses_bounded_cache_with_isolated_metadata(self):
        if not HAS_MPL:
            self.skipTest("matplotlib unavailable")
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "unit.dxf"
            document = ezdxf.new()
            document.modelspace().add_line((0, 0), (10, 5))
            document.saveas(path)
            store = TaskStore(Path(root) / "task")
            task_id = store.new_task_id()
            store.task_directory(task_id, create=True)
            store.write_artifact(task_id, "task", {
                "source": str(path), "drawing": str(path), "references": {},
                "sources": {"main": {"source": str(path), "drawing": str(path)}},
            })
            store.write_artifact(task_id, "units", {
                "units": [{"unit_id": "L1", "kind": "layout",
                           "source_ref": {"source_id": "main", "layout": "Model"},
                           "signals": {}, "suggested": {"roles": ["wiring"]}}],
                "decisions": {}, "views": [],
            })
            booklet._RENDER_CACHE.clear()
            booklet._RENDER_CACHE_SIZE = 0
            try:
                with mock.patch.object(booklet, "render_layout", wraps=booklet.render_layout) as render:
                    first = booklet.render_unit(store, task_id, "L1")
                    first["meta"]["unit_id"] = "MUTATED"
                    second = booklet.render_unit(store, task_id, "L1")
                    self.assertEqual(render.call_count, 1)
                    self.assertEqual(second["meta"]["unit_id"], "L1")
                    self.assertEqual(first["data"], second["data"])
                self.assertLessEqual(len(booklet._RENDER_CACHE), booklet._RENDER_CACHE_ENTRIES)
            finally:
                booklet._RENDER_CACHE.clear()
                booklet._RENDER_CACHE_SIZE = 0


if __name__ == "__main__":
    unittest.main()
