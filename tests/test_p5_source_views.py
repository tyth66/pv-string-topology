import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock

import pymupdf
import pytest

pytest.importorskip("opensandbox")
from pv_agent.gateway import Gateway, client_for
from pv_agent.pi_booklet import BookletTools
from pv_agent.settings import AgentSettings
from pv_topology.workflow.fact_sources import render_original
from pv_topology.workspace.fact_sources import source_coverage
from test_minimal_pipeline import wiring_dxf


def test_cad_originals_match_review_pixels_and_resume_coverage(tmp_path):
    drawing = tmp_path / "book.dxf"
    wiring_dxf(drawing)

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            tools = BookletTools(gateway, Mock(), [], drawing, tmp_path, None)
            ctx = gateway.drawing_inventory
            answer = await tools.invoke("view_unit", {"unit_id": ["L1", "L2"]}, None)
            for index, unit in enumerate(ctx.units().values()):
                meta = json.loads(answer["content"][index*2]["text"])
                assert meta["can_cite"] and meta.get("view_id")
                view, png = render_original(ctx, unit)
                assert meta["source_ref"]["bbox"] == unit["bbox"]
                assert base64.b64decode(answer["content"][index*2+1]["data"]) == png
                saved = tmp_path / "fact-views" / (meta["view_id"] + ".json")
                assert json.loads(saved.read_bytes())["view"] == view
            plan = source_coverage(tmp_path, ctx, gateway.task)
            assert plan["complete"] and plan["view_count"] == 2
            again = await tools.invoke("drawing_facts", {"action": "view", "unit_id": "L1"}, None)
            assert json.loads(again["content"][0]["text"])["view_id"] == json.loads(answer["content"][0]["text"])["view_id"]
            assert source_coverage(tmp_path, ctx, gateway.task) == plan

    asyncio.run(exercise())


def test_tall_pdf_requires_the_exact_returned_tiles_for_one_original_view(tmp_path):
    drawing = tmp_path / "tall.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=1800)
        for y in range(40, 1800, 40):
            page.insert_text((20, y), f"MPPT1  Q1-{y}")
        doc.save(drawing)

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            tools = BookletTools(gateway, Mock(), [], drawing, tmp_path, None)
            ctx = gateway.drawing_inventory
            args = {"unit_id": "U1"}
            raw = await tools.tools["view_unit"].ainvoke(args)
            assert json.loads(raw[0]["text"])["overlapping_tiles"] == len(raw) - 1 > 1
            for incomplete in (raw[:-1], [raw[0], *reversed(raw[1:])]):
                tools.tools["view_unit"] = AsyncMock()
                tools.tools["view_unit"].ainvoke.return_value = incomplete
                reply = await tools.invoke("view_unit", args, None)
                assert "error" in reply or not json.loads(reply["content"][0]["text"])["can_cite"]
                assert source_coverage(tmp_path, ctx, gateway.task)["view_count"] == 0
            tools.tools["view_unit"].ainvoke.return_value = raw
            reply = await tools.invoke("view_unit", args, None)
            meta = json.loads(reply["content"][0]["text"])
            assert meta["can_cite"] and meta["view_id"]
            view, _ = render_original(ctx, ctx.units()["U1"])
            saved = tmp_path / "fact-views" / (meta["view_id"] + ".json")
            assert json.loads(saved.read_bytes())["view"] == view
            assert source_coverage(tmp_path, ctx, gateway.task)["complete"]

    asyncio.run(exercise())


def test_view_unit_does_not_credit_overlays_omissions_or_outside_crops(tmp_path):
    drawing = tmp_path / "book.dxf"
    wiring_dxf(drawing)

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            budget = Mock()
            tools = BookletTools(gateway, budget, [], drawing, tmp_path, None)
            args = {"unit_id": "L1"}
            raw = await tools.tools["view_unit"].ainvoke(args)
            original = json.loads(raw[0]["text"])
            tools.tools["view_unit"] = AsyncMock()
            for override in ({"overlay": True}, {"texts_omitted": 1},
                             {"source_ref": dict(original["source_ref"], bbox=[-1e9, 0, 1, 1])}):
                block = dict(raw[0], text=json.dumps(dict(original, **override)))
                tools.tools["view_unit"].ainvoke.return_value = [block, raw[1]]
                reply = await tools.invoke("view_unit", args, None)
                meta = json.loads(reply["content"][0]["text"])
                assert not meta["can_cite"] and "view_id" not in meta
            assert not (tmp_path / "fact-views").exists()
            assert all(c.args[1] == "view_unit" for c in budget.after_tool_call.call_args_list)

    asyncio.run(exercise())


