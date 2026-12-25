import ast
import inspect
import io
import json
from pathlib import Path

import ezdxf
import pymupdf
import pytest
from PIL import Image
from shapely.geometry import LineString

from pv_topology.engineering import cad, overlay, workspace


def _inventory(root, units):
    path = root / "inventory.json"
    path.write_text(json.dumps({"units": units}), encoding="utf-8")
    return path


def _rotated_pdf(root):
    path = root / "rotated.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=100, height=140)
        page.set_rotation(90)
        page.draw_rect(pymupdf.Rect(10, 20, 30, 40), color=(0.1, 0.3, 0.8), width=1)
        page.insert_text((15, 35), "STR", fontsize=8)
        document.save(path)
    return path


def _nested_cad(root):
    path = root / "nested.dxf"
    document = ezdxf.new("R2010")
    document.units = 4
    document.layers.add("WIRE", color=5)
    inner = document.blocks.new("INNER")
    inner.add_line((0, 0), (1, 0), dxfattribs={"layer": "0"})
    outer = document.blocks.new("OUTER")
    outer.add_blockref(
        "INNER",
        (5, 0),
        dxfattribs={"layer": "0", "xscale": 2, "yscale": 2, "rotation": 90},
    )
    document.modelspace().add_blockref("OUTER", (10, 20), dxfattribs={"layer": "WIRE"})
    sheet = document.layouts.get("Layout1")
    sheet.add_blockref("OUTER", (100, 50), dxfattribs={"layer": "WIRE"})
    sheet.add_viewport(
        center=(50, 40),
        size=(40, 20),
        view_center_point=(15, 21),
        view_height=10,
        status=1,
    )
    document.saveas(path)
    return path


def _draft(edges, order):
    return {
        "objects": [
            {"id": "m0", "kind": "module", "bbox": [20, 20, 60, 40]},
            {"id": "m1", "kind": "module", "bbox": [75, 20, 115, 40]},
            {"id": "m2", "kind": "module", "bbox": [120, 70, 135, 90]},
            {"id": "s1", "kind": "string", "refs": ["m0", "m1", "m2"]},
        ],
        "relations": [
            {
                "id": "series-S07",
                "kind": "series",
                "subject": "S07",
                "membership": {"value": ["m0", "m1", "m2"], "refs": ["m0", "m1", "m2"]},
                "order": {"value": order, "refs": order},
                "edges": [{"from": source, "to": target} for source, target in edges],
            }
        ],
    }


def test_inventory_locator_preserves_source_ref_and_reports_valid_ids(tmp_path):
    pdf = _rotated_pdf(tmp_path)
    source_ref = {"source_id": "main", "page": 1}
    inventory = _inventory(
        tmp_path,
        [{"unit_id": "U1", "path": str(pdf), "source_ref": source_ref}],
    )

    page = workspace.page("U1", inventory=inventory)
    assert inspect.signature(workspace.page).parameters["inventory"].default == "/inputs/inventory.json"
    assert page.unit_id == "U1"
    assert page.path == pdf
    assert page.source_ref == source_ref

    with pytest.raises(ValueError) as error:
        workspace.page("missing", inventory=inventory)
    message = str(error.value)
    assert "U1" in message
    assert str(pdf) in message
    assert 'workspace.page("U1"' in message

    relative = _inventory(
        tmp_path,
        [{"unit_id": "R1", "path": "rotated.pdf", "source_ref": {"page": 1}}],
    )
    with pytest.raises(ValueError, match="absolute"):
        workspace.page("R1", inventory=relative)


def test_rotated_pdf_crop_pixels_and_primitives_share_display_coordinates(tmp_path):
    pdf = _rotated_pdf(tmp_path)
    inventory = _inventory(
        tmp_path,
        [{"unit_id": "U1", "path": str(pdf), "source_ref": {"source_id": "main", "page": 1}}],
    )
    page = workspace.page("U1", inventory=inventory)

    view = page.render(bounds=[90, 0, 130, 50], scale=2)
    assert view.png.startswith(b"\x89PNG")
    assert (view.width, view.height) == (80, 100)
    assert view.meta["coordinate_frame"] == "pdf_display_pt"
    assert view.meta["rotation_deg"] == 90
    assert view.meta["effective_scale"] == pytest.approx(2)
    assert view.meta["can_cite"] is True
    assert view.meta["overlay"] is False
    assert Image.open(io.BytesIO(view.png)).size == (80, 100)

    point = view.transform.to_pixel((100, 10))
    assert point == pytest.approx((20, 20))
    restored = view.transform.to_source(point)
    assert restored == pytest.approx((100, 10))
    assert page.to_pixel((100, 10), bounds=[90, 0, 130, 50], scale=2) == pytest.approx((20, 20))
    assert page.to_source((20, 20), bounds=[90, 0, 130, 50], scale=2) == pytest.approx((100, 10))

    shapes = page.primitives(bounds=[90, 0, 130, 50], kinds=["path", "outline", "text"])
    outline = next(item for item in shapes if item["kind"] == "outline")
    assert outline["bbox"] == pytest.approx([100, 10, 120, 30])
    assert any(item["kind"] == "text" and item["text"] == "STR" for item in shapes)
    assert all(item["source_ref"]["coordinate_frame"] == "pdf_display_pt" for item in shapes)


