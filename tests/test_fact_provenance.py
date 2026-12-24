"""Unified computation provenance across engine, programs and original observations."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from test_minimal_pipeline import wiring_config, wiring_pdf
from pv_topology import tools
from pv_topology.contracts.facts import facts_digest
from pv_topology.workflow.engine_facts import export_engine_facts, verify_engine_proof_state
from pv_topology.workflow.fact_replay import ReplayRecord, fact_targets
from pv_topology.workflow.fact_validation import RULES, validate
from pv_topology.workspace.engine_proofs import load_engine_proofs
from pv_topology.workspace.fact_sources import task_inventory


def _engine_export(root: Path):
    wiring_pdf(root / "book.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "book.pdf")["task_id"]
    tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}})
    tools.extract(store, task, wiring_config())
    exported = export_engine_facts(store, task)
    doc = exported["facts"]
    context = task_inventory(store.read_task(task))
    proofs = load_engine_proofs(store.root / "facts", doc)
    return store, task, exported, doc, context, proofs


def _reverse_series_order(doc):
    series = next(rel for rel in doc["relations"] if rel["kind"] == "series")
    series["order"]["value"].reverse()
    series["edges"] = [{"from": edge["to"], "to": edge["from"], "refs": list(edge["refs"])}
                       for edge in series["edges"]]
    return series


def _replay(task, context, doc, results):
    return ReplayRecord(task_id=task, inventory_id=context.inventory_id, facts_digest=facts_digest(doc),
                        rules=RULES, scripts_sha256="0" * 64, environment={}, results=results)


def test_engine_proof_binds_fields_and_rejects_unproven_edits(tmp_path):
    _, task, exported, doc, context, proofs = _engine_export(tmp_path)
    report = validate(json.dumps(doc), context=context, task_id=task, engine_proofs=proofs)
    assert not report.blocking and "replay" in report.checked
    targets = fact_targets(doc)
    order_path = next(path for path in targets if path.endswith("/order"))
    assert order_path in doc["computations"][0]["fact_paths"]

    edited = deepcopy(doc)
    _reverse_series_order(edited)
    rejected = validate(json.dumps(edited), context=context, task_id=task, engine_proofs=proofs)
    mismatches = {tuple(issue["fields"]): issue for issue in rejected.issues
                  if issue["code"] == "ENGINE_PROOF_MISMATCH"}
    mismatch = mismatches[(order_path,)]
    assert mismatch["targets"] == ["engine"] and mismatch["fields"] == [order_path]
    assert mismatch["expected"] == targets[order_path]
    assert mismatch["observed"] == edited["relations"][0]["order"]["value"]
    assert "ENGINE_PROOF_MISMATCH" in rejected.blocking

    absent = validate(json.dumps(doc), context=context, task_id=task)
    assert absent.blocking == ["ENGINE_PROOF_REQUIRED"]
    unknown = validate(json.dumps(doc), context=context, task_id=task, engine_proofs={})
    assert unknown.blocking == ["ENGINE_PROOF_UNKNOWN"]
    corrupted = deepcopy(proofs)
    proof_id = next(iter(proofs))
    corrupted[proof_id]["fields"][order_path] = ["P1-Q1", "P1-Q0"]
    assert validate(json.dumps(doc), context=context, task_id=task, engine_proofs=corrupted).blocking == [
        "ENGINE_PROOF_CORRUPTED"]


def test_engine_proof_rejects_changed_engine_version(tmp_path, monkeypatch):
    import pv_topology.workflow.fact_replay as replay_module

    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    monkeypatch.setattr(replay_module, "engine_source_sha256", lambda: "0" * 64)
    report = validate(json.dumps(doc), context=context, task_id=task, engine_proofs=proofs)
    assert report.blocking == ["ENGINE_PROOF_STALE"]


def test_engine_membership_and_program_order_can_share_one_document(tmp_path):
    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    targets = fact_targets(doc)
    order_path = next(path for path in targets if path.endswith("/order"))
    edges_path = next(path for path in targets if path.endswith("/edges"))
    doc["computations"][0]["fact_paths"].remove(order_path)
    doc["computations"][0]["fact_paths"].remove(edges_path)
    doc["computations"].append({
        "id": "order-calc", "archive": "scripts", "argv": ["python", "order.py"], "lock": "sandbox",
        "inputs": ["drawing.pdf"], "outputs": ["order.json"], "fact_paths": [order_path, edges_path],
    })
    replay = _replay(task, context, doc, {"order-calc": {order_path: targets[order_path],
                                                        edges_path: targets[edges_path]}})
    report = validate(json.dumps(doc), context=context, task_id=task, replay=replay, engine_proofs=proofs)
    assert not report.blocking and "replay" in report.checked

    revised = deepcopy(doc)
    _reverse_series_order(revised)
    revised_targets = fact_targets(revised)
    new_order, new_edges = revised_targets[order_path], revised_targets[edges_path]
    stale_replay = _replay(task, context, revised, {"order-calc": {order_path: targets[order_path],
                                                                   edges_path: targets[edges_path]}})
    stale = validate(json.dumps(revised), context=context, task_id=task, replay=stale_replay, engine_proofs=proofs)
    assert "ENGINE_PROOF_MISMATCH" not in stale.blocking
    assert "REPLAY_MISMATCH" in stale.blocking
    fresh = _replay(task, context, revised, {"order-calc": {order_path: new_order, edges_path: new_edges}})
    accepted = validate(json.dumps(revised), context=context, task_id=task, replay=fresh, engine_proofs=proofs)
    assert not accepted.blocking
    # The edited order is now proven by the program while membership stays engine-supported.
    assert order_path not in revised["computations"][0]["fact_paths"]
    assert edges_path not in revised["computations"][0]["fact_paths"]
    assert "/relations/series:Q1-01/membership" in revised["computations"][0]["fact_paths"]


def test_engine_proof_state_detects_changed_artifacts(tmp_path):
    store, task, _, _, _, proofs = _engine_export(tmp_path)
    proof = next(iter(proofs.values()))
    assert verify_engine_proof_state(store, task, proof) is None
    topology = store.read_artifact(task, "topology")
    topology["summary"]["string_count"] = 99
    store.write_artifact(task, "topology", topology)
    assert verify_engine_proof_state(store, task, proof) == "Engine artifacts changed"


def test_revision_copy_cannot_reuse_parent_engine_proof(tmp_path):
    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    copied = deepcopy(doc)
    rejected = validate(json.dumps(copied), context=context, task_id="revision-task", engine_proofs=proofs)
    assert rejected.blocking == ["ENGINE_PROOF_BINDING"]
    copied["computations"] = []
    clean = validate(json.dumps(copied), context=context, task_id="revision-task", engine_proofs={})
    assert not clean.blocking


def test_exported_engine_facts_review_and_submit_through_gateway(tmp_path):
    pytest.importorskip("opensandbox")
    from test_agent_gateway import _settings
    from pv_agent.delivery import recover_delivery
    from pv_agent.gateway import Gateway, client_for
    from pv_agent.pi_booklet import BookletTools
    from pv_topology.tools.booklet import discover_registered

    root = tmp_path
    wiring_pdf(root / "book.pdf")
    events = []
    gateway = Gateway(root, client_for(root), _settings(), None, lambda status, data: events.append((status, data)))

    async def run():
        async with gateway.client:
            await gateway.bind("book.pdf", {}, inventory_only=True)
            task = gateway.task
            discover_registered(gateway.store, task)
            tools.view_unit(gateway.store, task, "P1")
            tools.classify_units(gateway.store, task, {
                "P1": {"roles": ["wiring"], "decision": "extract", "reason": "module array"}})
            tools.extract(gateway.store, task, wiring_config())
            exported = export_engine_facts(gateway.store, task)
            doc = exported["facts"]
            bridge = BookletTools(gateway, Mock(), [], root / "book.pdf", root / "facts", None)
            sandbox = AsyncMock()

            async def call(action, **kwargs):
                reply = await bridge.invoke("drawing_facts", dict(action=action, **kwargs), sandbox)
                assert "error" not in reply, reply
                return json.loads(reply["content"][0]["text"])

            manifest = await call("inventory")
            sandbox.read.return_value = json.dumps(doc).encode()
            validation = await call("validate")
            assert not [issue for issue in validation["issues"] if issue["severity"] == "blocking"]
            views = [(await call("view", unit_id=row["unit_id"]))["view_id"] for row in manifest["units"]]
            review = await call("review", view_ids=views, basis="已核对整页", facts_digest=validation["facts_digest"])
            assert "review_id" in review, review
            submitted = await call("submit", review_id=review["review_id"])
            assert gateway.delivery is not None
            assert submitted["accepted"] == gateway.delivery.version
            assert gateway.delivery.status == "completed_with_unresolved"
            assert gateway.delivery.snapshot.topology["strings"][0]["code"] == "Q1-01"
            proof_name = f"engine-{exported['proof_id']}.json"
            assert proof_name in gateway.delivery.snapshot.evidence["source_reviews"][0]["archive"]
            assert f"{review['review_id']}/{proof_name}" in gateway.delivery.archive
            assert any(status == "validating" for status, _ in events)
            restored, errors = recover_delivery(root, task, None, gateway.settings,
                                                require_model_confirmation=True)
            assert not errors and restored.version == gateway.delivery.version
            assert restored.snapshot == gateway.delivery.snapshot

    asyncio.run(run())
