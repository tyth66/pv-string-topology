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
from pv_topology.workflow.engine_proofs import build_engine_proof
from pv_topology.workflow.fact_replay import ReplayRecord, fact_bindings, fact_targets
from pv_topology.workflow.fact_validation import DrawingInventory, RULES, validate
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


def test_engine_proof_rejects_swapped_series_subject(tmp_path):
    from test_engineering_verification import PDF, candidate

    context = DrawingInventory.from_bytes(PDF)
    doc = candidate()
    fields = fact_targets(doc)
    bindings = fact_bindings(doc)
    proof_id, proof = build_engine_proof(task_id="job", context=context, candidate_id=None,
                                         artifacts={}, decisions={}, fields=fields, bindings=bindings)
    doc["computations"] = [{"id": "engine", "source": "engine", "proof_id": proof_id,
                             "fact_paths": sorted(fields)}]
    base = validate(json.dumps(doc), context=context, task_id="job", engine_proofs={proof_id: proof})
    assert not base.blocking, base.blocking
    swapped = deepcopy(doc)
    first, other = (rel for rel in swapped["relations"] if rel["kind"] == "series")
    first["subject"], other["subject"] = other["subject"], first["subject"]
    rejected = validate(json.dumps(swapped), context=context, task_id="job", engine_proofs={proof_id: proof})
    assert "ENGINE_PROOF_TARGET" in rejected.blocking


def test_computed_order_without_declared_source_is_rejected(tmp_path):
    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    targets = fact_targets(doc)
    order_path = next(path for path in targets if path.endswith("/order"))
    edges_path = next(path for path in targets if path.endswith("/edges"))
    edited = deepcopy(doc)
    _reverse_series_order(edited)
    job = edited["computations"][0]
    job["fact_paths"].remove(order_path)
    job["fact_paths"].remove(edges_path)
    rejected = validate(json.dumps(edited), context=context, task_id=task, engine_proofs=proofs)
    assert "COMPUTED_WITHOUT_PROOF" in rejected.blocking
    edited["relations"][0]["order"]["method"] = "observed"
    observed = validate(json.dumps(edited), context=context, task_id=task, engine_proofs=proofs)
    assert observed.blocking == ["SERIES_EDGE_CONFLICT"]
    _reverse_series_order(edited)
    assert not validate(json.dumps(edited), context=context, task_id=task, engine_proofs=proofs).blocking


def test_engine_only_facts_reject_unrelated_program_replay(tmp_path):
    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    replay = _replay(task, context, doc, {"order-calc": {}})
    report = validate(json.dumps(doc), context=context, task_id=task, replay=replay, engine_proofs=proofs)
    assert report.blocking == ["REPLAY_BINDING"]


def test_mixed_engine_and_program_replay_and_archive(tmp_path, monkeypatch):
    from contextlib import asynccontextmanager
    import shutil
    from pv_agent import fact_replay
    from pv_agent.settings import AgentSettings
    from pv_topology.workspace.fact_replay import load_replay

    store, task, exported, doc, context, _proofs = _engine_export(tmp_path)
    targets = fact_targets(doc)
    order_path = next(path for path in targets if path.endswith("/order"))
    edges_path = next(path for path in targets if path.endswith("/edges"))
    engine_job = doc["computations"][0]
    engine_job["fact_paths"].remove(order_path)
    engine_job["fact_paths"].remove(edges_path)
    doc["computations"].append({
        "id": "order-calc", "archive": "scripts", "argv": ["python", "order.py"], "lock": "sandbox",
        "inputs": ["drawing.pdf"], "outputs": ["order.json"], "fact_paths": [order_path, edges_path],
    })
    doc["scripts"] = ["order.py"]
    revised = fact_targets(doc)
    commands = []

    @asynccontextmanager
    async def clean(settings, data, source, record, *, references):
        assert references["inventory"][0] == "/inputs/inventory.json"
        record.update(engine_sha256="engine")
        sandbox = AsyncMock()
        sandbox.command.side_effect = [(0, "python 3.14 linux\npackages"), (0, "")]
        sandbox.read.return_value = json.dumps({order_path: revised[order_path],
                                                edges_path: revised[edges_path]}).encode()
        commands.append(sandbox)
        yield sandbox

    monkeypatch.setattr(fact_replay, "drawing_sandbox", clean)
    workspace = AsyncMock()

    async def read(path):
        assert path == "order.py"
        return b"import json; print('order')"

    workspace.read.side_effect = read
    settings = AgentSettings(_env_file=None, sandbox_image="test-image")
    budget = Mock()
    output = store.root / "facts"
    result = asyncio.run(fact_replay.replay_facts(settings, workspace, context, json.dumps(doc), task_id=task,
                                                  output=output, budget=budget))
    assert "replay_id" in result
    assert not [issue for issue in result["issues"] if issue["severity"] == "blocking"]
    assert len(commands) == 1
    assert commands[0].command.await_args_list[1].args == ("python order.py",)
    workspace.suspend.assert_awaited_once()
    saved = output / "fact-replays" / result["replay_id"]
    replay, _scripts = load_replay(saved)
    assert replay.results.keys() == {"order-calc"}
    archived = tmp_path / "archive" / result["replay_id"]
    shutil.copytree(saved, archived)
    proof_path = output / "engine-proofs" / f"{exported['proof_id']}.json"
    shutil.copy(proof_path, archived / f"engine-{exported['proof_id']}.json")
    replayed = asyncio.run(fact_replay.replay_archive(settings, context, json.dumps(doc), task_id=task,
                                                      folder=archived, budget=budget))
    assert replayed["replay_id"] == result["replay_id"]
    assert not [issue for issue in replayed["issues"] if issue["severity"] == "blocking"]
    assert len(commands) == 2


