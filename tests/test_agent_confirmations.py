import json
import asyncio

import pymupdf
import pytest
pytest.importorskip("langchain_core")
pytest.importorskip("pydantic_settings")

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
    resolved = {"status": "confirmed"}
    missing = {"status": "unresolved"}
    topology = {
        "relations": {
            "series": [{"uid": "series-1", "membership": resolved, "order": resolved}],
            "string_connections": [{"uid": "connection-1", "inverter": missing, "mppt": missing, "terminal": missing}],
            "terminal_mppts": [{"uid": "terminal-parent-1", "target": resolved}],
            "mppt_inverters": [{"uid": "mppt-parent-1", "target": resolved}],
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


def test_confirmation_gate_rejects_repeated_identical_relation_decisions():
    decision = {
        "target_object": "series-1",
        "field": "membership",
        "status": "confirmed",
        "evidence_class": "direct",
        "reason": "原图直接确认。",
    }
    with pytest.raises(confirmations.RelationConfirmationError, match="repeated decisions"):
        confirmations.unique_decisions({"batches": [{"decisions": [decision]}, {"decisions": [decision]}]})


def test_delivery_rejects_conflicting_model_status_and_allows_recheck(tmp_path):
    from pv_agent.gateway import Gateway, client_for
    from pv_agent.settings import AgentSettings
    from test_agent_automatic_delivery import booklet

    booklet(tmp_path / "book.pdf")

    async def exercise():
        settings = AgentSettings(_env_file=None, otel_enabled=False)
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, settings, None, lambda *_: None)
            gateway.enable_model_confirmation()
            await gateway.bind("book.pdf", {})
            assert (await gateway.extract_automatically())["status"] == "completed"
            refs = []
            for unit_id in sorted(gateway.units):
                response = await gateway.invoke("lead", "view_unit", {"unit_id": unit_id}, gateway.units)
                payload = next(item["text"] for item in response if item["type"] == "text")
                refs.append(json.loads(payload)["source_ref"])
            topology = gateway.store.read_artifact(gateway.task, "topology")
            decisions = [
                dict(target_object=uid, field=field, status="unresolved",
                     evidence_class="unresolved", reason="原图存疑")
                for uid, field in confirmations.required_relation_decisions(topology)
            ]
            assert len(decisions) == 16
            assert sum(row["field"] == "connection_order" for row in decisions) == 2
            batch = dict(unit_ids=sorted(gateway.units), region_ids=[], source_refs=refs,
                         observation="复查接线和接入表", decisions=decisions)
            await gateway.confirm_booklet(**batch)
            refused = await gateway.request_delivery("申请交付")
            assert "accepted" not in refused
            assert not (tmp_path / "accepted.json").exists()
            for row in decisions:
                row.update(status="confirmed", evidence_class="direct", reason="核对原图确认")
            await gateway.confirm_booklet(**batch)
            assert "accepted" in await gateway.request_delivery("已重新复核")
            assert gateway.delivery.status == "completed"

    asyncio.run(exercise())


@pytest.mark.parametrize("status,evidence", [("confirmed", "direct"), ("inferred", "inferred")])
def test_model_cannot_resolve_missing_target_by_confirmation_alone(status, evidence):
    topology = {"relations": {"mppt_inverters": [{"uid": "parent", "target": {"status": "unresolved"}}]}}
    decision = dict(target_object="parent", field="target", status=status, evidence_class=evidence, reason="观察")
    with pytest.raises(ValueError, match="parent.target"):
        confirmations.validate_relation_coverage({"batches": [{"decisions": [decision]}]}, topology)


def test_station_keeps_original_confirmation_documents_and_counts_each_observation(tmp_path):
    from copy import deepcopy
    from pv_topology.contracts import merge_station_snapshots
    from pv_topology.contracts.bundle import build_bundle, read_bundle
    from test_station_registry import _mergeable_snapshot, _confirmed_registrations

    store, task, refs = _prepare(tmp_path)
    snapshot = _mergeable_snapshot("dc")
    decisions = []
    for name, rows in snapshot.topology["relations"].items():
        for row in rows:
            fields = ("membership", "order") if name == "series" else ("inverter", "mppt", "terminal")
            for field in fields:
                status = row[field]["status"]
                decisions.append(dict(target_object=row["uid"], field=field, status=status,
                                      evidence_class="direct" if status == "confirmed" else "unresolved",
                                      reason="原图复核"))
    confirmations.record_batch(store, task, unit_ids=list(refs), region_ids=[], source_refs=list(refs.values()),
                               observation="复核两页", decisions=decisions, model="test")
    original = confirmations.load_document(store, task)
    snapshot.evidence["model_confirmation"] = deepcopy(original)
    books = [("a", snapshot), ("b", snapshot)]
    pending = merge_station_snapshots("job-1", "site", books)
    registrations = _confirmed_registrations(pending)
    merged = merge_station_snapshots("job-1", "site", books, registrations=registrations)
    checked = read_bundle(build_bundle("job-1", merged, "2026-12-22"))
    for record in checked.evidence["model_confirmation"]["booklets"]:
        document = {k: v for k, v in record.items() if k != "booklet_id"}
        assert confirmations.validate_document(document)["decision_count"] == 5
        assert document == original
    assert checked.report["evidence_summary"] == {"direct": 6, "inferred": 0, "unresolved": 6}
    checked.report["direct_evidence_count"] += 1
    with pytest.raises(ValueError, match="evidence summary"):
        read_bundle(build_bundle("job-1", checked, "2026-12-22"))
    checked.report["direct_evidence_count"] -= 1
    checked.evidence["model_confirmation"]["booklets"][0]["batches"][0]["observation"] = "changed"
    with pytest.raises(ValueError, match="digest"):
        read_bundle(build_bundle("job-1", checked, "2026-12-22"))


def test_new_target_requires_fresh_confirmations_even_when_status_is_unchanged(tmp_path):
    store, task, refs = _prepare(tmp_path)
    parent = {"uid": "parent", "target": {"status": "confirmed", "target_uid": "inv-1"}}
    topology = {"relations": {"mppt_inverters": [parent]}}
    store.write_artifact(task, "topology", topology)
    batch = dict(unit_ids=list(refs), region_ids=[], source_refs=list(refs.values()), observation="复核设备编号",
                 decisions=[dict(target_object="parent", field="target", status="confirmed",
                                 evidence_class="direct", reason="对应逆变器 1")], model="test")
    confirmations.record_batch(store, task, **batch)
    parent["target"]["target_uid"] = "inv-2"
    store.write_artifact(task, "topology", topology)
    with pytest.raises(ValueError, match="Topology changed"):
        confirmations.delivery_evidence(store, task)
    batch["decisions"][0]["reason"] = "修订后对应逆变器 2"
    confirmations.record_batch(store, task, **batch)
    assert confirmations.delivery_evidence(store, task)["model_confirmation"]["batch_count"] == 1
