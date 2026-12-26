from pathlib import Path

import ezdxf
import pytest

from pv_topology.engineering import cad, cad_wiring


def _plans(tmp_path: Path, mutation=None):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    symbol = doc.blocks.new("MODULE")
    symbol.add_lwpolyline([(0, 0), (4, 0), (4, 8), (0, 8)], close=True, dxfattribs={"layer": "PV"})
    for x in (0, 80, 160):
        for j in range(3):
            y = 12 * j
            for k in range(3):
                left = x + 5 * k
                points = [(left, y), (left + 4, y), (left + 4, y + 8), (left, y + 8)]
                if x == 0:
                    model.add_lwpolyline(points, close=True, dxfattribs={"layer": "PV"})
                elif x == 80:
                    model.add_blockref("MODULE", (left, y))
                else:
                    for i in range(4):
                        if mutation == "missing_edge" and j == 1 and k == 2 and i == 2:
                            continue
                        model.add_line(points[i - 1], points[i], dxfattribs={"layer": "PV"})
            changed = x == 80 and j == 1
            if not changed or mutation != "missing_wire":
                end = y + (4.3 if changed and mutation == "moved_wire" else 4)
                model.add_line((x + 1, y + 4), (x + 13, end), dxfattribs={"layer": "PV"})
            code = "INV7-04" if changed and mutation == "renumbered" else f"INV7-{j+1:02}"
            shift = .25 if x == 80 else 0
            if changed and mutation == "moved_caption":
                shift += .1
            model.add_text(code + "(3)", dxfattribs={"insert": (x + 4, y + 4 + shift), "height": .4})
    path = tmp_path / "copies.dxf"
    doc.saveas(path)
    return cad.load_scene(path, "Model")


def test_block_and_exploded_plans_require_all_edges_and_all_wires(tmp_path):
    result = cad_wiring.observe_wiring(_plans(tmp_path))
    assert not result.unresolved
    assert [r.code for r in result.routes] == ["INV7-01", "INV7-02", "INV7-03"]
    for r in result.routes:
        assert all(panel[2] < 20 for panel in r.panels)
        assert len(r.panels) == 3
        views = r.evidence["geometry"]["translated_views"]
        assert len(views) == 2
        assert all(v["wire_segments"] == 3 and v["module_edges"] == 36 for v in views)


@pytest.mark.parametrize("mutation", ["missing_wire", "missing_edge", "moved_wire", "renumbered", "moved_caption"])
def test_different_drawings_are_not_merged(tmp_path, mutation):
    result = cad_wiring.observe_wiring(_plans(tmp_path, mutation))
    assert not any(r.evidence["geometry"].get("translated_views") for r in result.routes)
    assert any(r.reason == "duplicate_subject" for r in result.unresolved)
