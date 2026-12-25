from pathlib import Path

import ezdxf
import pytest

from pv_topology.engineering import cad


def test_repeated_block_instances_share_definition_but_not_occurrence(tmp_path: Path):
    doc = ezdxf.new("R2010")
    doc.units = 4
    panel = doc.blocks.new("PANEL")
    panel.add_lwpolyline([(0, 0), (2, 0), (2, 4), (0, 4)], close=True)
    model = doc.modelspace()
    model.add_blockref("PANEL", (10, 0))
    model.add_blockref("PANEL", (20, 0))
    path = tmp_path / "instances.dxf"
    doc.saveas(path)

    scene = cad.load_scene(path, source_id="main", source_sha256="original", converted_sha256="converted")
    children = sorted(
        (item for item in scene.primitives if item["block_path"] == ["PANEL"]),
        key=lambda item: item["bbox"][0],
    )
    assert len(children) == 2
    assert children[0]["handle"] == children[1]["handle"]
    assert children[0]["entity_id"] == children[1]["entity_id"]
    assert children[0]["instance_id"] != children[1]["instance_id"]
    assert children[0]["occurrence_id"] != children[1]["occurrence_id"]
    assert children[0]["bbox"] == pytest.approx([10, 0, 12, 4])
    assert children[1]["bbox"] == pytest.approx([20, 0, 22, 4])
    assert scene.rules == cad.CAD_SCENE_RULES
    assert scene.source_sha256 == "original"
    assert scene.converted_sha256 == "converted"


def test_nested_block_transform_and_shared_definition_identity(tmp_path: Path):
    doc = ezdxf.new("R2010")
    inner = doc.blocks.new("INNER")
    line = inner.add_line((0, 0), (1, 0))
    outer = doc.blocks.new("OUTER")
    outer.add_blockref("INNER", (5, 0), dxfattribs={"xscale": 2, "yscale": 2, "rotation": 90})
    model = doc.modelspace()
    model.add_blockref("OUTER", (10, 20))
    model.add_blockref("OUTER", (100, 50))
    path = tmp_path / "nested.dxf"
    doc.saveas(path)

    scene = cad.load_scene(path)
    nested = [item for item in scene.primitives if item["handle"] == line.dxf.handle]
    assert len(nested) == 2
    assert nested[0]["entity_id"] == nested[1]["entity_id"]
    assert nested[0]["instance_id"] != nested[1]["instance_id"]
    assert nested[0]["transform"] != nested[1]["transform"]
    assert sorted(tuple(round(v, 6) for v in item["bbox"]) for item in nested) == [
        (15.0, 20.0, 15.0, 22.0),
        (105.0, 50.0, 105.0, 52.0),
    ]


def test_repeated_viewports_keep_same_physical_instance_and_distinct_occurrences(tmp_path: Path):
    doc = ezdxf.new("R2010")
    model = doc.modelspace()
    line = model.add_line((10, 0), (12, 0))
    sheet = doc.layouts.get("Layout1")
    first = sheet.add_viewport(
        center=(10, 10), size=(20, 12), view_center_point=(11, 0), view_height=6, status=1
    )
    second = sheet.add_viewport(
        center=(40, 10), size=(20, 12), view_center_point=(11, 0), view_height=6, status=1
    )
    path = tmp_path / "viewports.dxf"
    doc.saveas(path)

    scene = cad.load_scene(path, "Layout1")
    shown = [item for item in scene.primitives if item["handle"] == line.dxf.handle]
    assert len(shown) == 2
    assert shown[0]["entity_id"] == shown[1]["entity_id"]
    assert shown[0]["instance_id"] == shown[1]["instance_id"]
    assert shown[0]["view_id"] != shown[1]["view_id"]
    assert shown[0]["occurrence_id"] != shown[1]["occurrence_id"]
    assert {item["viewport"]["handle"] for item in shown} == {first.dxf.handle, second.dxf.handle}
    assert sorted(item["points"][0][0] for item in shown) == pytest.approx([8.0, 38.0])


def test_unresolved_external_reference_fails_closed(tmp_path: Path):
    doc = ezdxf.new("R2010")
    missing = doc.blocks.new("MISSING_XREF")
    missing.block.dxf.flags = 4
    doc.modelspace().add_blockref("MISSING_XREF", (0, 0))
    path = tmp_path / "xref.dxf"
    doc.saveas(path)

    with pytest.raises(ValueError, match="external CAD reference"):
        cad.load_scene(path)


def test_edge_on_insert_is_locatable_but_cannot_supply_an_electrical_primitive(tmp_path: Path):
    from pv_topology.workflow.cad_observation import observe_cad_units
    from pv_topology.workflow.fact_inventory import DrawingInventory

    doc = ezdxf.new("R2010")
    block = doc.blocks.new("SIDE")
    block.add_line((0, 0), (2, 3))
    doc.modelspace().add_blockref("SIDE", (0, 0), dxfattribs={"extrusion": (0, 1, 0)})
    doc.modelspace().add_blockref("SIDE", (10, 10))
    path = tmp_path / "side.dxf"
    doc.saveas(path)
    scene = cad.load_scene(path)
    valid, = scene.primitives
    excluded, = scene.degenerate_projections
    assert excluded["handle"] == valid["handle"]
    assert excluded["occurrence_id"] != valid["occurrence_id"]
    assert excluded["bbox"][1] == excluded["bbox"][3]
    with pytest.raises(ValueError, match="not invertible"):
        cad.invert_affine(excluded["local_to_unit"])
    context = DrawingInventory.from_sources({"main": (path.name, path.read_bytes(), path)})
    observed = observe_cad_units(context)["L1"]
    assert observed.extent(excluded["occurrence_id"]) is None
    assert observed.extent(valid["occurrence_id"]) == tuple(valid["bbox"])