def test_engine_proof_rejects_changed_engine_version(tmp_path, monkeypatch):
    import pv_topology.workflow.fact_replay as replay_module

    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    monkeypatch.setattr(replay_module, "engine_source_sha256", lambda: "0" * 64)
    report = validate(json.dumps(doc), context=context, task_id=task, engine_proofs=proofs)
    assert report.blocking == ["ENGINE_PROOF_STALE"]


def test_engine_membership_and_program_order_can_share_one_document(tmp_path):
    from test_drawing_facts import explain_access, read_drawing

    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    direct = read_drawing(tmp_path / "book.pdf", context.inventory_id)
    explain_access(direct)
    observed = validate(json.dumps(direct), context=context)
    engine = validate(json.dumps(doc), context=context, task_id=task, engine_proofs=proofs)
    assert not observed.blocking and not engine.blocking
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
    assert observed.requirements == engine.requirements == report.requirements
    assert observed.verification["R1"] == engine.verification["series:Q1-01"] == report.verification["series:Q1-01"]
    assert observed.verification["R1"] == {"membership": "supported", "order": "supported"}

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
    assert "SERIES_EDGE_CONFLICT" in accepted.blocking
    # Reproducing the reversal cannot override the polarity printed in the original.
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


def test_reexported_tampered_engine_artifacts_fail_independent_replay(tmp_path):
    from pv_agent.fact_baseline import fact_delivery
    from pv_topology.workspace.fact_sources import observe_drawing, review_sources
    from test_agent_gateway import _settings

    store, task, _, _doc, context, proofs = _engine_export(tmp_path)
    original = next(iter(proofs.values()))
    topology = store.read_artifact(task, "topology")
    row = topology["strings"][0]
    row["ordered_module_ids"].reverse()
    row["edges"][0].reverse()
    store.write_artifact(task, "topology", topology)
    assert verify_engine_proof_state(store, task, original) == "Engine artifacts changed"
    fresh = export_engine_facts(store, task)
    proof = next(iter(load_engine_proofs(store.root / "facts", fresh["facts"]).values()))
    assert verify_engine_proof_state(store, task, proof) == "Independent engine recomputation differs"
    raw = json.dumps(fresh["facts"])
    report = validate(raw, context=context, task_id=task, engine_proofs={proof_id: proof
                       for proof_id, proof in load_engine_proofs(store.root / "facts", fresh["facts"]).items()})
    views = [observe_drawing(store.root / "facts", context, task, unit)[0]["view_id"]
             for unit in context.units()]
    review = review_sources(store.root / "facts", context, raw, task_id=task, view_ids=views,
                            basis="核对原图", facts_digest=report.facts_digest)
    assert "review_id" not in review and "SERIES_EDGE_CONFLICT" in report.blocking
    # A different artifact change with a source-consistent projection still needs independent recomputation.
    row["ordered_module_ids"].reverse()
    row["edges"][0].reverse()
    topology["modules"]["P1-Q0"]["polygon"].reverse()
    store.write_artifact(task, "topology", topology)
    fresh = export_engine_facts(store, task)
    raw = json.dumps(fresh["facts"])
    review = review_sources(store.root / "facts", context, raw, task_id=task, view_ids=views,
                            basis="核对原图", facts_digest=facts_digest(fresh["facts"]))
    with pytest.raises(ValueError, match="ENGINE_PROOF_STALE: Independent engine recomputation differs"):
        fact_delivery(store, task, None, raw, review["review_id"], None, settings=_settings())


