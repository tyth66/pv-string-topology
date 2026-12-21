import json
import asyncio

import pymupdf
import pytest

from pv_agent import confirmations
from pv_topology import tools


def _booklet(path):
    with pymupdf.open() as document:
        for page_number in range(2):
            page = document.new_page(width=140, height=90)
            page.draw_rect((32, 40, 52, 50), color=(.4, .4, .4), width=.4)
            page.draw_line((25, 45), (60, 45), color=(0, .5, 0), width=.65)
            page.insert_text((34, 41), f"Q{page_number + 1}-01(1)", fontsize=8)
        document.save(path)


def _prepare(tmp_path):
    _booklet(tmp_path / "book.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    refs = {}
    for unit_id in ("P1", "P2"):
        _, meta = tools.view_unit(store, task, unit_id)
        refs[unit_id] = meta["source_ref"]
    return store, task, refs


def _decisions():
    return [{
        "target_object": "string-Q1-01",
        "field": "membership",
        "status": "confirmed",
        "evidence_class": "direct",
        "reason": "原图中的组件轮廓和组串编号直接对应。",
    }]


def test_confirmation_batches_require_original_evidence_and_cover_all_units(tmp_path):
    store, task, refs = _prepare(tmp_path)

    first = confirmations.record_batch(
        store,
        task,
        unit_ids=["P1"],
        region_ids=["P1-R1"],
        source_refs=[refs["P1"]],
        observation="第 1 页原图确认组件归属。",
        decisions=_decisions(),
        model="test-model",
    )
    assert first["summary"]["evidence_class_counts"] == {"direct": 1}
    with pytest.raises(ValueError, match="missing booklet units"):
        confirmations.validate_complete(store, task, {"P1", "P2"})

    second_decision = _decisions()[0] | {
        "target_object": "string-Q2-01",
        "field": "series_order",
        "status": "inferred",
        "evidence_class": "inferred",
        "reason": "第 2 页走线连续性支持该串联顺序。",
    }
    confirmations.record_batch(
        store,
        task,
        unit_ids=["P2"],
        region_ids=[],
        source_refs=[refs["P2"]],
        observation="第 2 页原图支持串联顺序推断。",
        decisions=[second_decision],
        model="test-model",
    )
    summary = confirmations.validate_complete(store, task, {"P1", "P2"})
    assert summary["batch_count"] == 2
    assert summary["evidence_class_counts"] == {"direct": 1, "inferred": 1}

    document = json.loads(confirmations.record_path(store, task).read_text(encoding="utf-8"))
    assert document["schema_version"] == 1


def test_confirmation_rejects_unresolved_without_explicit_unresolved_evidence(tmp_path):
    store, task, refs = _prepare(tmp_path)
    decision = _decisions()[0] | {
        "status": "unresolved",
        "evidence_class": "direct",
        "reason": "原图无法确定该关系。",
    }
    with pytest.raises(ValueError, match="unresolved evidence_class"):
        confirmations.record_batch(
            store,
            task,
            unit_ids=["P1", "P2"],
            region_ids=[],
            source_refs=[refs["P1"], refs["P2"]],
            observation="存在未决关系。",
            decisions=[decision],
            model="test-model",
        )


def test_runtime_delivery_requires_confirmation_before_selection_validation(tmp_path):
    from pv_agent.gateway import Gateway, client_for
    from pv_agent.settings import AgentSettings

    _booklet(tmp_path / "book.pdf")

    async def exercise():
        settings = AgentSettings(_env_file=None, otel_enabled=False)
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, settings, None, lambda *_: None)
            gateway.enable_model_confirmation()
            await gateway.bind("book.pdf", {})
            blocked = await gateway.request_delivery("ready")
            assert blocked["problems"][0]["type"] == "model_confirmation_required"

            refs = []
            for unit_id in sorted(gateway.units):
                response = await gateway.invoke("lead", "view_unit", {"unit_id": unit_id}, gateway.units)
                if isinstance(response, list):
                    text = next(item["text"] for item in response if item.get("type") == "text")
                    payload = json.loads(text)
                else:
                    payload = json.loads(response)
                refs.append(payload["source_ref"])
            confirmation = await gateway.confirm_booklet(
                unit_ids=sorted(gateway.units),
                region_ids=[],
                source_refs=refs,
                observation="完成全册原图核查。",
                decisions=_decisions(),
            )
            assert confirmation["summary"]["unit_count"] == 2
            missing_selection = await gateway.request_delivery("ready")
            assert missing_selection["error"].startswith("Select a working station")

    asyncio.run(exercise())


def test_confirmation_gate_requires_each_topology_relation():
    topology = {
        "relations": {
            "series": [{"uid": "series-1"}],
            "string_connections": [{"uid": "connection-1"}],
            "terminal_mppts": [{"uid": "terminal-parent-1"}],
            "mppt_inverters": [{"uid": "mppt-parent-1"}],
        }
    }
    document = {
        "schema_version": 1,
        "batches": [{"decisions": [
            {"target_object": "series-1", "field": "membership", "status": "confirmed",
             "evidence_class": "direct", "reason": "direct"},
            {"target_object": "series-1", "field": "order", "status": "inferred",
             "evidence_class": "inferred", "reason": "inferred"},
        ]}]
    }
    document["batches"][0]["decisions"] += [
        {"target_object": "connection-1", "field": field, "status": "unresolved",
         "evidence_class": "unresolved", "reason": "unresolved"}
        for field in ("inverter", "mppt", "terminal")
    ]
    document["batches"][0]["decisions"] += [
        {"target_object": "terminal-parent-1", "field": "target", "status": "confirmed",
         "evidence_class": "direct", "reason": "direct"},
        {"target_object": "mppt-parent-1", "field": "target", "status": "confirmed",
         "evidence_class": "direct", "reason": "direct"},
    ]
    from pv_agent.confirmations import validate_relation_coverage

    assert validate_relation_coverage(document, topology)["required_relation_count"] == 7
