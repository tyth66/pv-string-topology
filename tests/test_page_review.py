import asyncio
import base64
import json
from unittest.mock import AsyncMock, Mock

import pymupdf
import pytest

pytest.importorskip("opensandbox")
from pv_agent import page_review
from pv_agent.gateway import Gateway, client_for
from pv_agent.pi_booklet import BookletTools
from pv_agent.settings import AgentSettings
from pv_topology.workflow.fact_sources import render_original
from pv_topology.workspace.fact_sources import source_coverage


def test_survey_checks_cad_originals_and_follows_subpixel_text_cluster(tmp_path, monkeypatch):
    import ezdxf

    drawing = tmp_path / "book.dxf"
    doc = ezdxf.new()
    model = doc.modelspace()
    model.add_line((0, 0), (1e9, 1e9))
    for i in range(4):
        model.add_text(f"S{i}", dxfattribs={"insert": (12 * i, 6), "height": 2})
    doc.saveas(drawing)

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            bridge = BookletTools(gateway, Mock(), [], drawing, tmp_path, None)
            reader = AsyncMock(side_effect=['{"1":"整幅有线","2":"空布局"}', '{"1":"放大后见 S0 至 S3"}'])
            monkeypatch.setattr(page_review, "review_originals", reader)
            first = await bridge.invoke("drawing_facts", {"action": "survey"}, None)
            window = json.loads(first["content"][0]["text"])
            assert not window["complete"] and window["missing_units"] == 1
            last = await bridge.invoke("drawing_facts", {"action": "survey"}, None)
            result = json.loads(last["content"][0]["text"])
            assert result["complete"] and result["view_count"] == 3
            assert result["observations"][0]["bbox"] == window["next_views"][0]["bbox"]
            assert reader.await_count == 2 and not gateway.delivery

    asyncio.run(exercise())


def test_survey_cites_only_returned_images_resumes_and_does_not_issue_review(tmp_path, monkeypatch):
    drawing = tmp_path / "book.pdf"
    with pymupdf.open() as doc:
        for n in range(9):
            page = doc.new_page(width=120, height=90)
            page.insert_text((15, 25), str(n + 1))
        doc.save(drawing)

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            budget = Mock()
            bridge = BookletTools(gateway, budget, [], drawing, tmp_path, None)
            invoke = bridge.invoke
            bad = await invoke("drawing_facts", dict(action="survey", unit_id="U1"), None)
            assert "error" in bad
            reader = AsyncMock(side_effect=[
                json.dumps({str(i): f"page {i}" for i in range(1, 9)}), '{}', '{"1":"last page"}',
            ])
            monkeypatch.setattr(page_review, "review_originals", reader)
            first = await invoke("drawing_facts", dict(action="survey"), None)
            assert "error" in first
            context = bridge._inventory
            state = source_coverage(tmp_path, context, gateway.task)
            assert state["view_count"] == 8 and state["missing_units"] == 1
            assert "coverage_id" not in state
            second = await invoke("drawing_facts", dict(action="survey"), None)
            result = json.loads(second["content"][0]["text"])
            assert result["complete"] and result["view_count"] == 9 and result["coverage_id"]
            assert [o["observation"] for o in result["observations"]] == ["last page"]
            assert "bbox" not in result["observations"][0]
            assert not (tmp_path / "fact-reviews").exists()
            assert not gateway.delivery
            await invoke("drawing_facts", dict(action="survey"), None)
            assert reader.await_count == 3
            calls = reader.await_args_list
            assert all(c.kwargs["budget"] is budget and c.kwargs["role"] == "reviewer" for c in calls)
            assert calls[1].kwargs["images"] == calls[2].kwargs["images"]
            sent = calls[0].kwargs["images"] + calls[2].kwargs["images"]
            for unit, image in zip(context.units().values(), sent, strict=True):
                _, original = render_original(context, unit, scale=1)
                assert base64.b64decode(image["data"]) == original

    asyncio.run(exercise())


def test_survey_window_continues_without_recharging_previous_pages(tmp_path, monkeypatch):
    drawing = tmp_path / "book.pdf"
    with pymupdf.open() as doc:
        for n in range(35):
            doc.new_page(width=120, height=90).insert_text((10, 15), str(n))
        doc.save(drawing)

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            audit = Mock()
            budget = Mock()
            budget.after_tool_call.return_value = []
            bridge = BookletTools(gateway, budget, [], drawing, tmp_path, audit)
            sizes = []

            async def review(settings, prompt, *, images, **kwargs):
                sizes.append(len(images))
                return json.dumps({str(i + 1): "page observation" for i in range(len(images))})

            async def call(action, **args):
                result = await bridge.invoke("drawing_facts", dict(action=action, **args), None)
                return json.loads(result["content"][0]["text"])

            monkeypatch.setattr(page_review, "review_originals", review)
            first = await call("survey")
            assert first["view_count"] == 32 and first["missing_units"] == 3 and first["has_more"]
            assert "coverage_id" not in first and not first["complete"]
            last = await call("survey")
            assert last["complete"] and last["view_count"] == 35 and not last["has_more"]
            assert sizes == [8, 8, 8, 8, 3]
            views = [c.kwargs for c in audit.record.call_args_list if c.args == ("reviewer", "original_view")]
            assert len(views) == len({row["unit_id"] for row in views}) == 35
            assert all("observation" not in row for row in views)
            extra = await call("view", unit_id=views[0]["unit_id"], bbox=[1, 1, 40, 40])
            assert extra["coverage_id"] != last["coverage_id"]
            assert extra["coverage_id"] == (await call("coverage"))["coverage_id"]

    asyncio.run(exercise())


def test_survey_preserves_each_uncovered_crop(tmp_path, monkeypatch):
    drawing = tmp_path / "book.pdf"
    with pymupdf.open() as doc:
        doc.new_page(width=120, height=90)
        doc.save(drawing)

    async def exercise():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(drawing.name, {}, inventory_only=True)
            bridge = BookletTools(gateway, Mock(), [], drawing, tmp_path, None)
            await bridge.invoke("drawing_facts", dict(action="view", unit_id="U1", bbox=[0, 0, 60, 90]), None)
            monkeypatch.setattr(page_review, "review_originals", AsyncMock(return_value='{"1":"右半幅"}'))
            reply = await bridge.invoke("drawing_facts", dict(action="survey"), None)
            result = json.loads(reply["content"][0]["text"])
            assert result["complete"] and result["view_count"] == 2
            assert result["observations"] == [dict(unit_id="U1", bbox=[60, 0, 120, 90], observation="右半幅")]

    asyncio.run(exercise())
