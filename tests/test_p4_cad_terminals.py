import ezdxf
import pytest

from pv_topology.engineering import cad, cad_wiring


@pytest.mark.parametrize("signs,directed", [(("正", "负"), True), (("正", "mark"), False)])
def test_round_terminals_inside_first_and_last_modules_are_not_module_outlines(signs, directed):
    doc = ezdxf.new()
    model = doc.modelspace()
    for x in [0, 5, 10]:
        model.add_lwpolyline([(x, 0), (x+4, 0), (x+4, 8), (x, 8)], close=True)
    for x, sign in zip([2, 12], signs):
        block = doc.blocks.new(sign)
        block.add_circle((0, 0), 1)
        block.add_line((-1, 0), (1, 0))
        if sign == "正":
            block.add_line((0, -1), (0, 1))
        model.add_blockref(sign, (x, 4))
    model.add_lwpolyline([(11, 4), (3, 4)])
    model.add_text("INV7-01(3)", dxfattribs={"insert": (5, 4.45), "height": .5})
    scene = cad.scene_from_document(doc, "Model")
    route, = cad_wiring.observe_wiring(scene).routes
    assert len(route.panels) == 3 and route.directed is directed
    if directed:
        assert [p[0] for p in route.panels] == [0, 5, 10]
        assert len({s["occurrence_id"] for s in route.evidence["polarity"]["signs"]}) == 2


def test_cad_observations_reused_and_fenced_by_task(tmp_path, monkeypatch):
    from pv_topology.workflow import source_cache
    from pv_topology.workflow.cad_observation import observe_cad_units
    from pv_topology.workflow.fact_inventory import DrawingInventory
    from unittest.mock import Mock

    doc = ezdxf.new()
    doc.modelspace().add_line((0, 0), (2, 1))
    path = tmp_path / "input.dxf"
    doc.saveas(path)
    inv = DrawingInventory.from_sources({"main": (path.name, path.read_bytes(), path)})
    calls = Mock(wraps=source_cache.open_dxf_document)
    monkeypatch.setattr(source_cache, "open_dxf_document", calls)
    first = observe_cad_units(inv, task_id="A", cache=inv.source_cache)
    assert first == observe_cad_units(inv, task_id="A", cache=inv.source_cache)
    assert calls.call_count == 1
    assert first == observe_cad_units(inv, task_id="B", cache=inv.source_cache)
    assert calls.call_count == 2


def test_evidence_must_reference_the_specific_nested_panel_at_this_location(tmp_path):
    from pv_topology.workflow.fact_validation import DrawingInventory, _check_evidence, ValidationReport

    doc = ezdxf.new()
    panel = doc.blocks.new("PV")
    panel.add_lwpolyline([(0, 0), (2, 0), (2, 5), (0, 5)], close=True)
    for x in (10, 20):
        doc.modelspace().add_blockref("PV", (x, 0))
    path = tmp_path / "draw.dxf"
    doc.saveas(path)
    first, second = cad.load_scene(path).primitives
    inv = DrawingInventory.from_sources({"main": (path.name, path.read_bytes(), path)})

    def check(identity):
        report = ValidationReport(None, inv.inventory_id)
        evidence = dict(id="e", unit_id="L1", bbox=first["bbox"], entity_handles=[identity])
        _check_evidence(inv, {"e": evidence}, report, {}, task_id="attempt", cache=inv.source_cache)
        return report.blocking

    assert first["handle"] == second["handle"]
    assert not check(first["occurrence_id"])
    assert check(second["occurrence_id"]) == ["INVALID_PRIMITIVE"]
    assert check(first["handle"]) == ["INVALID_PRIMITIVE"]