def test_prepare_engine_facts_clears_dxf_document_cache(tmp_path):
    import ezdxf
    from pv_topology.extract.sources import _dxf_document_cached, load_dxf_document
    from pv_topology.workflow.engine_facts import prepare_engine_facts

    store, task, *_ = _engine_export(tmp_path)
    drawing = tmp_path / "cache.dxf"
    document = ezdxf.new()
    document.modelspace().add_line((0, 0), (1, 0))
    document.saveas(drawing)
    load_dxf_document(drawing)
    assert _dxf_document_cached.cache_info().currsize == 1
    prepare_engine_facts(store, task)
    assert _dxf_document_cached.cache_info().currsize == 0


def test_independent_replay_clears_dxf_cache_before_work(tmp_path, monkeypatch):
    import pv_topology.extract.sources as sources
    import pv_topology.tools.extraction as extraction
    from pv_topology.workflow.engine_facts import _independent_engine_facts

    store, task, *_ = _engine_export(tmp_path)
    calls = []
    monkeypatch.setattr(sources, "clear_dxf_document_cache", lambda: calls.append("clear"))

    def stop(*args, **kwargs):
        raise RuntimeError("stop after cache clear")

    monkeypatch.setattr(extraction, "extract", stop)
    with pytest.raises(RuntimeError, match="stop after cache clear"):
        _independent_engine_facts(store, task, None, None)
    assert calls == ["clear", "clear"]


def test_replay_reuses_only_its_own_cold_observations(tmp_path, monkeypatch):
    from pv_topology.extract import region_extraction
    from test_minimal_pipeline import unlabeled_pdf, view_and_classify

    unlabeled_pdf(tmp_path / "book.pdf")
    store = tools.TaskStore(tmp_path)
    task = tools.discover(store, "book.pdf")["task_id"]
    view_and_classify(store, task, {"P1": {"roles": ["wiring"], "decision": "extract"}})
    tools.extract(store, task, wiring_config())
    issue, = [i for i in store.read_artifact(task, "issues")["issues"] if i["type"] == "missing_label"]
    change = dict(type="label", route_id=issue["route_id"], region_id=issue["region_id"],
                  string_id="INV-A-03", count=2, bbox=[35, 36, 65, 40])
    tools.extract(store, task, {"corrections": [change]})
    exported = export_engine_facts(store, task)
    proof, = load_engine_proofs(store.root / "facts", exported["facts"]).values()
    observed = Mock(wraps=region_extraction.prepare_pdf)
    monkeypatch.setattr(region_extraction, "prepare_pdf", observed)
    assert verify_engine_proof_state(store, task, proof) is None
    assert observed.call_count == 1
    store.write_artifact(task, "corrections", {"corrections": [dict(change, string_id="INV-A-04")]})
    assert verify_engine_proof_state(store, task, proof) == "Independent engine recomputation differs"
    assert observed.call_count == 2


def test_engine_proof_state_replays_relocated_workspace(tmp_path):
    import shutil
    from pv_topology.workspace.io import write_json_atomic
    from pv_topology.workspace.store import SOURCE_ROOT, TaskStore

    old = tmp_path / "old"
    old.mkdir()
    store, task, _, _, _, proofs = _engine_export(old)
    proof = next(iter(proofs.values()))
    new = tmp_path / "new"
    shutil.copytree(old, new)
    write_json_atomic(new / "runs" / task / SOURCE_ROOT, {"root": str(old)})
    persisted = json.loads((new / "runs" / task / "task.json").read_text())
    assert persisted["source"] == str(old / "book.pdf")
    shutil.rmtree(old)
    moved = TaskStore(new)
    relocated = moved.read_task(task)
    assert relocated["source"] == str(old / "book.pdf")
    assert relocated["sources"]["main"]["source"] == str(new / "book.pdf")
    assert verify_engine_proof_state(moved, task, proof) is None


def test_revision_copy_cannot_reuse_parent_engine_proof(tmp_path):
    _, task, _, doc, context, proofs = _engine_export(tmp_path)
    copied = deepcopy(doc)
    rejected = validate(json.dumps(copied), context=context, task_id="revision-task", engine_proofs=proofs)
    assert rejected.blocking == ["ENGINE_PROOF_BINDING"]
    copied["computations"] = []
    unsupported = validate(json.dumps(copied), context=context, task_id="revision-task", engine_proofs={})
    assert set(unsupported.blocking) == {"COMPUTED_WITHOUT_PROOF"}
    for row in copied["relations"]:
        for field in ("membership", "order", "inverter", "mppt", "terminal"):
            if isinstance(row.get(field), dict):
                row[field]["method"] = "reasoned"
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
            restored, errors = recover_delivery(root, task, None, gateway.settings)
            assert not errors and restored.version == gateway.delivery.version
            assert restored.snapshot == gateway.delivery.snapshot

    asyncio.run(run())