def test_overlay_accepts_drafts_and_plain_geometry_without_receipt_eligibility(tmp_path):
    pdf = _rotated_pdf(tmp_path)
    source_ref = {"source_id": "main", "page": 1}
    inventory = _inventory(tmp_path, [{"unit_id": "U1", "path": str(pdf), "source_ref": source_ref}])
    page = workspace.page("U1", inventory=inventory)
    before = _draft([("m0", "m1"), ("m1", "m2")], ["m0", "m1", "m2"])
    after = _draft([("m0", "m2"), ("m2", "m1")], ["m0", "m2", "m1"])
    bounds = [0, 0, 140, 100]

    original = page.render(bounds=bounds, scale=1)
    panel = page.overlay(
        draft=after,
        reference=before,
        route=[[10, 40], [80, 40], [80, 80]],
        modules=[{"bbox": [20, 20, 60, 40]}],
        bounds=bounds,
        scale=1,
        labels=True,
    )
    assert panel.png != original.png
    assert panel.meta["overlay"] is True
    assert panel.meta["can_cite"] is False
    assert panel.meta["receipt_eligible"] is False
    assert panel.meta["receipt"] is None
    assert panel.meta["evidence_kind"] == "diagnostic_overlay"
    assert panel.meta["feature_count"] >= 7
    assert panel.meta["diff"]["order_changed"]
    assert panel.meta["diff"]["edges_added"]
    assert panel.meta["diff"]["edges_removed"]
    assert page.source_ref == source_ref

    changes = overlay.draft_diff(before, after)
    assert changes["order_changed"]
    assert changes["edges_added"]
    assert changes["edges_removed"]
    assert changes["changed"][0]["location"] is not None

    access_before = {"relations": [{"id": "conn0", "kind": "string_connections", "mppt": {"value": "MPPT2"}}]}
    access_after = {"relations": [{"id": "conn0", "kind": "string_connections", "mppt": {"value": "MPPT3"}}]}
    access_changes = overlay.draft_diff(access_before, access_after)
    assert access_changes["changed"][0]["fields"] == ["fields.mppt"]

    comparison = page.compare(draft=after, reference=before, bounds=bounds, scale=1, labels=True)
    assert comparison.meta["comparison"] is True
    assert comparison.meta["overlay"] is True
    assert comparison.meta["can_cite"] is False
    assert comparison.meta["receipt"] is None
    assert [panel["role"] for panel in comparison.meta["panels"]] == ["source", "overlay"]
    assert comparison.width == original.width * 2
    assert comparison.height == original.height

    arbitrary = page.overlay(
        geometries=[
            LineString([(10, 10), (50, 20)]),
            {
                "type": "Polygon",
                "coordinates": [[[60, 60], [80, 60], [80, 80], [60, 80], [60, 60]]],
            },
        ],
        bounds=bounds,
        scale=1,
        labels=True,
    )
    assert arbitrary.meta["feature_count"] == 2
    assert arbitrary.meta["can_cite"] is False
    assert arbitrary.meta["receipt"] is None


def test_cad_layout_nested_blocks_units_and_viewport_coordinates_roundtrip(tmp_path):
    dxf = _nested_cad(tmp_path)
    inventory = _inventory(
        tmp_path,
        [
            {"unit_id": "L1", "path": str(dxf), "source_ref": {"source_id": "main", "layout": "Layout1"}},
            {"unit_id": "L2", "path": str(dxf), "source_ref": {"source_id": "main", "layout": "Model"}},
        ],
    )
    layout = workspace.page("L1", inventory=inventory)
    model = workspace.page("L2", inventory=inventory)

    assert layout.unit == model.unit == "mm"
    assert cad.convert_units(1000, "mm", "m") == pytest.approx(1)
    assert layout.convert_units(25.4, to_unit="in") == pytest.approx(1)

    paper_primitives = layout.primitives(kinds=["path", "outline"])
    nested = next(item for item in paper_primitives if item.get("block_path") == ["OUTER", "INNER"])
    assert nested["local_points"] == [[0.0, 0.0], [1.0, 0.0]]
    assert nested["points"] == [[105.0, 50.0], [105.0, 52.0]]
    assert cad.map_point(nested["local_to_unit"], [1, 0]) == pytest.approx([105, 52])
    assert cad.map_point(nested["unit_to_local"], [105, 52]) == pytest.approx([1, 0])
    assert nested["transform"] == nested["local_to_unit"]
    assert nested["inverse_transform"] == nested["unit_to_local"]

    viewport = next(item for item in paper_primitives if item.get("viewport"))
    assert viewport["clip"] == pytest.approx([30, 30, 70, 50])
    assert viewport["source_ref"]["coordinate_frame"] == "cad_layout"

    model_line = model.primitives(kinds=["path"])[0]
    assert model_line["points"] == [[15.0, 20.0], [15.0, 22.0]]

    view = layout.render(bounds=[100, 45, 110, 55], scale=10)
    assert (view.width, view.height) == (100, 100)
    assert view.meta["coordinate_frame"] == "cad_layout"
    assert view.meta["unit"] == "mm"
    assert view.transform.to_pixel((105, 50)) == pytest.approx((50, 50))
    assert view.transform.to_source((50, 50)) == pytest.approx((105, 50))
    assert layout.to_pixel((105, 50), bounds=[100, 45, 110, 55], scale=10) == pytest.approx((50, 50))
    assert layout.to_source((50, 50), bounds=[100, 45, 110, 55], scale=10) == pytest.approx((105, 50))
    pixels = Image.open(io.BytesIO(view.png)).convert("RGB")
    red, green, blue = pixels.getpixel((50, 50))
    assert blue > red + 15


def test_engineering_package_does_not_import_workflow_modules():
    root = Path(workspace.__file__).parent
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("pv_topology.workflow")
            if isinstance(node, ast.Import):
                assert all(alias.name.split(".")[0:2] != ["pv_topology", "workflow"] for alias in node.names)