def test_validate_shows_coverage_and_exact_next_missing_view_without_granting_review(tmp_path):
    from pv_agent.fact_feedback import highlights
    from test_drawing_facts import read_drawing
    from test_minimal_pipeline import wiring_pdf

    drawing = tmp_path / "book.pdf"
    wiring_pdf(drawing)
    with pymupdf.open(drawing) as pdf:
        pdf[0].set_mediabox(pymupdf.Rect(0, 0, 4100.123, 1200.456))
        pdf.saveIncr()

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            budget = Mock()
            tools = BookletTools(gateway, budget, [], drawing, tmp_path, None)
            sandbox = AsyncMock()
            sandbox.read.return_value = json.dumps(read_drawing(drawing, tools._inventory.inventory_id)).encode()

            async def call(action, **kwargs):
                answer = await tools.invoke("drawing_facts", dict(action=action, **kwargs), sandbox)
                assert "error" not in answer, answer
                return json.loads(answer["content"][0]["text"])

            overview = await tools.invoke("view_unit", dict(unit_id="U1", scale=.2), None)
            assert not json.loads(overview["content"][0]["text"])["can_cite"]
            before = await call("validate")
            plan = before["source_coverage"]
            assert plan["missing_units"] == 1 and plan["view_count"] == 0
            assert highlights(before)["source_coverage"] == plan
            assert "review_id" not in before and "coverage_id" not in plan
            assert "source_coverage" not in budget.after_tool_call.call_args.args[2]
            left, right = (await call("coverage"))["next_views"]
            for extra in ({"scale": 2}, {"bbox": left["bbox"]}):
                bad = await tools.invoke("drawing_facts", dict(action="view", unit_id="U1", next_missing=True, **extra), sandbox)
                assert "error" in bad
            assert (await call("coverage"))["view_count"] == 0
            for request in (left, right):
                actual = await call("view", unit_id="U1", next_missing=True)
                assert actual["bbox"] == request["bbox"] and actual["can_cite"]
            done = await call("validate")
            assert done["source_coverage"]["complete"] and "review_id" not in done
            assert done["issues"] == before["issues"] and done["checked"] == before["checked"]
            stale = await tools.invoke("drawing_facts", dict(action="view", unit_id="U1", next_missing=True), sandbox)
            assert "error" in stale and (await call("coverage"))["view_count"] == 2

    asyncio.run(exercise())


def test_cad_subpixel_text_cluster_provides_a_readable_original_crop(tmp_path):
    import ezdxf
    from pv_topology.workflow.units import render_layout

    drawing = tmp_path / "book.dxf"
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_line((0, 0), (1e9, 1e9))
    for i in range(4):
        model.add_text(f"S{i}", dxfattribs={"insert": (12 * i, 6), "height": 2})
    doc.saveas(drawing)
    _, meta = render_layout(drawing, "Model", inventory_bounds=True)
    x0, y0, x1, y1 = meta["text_cluster_bbox"]
    assert x0 < 0 < 36 < x1 < 100 and y0 < 6 < y1
    _, crop = render_layout(drawing, "Model", meta["text_cluster_bbox"])
    assert crop["texts_rendered"] == 4 and "text_cluster_bbox" not in crop
    from pv_topology.workflow.fact_inventory import DrawingInventory
    from pv_topology.workflow.fact_sources import check_sources
    from pv_topology.workspace.fact_sources import observe_drawing

    ctx = DrawingInventory.from_sources({"main": ("book.dxf", drawing.read_bytes(), drawing)})
    observe_drawing(tmp_path, ctx, "task", "L2")
    overview, _ = observe_drawing(tmp_path, ctx, "task", "L1")
    plan = source_coverage(tmp_path, ctx, "task")
    assert not plan["complete"] and "coverage_id" not in plan
    assert plan["next_views"] == overview["next_views"] == [
        dict(action="view", unit_id="L1", bbox=meta["text_cluster_bbox"])
    ]
    review = dict(views=[render_original(ctx, unit)[0] for unit in ctx.units().values()],
                  expected_count=None, independent=None, count_record=None)
    report = Mock()
    check_sources(report, ctx, dict(objects=[], evidence=[dict(id="e", unit_id="L1", bbox=[0, 5, 30, 7])]), review)
    assert [c.args[0] for c in report.issue.call_args_list] == ["INCOMPLETE_PAGE_VIEW", "EVIDENCE_NOT_VIEWED"]
    observe_drawing(tmp_path, ctx, "task", "L1", bbox=meta["text_cluster_bbox"])
    assert source_coverage(tmp_path, ctx, "task")["complete"]
