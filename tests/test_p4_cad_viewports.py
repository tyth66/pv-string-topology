from pathlib import Path

import ezdxf

from pv_topology.workflow.cad_observation import observe_cad_units
from pv_topology.workflow.fact_inventory import DrawingInventory
from pv_topology.workflow.source_cache import SourceCache


def _array(entity_space, x, y, label):
    for index in range(3):
        left = x + index * 5
        entity_space.add_lwpolyline(
            [(left, y), (left, y + 8), (left + 4, y + 8), (left + 4, y)],
            close=True,
            dxfattribs={"layer": "PV"},
        )
    entity_space.add_lwpolyline([(x - 1, y + 4), (x + 14, y + 4)], dxfattribs={"layer": "WIRE"})
    entity_space.add_text(label, dxfattribs={"insert": (x + 5, y + 4.45), "height": 0.5})
    entity_space.add_text("+", dxfattribs={"insert": (x - 0.9, y + 4.1), "height": 0.4})
    entity_space.add_text("-", dxfattribs={"insert": (x + 13.9, y + 4.1), "height": 0.4})


def _viewport_inventory(tmp_path: Path) -> DrawingInventory:
    doc = ezdxf.new("R2010")
    _array(doc.modelspace(), 0, 0, "S1(3)")
    sheet = doc.layouts.get("Layout1")
    sheet.add_viewport(
        center=(10, 10), size=(30, 20), view_center_point=(6, 4), view_height=20, status=1
    )
    _array(sheet, 250, 200, "S2(3)")
    path = tmp_path / "viewport.dxf"
    doc.saveas(path)
    return DrawingInventory.from_sources({"main": (path.name, path.read_bytes(), path)})


def test_selected_model_deduplicates_viewport_entities_and_keeps_paper_content(tmp_path: Path):
    inventory = _viewport_inventory(tmp_path)
    observed = observe_cad_units(inventory)

    assert [route.code for route in observed["L1"].wiring.routes] == ["S1"]
    assert [route.code for route in observed["L2"].wiring.routes] == ["S2"]


def test_viewport_entities_remain_when_model_is_not_selected(tmp_path: Path):
    inventory = _viewport_inventory(tmp_path)
    layout = inventory.units()["L2"]
    observed = observe_cad_units(inventory, {"L2": layout})

    assert sorted(route.code for route in observed["L2"].wiring.routes) == ["S1", "S2"]


def test_viewport_dependency_is_not_reused_from_unfiltered_cache(tmp_path: Path):
    inventory = _viewport_inventory(tmp_path)
    cache = SourceCache()
    layout = inventory.units()["L2"]

    layout_only = observe_cad_units(inventory, {"L2": layout}, cache=cache)
    all_units = observe_cad_units(inventory, cache=cache)

    assert sorted(route.code for route in layout_only["L2"].wiring.routes) == ["S1", "S2"]
    assert [route.code for route in all_units["L2"].wiring.routes] == ["S2"]
    assert observe_cad_units(inventory, {"L2": layout}, cache=cache)["L2"] == layout_only["L2"]
    restored = observe_cad_units(inventory, cache=cache)
    assert restored["L1"] is all_units["L1"]
    assert restored["L2"] == all_units["L2"]
    route, = restored["L1"].wiring.routes
    for panel in route.evidence["panels"]:
        assert restored["L1"].extent(panel["occurrence_id"]) == tuple(panel["bbox"])
    assert restored["L1"].extent("cad:missing") is None
