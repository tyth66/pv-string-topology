import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("opensandbox")

from pv_agent.gateway import Gateway, client_for
from pv_agent.pi_booklet import propose_candidate
from pv_agent.settings import AgentSettings
from test_candidate_gateway import WIRING, _call, _electrical
from test_minimal_pipeline import wiring_config, wiring_pdf


def test_pi_proposal_creates_reviewable_candidate_without_replacing_working_station(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def run():
        settings = AgentSettings(_env_file=None, otel_enabled=False)
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, settings, 1, lambda *_: None)
            await gateway.bind("book.pdf", {})
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            await _call(gateway, "lead", "extract", {"config": wiring_config()})
            before = gateway.store.read_artifact(gateway.task, "topology")
            change = _electrical(before["strings"][0]["route_id"], ref, "MPPT1", "PV1")
            result = await propose_candidate(gateway, {"corrections": [change]})
            assert result["status"] == "completed"
            assert result["candidate_id"] in (await _call(gateway, "lead", "list_candidates", {}))["valid_candidate_ids"]
            assert before == gateway.store.read_artifact(gateway.task, "topology")
            assert gateway.delivery is None
            change["source_ref"] = dict(ref, unit_id="P2")
            with pytest.raises(ValueError, match="non-overlay|view_unit"):
                await propose_candidate(gateway, {"corrections": [change]})

    asyncio.run(run())


@pytest.mark.parametrize("data", [{"manifest": {}}, {"corrections": [], "accepted": True}, {"corrections": [{}]}])
def test_pi_rejects_unbound_or_forged_drafts(data):
    gateway = Mock(invoke=AsyncMock())
    with pytest.raises(ValueError):
        asyncio.run(propose_candidate(gateway, data))
    gateway.invoke.assert_not_awaited()


def test_service_pi_uses_shared_confirmation_and_delivery_gate(tmp_path, monkeypatch):
    from pv_agent import runtime, pi_booklet
    from test_agent_automatic_delivery import booklet

    booklet(tmp_path / "book.pdf")
    settings = AgentSettings(_env_file=None, booklet_runtime="pi", otel_enabled=False)

    async def investigate(gateway, *args, **kwargs):
        assert gateway.require_model_confirmation
        assert not gateway.receipt.exists()
        engine = next(tool for tool in args[3] if tool.name == "run_engine")
        engine_reply = await engine.ainvoke({})
        assert engine_reply["strings"] == 2
        assert "record_string_count" in engine_reply["instructions"]
        assert gateway.receipt.exists()
        denied = await gateway.request_delivery("text alone")
        assert "accepted" not in denied
        return "incomplete"

    dispatched = AsyncMock(side_effect=investigate)
    monkeypatch.setattr(pi_booklet, "investigate", dispatched)
    result = asyncio.run(runtime.run_station_agent(tmp_path, "book.pdf", {}, settings, None, "test",
                                            lambda *_: None))
    dispatched.assert_awaited_once()
    assert result.delivery is None
    assert not (tmp_path / "accepted.json").exists()
    assert result.problems[0]["type"] == "model_confirmation_required"


def test_pi_distinguishes_rejected_confirmations_from_delivery_findings():
    from pv_agent.pi_booklet import BookletTools
    from pv_agent.runtime import _confirm_booklet_tool, _request_delivery_tool

    gateway = Mock()
    gateway.available.return_value = []
    gateway.confirm_booklet = AsyncMock(return_value={"error": "missing original view"})
    gateway.request_delivery = AsyncMock(return_value={"problems": [{"type": "missing_units"}]})
    tools = BookletTools(gateway, Mock(), [_confirm_booklet_tool(gateway), _request_delivery_tool(gateway)],
                         None, None, None)
    args = dict(unit_ids=["P1"], region_ids=[], source_refs=[{}], observation="review", decisions=[
        dict(target_object="string", field="connection_order", status="confirmed", evidence_class="direct", reason="view")])
    assert asyncio.run(tools.invoke("confirm_booklet", args, None)) == {"error": "missing original view"}
    reply = asyncio.run(tools.invoke("request_delivery", {"decision": "review"}, None))
    assert json.loads(reply["content"][0]["text"]) == gateway.request_delivery.return_value


def test_child_output_errors_are_recoverable_but_shared_budget_is_binding(monkeypatch, tmp_path):
    from pv_agent import pi_booklet
    from pv_agent.budget import TaskBudgetExceeded

    gateway = Mock()
    gateway.available.return_value = []
    budget = Mock()
    tools = pi_booklet.BookletTools(gateway, budget, [], tmp_path / "book.pdf", tmp_path, None)
    exhausted = TaskBudgetExceeded("model_calls", limit=1, used=1, detail="no calls left")
    child = AsyncMock(side_effect=[ValueError("Replay failed"), exhausted])
    monkeypatch.setattr(pi_booklet, "run_experiment", child)
    args = {"prompt": "Inspect page 2"}
    assert asyncio.run(tools.invoke("delegate_investigation", args, None)) == {"error": "Replay failed"}
    assert child.await_args.kwargs["budget"] is budget
    with pytest.raises(TaskBudgetExceeded):
        asyncio.run(tools.invoke("delegate_investigation", args, None))


def test_replayed_wiring_replaces_detector_but_keeps_access_and_delivery_checks(tmp_path, monkeypatch):
    from pv_agent.delivery import inspect_delivery
    from pv_topology.extract import region_extraction
    from test_agent_automatic_delivery import booklet

    booklet(tmp_path / "book.pdf")

    async def run():
        settings = AgentSettings(_env_file=None, otel_enabled=False)
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, settings, 2, lambda *_: None)
            await gateway.bind("book.pdf", {})
            await gateway.extract_automatically()
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            before = gateway.store.read_artifact(gateway.task, "topology")
            monkeypatch.setattr(region_extraction, "_select", lambda *_a, **_kw: pytest.fail("used wiring detector"))
            rows = [dict(string_id=f"INV1-{11+i}", group_id="INV1", label=i, path=[i*6+4],
                         modules=list(range(i*6, i*6+4))) for i in range(2)]
            region = dict(source_ref=ref, basis="closed panels crossed by continuous cable", strings=rows)
            proposal = {"wiring_observations": {"P1-R1": region}}
            denied = await gateway.invoke("lead", "extract", {"config": proposal}, gateway.units)
            assert "error" in denied
            for change in [dict(source_ref=dict(ref, unit_id="P2")), dict(strings=[dict(rows[0], modules=[0, 0])]),
                           dict(strings=[dict(rows[0], modules=[0, 2, 1, 3])]),
                           dict(strings=[dict(rows[0], path=[9999])]), dict(strings=[dict(rows[0], accepted=True)])]:
                with pytest.raises(ValueError):
                    await propose_candidate(gateway, {"wiring_observations": {"P1-R1": {**region, **change}}})
            result = await propose_candidate(gateway, proposal)
            assert result["status"] == "completed", result
            assert before == gateway.store.read_artifact(gateway.task, "topology")
            cid = result["candidate_id"]
            await _call(gateway, "lead", "commit_candidate", {"candidate_id": cid})
            review = inspect_delivery(gateway.store, gateway.task, 2, "verified", {"candidate": cid},
                                      use_verified_cache=False)
            assert review.delivery, review.problems
            assert len(review.delivery.snapshot.topology["modules"]) == 8
            assert len(review.delivery.snapshot.topology["mppts"]) == 2
            assert gateway.delivery is None
            (tmp_path / "book.pdf").write_bytes(b"changed")
            assert not inspect_delivery(gateway.store, gateway.task, 2, "verified", {"candidate": cid}).delivery

    asyncio.run(run())


def test_large_replies_go_to_sandbox_and_file_confirmations_use_same_gate():
    from pv_agent.pi_booklet import BookletTools
    from pv_agent.runtime import _confirm_booklet_tool

    gateway = Mock()
    gateway.available.return_value = []
    gateway.confirm_booklet = AsyncMock(return_value={"error": "cross-page evidence missing"})
    tools = BookletTools(gateway, Mock(), [_confirm_booklet_tool(gateway)], None, None, None)
    sandbox = AsyncMock()
    sandbox.export.return_value = "/workspace/report.json"
    raw = json.dumps({"items": ["details"] * 60000})
    tools.tools["read_artifact"] = AsyncMock()
    tools.tools["read_artifact"].ainvoke.return_value = raw
    response = asyncio.run(tools.invoke("read_artifact", {}, sandbox))
    assert len(json.dumps(response)) < 1000
    assert json.loads(response["content"][0]["text"])["file"] == sandbox.export.return_value
    sandbox.export.assert_awaited_once_with(raw.encode())
    sandbox.read.return_value = b'{"decisions":[]}'
    assert "error" in asyncio.run(tools.invoke("confirm_from_file", {}, sandbox))
    gateway.confirm_booklet.assert_not_awaited()
    decision = dict(target_object="string", field="connection_order", status="confirmed",
                    evidence_class="direct", reason="view")
    args = dict(unit_ids=["P1"], region_ids=[], source_refs=[{}], observation="review", decisions=[decision])
    sandbox.read.return_value = json.dumps(args).encode()
    assert asyncio.run(tools.invoke("confirm_from_file", {}, sandbox)) == {"error": "cross-page evidence missing"}
    gateway.confirm_booklet.assert_awaited_once_with(**args)


def test_large_run_engine_result_keeps_instructions_and_summary():
    from pv_agent.pi_booklet import BookletTools

    gateway = Mock()
    gateway.available.return_value = []
    tools = BookletTools(gateway, Mock(), [], None, None, None)
    sandbox = AsyncMock()
    sandbox.export.return_value = "/workspace/engine.json"
    instructions = "调用 record_string_count 后必须立即重新调用 extract。"
    result = dict(
        instructions=instructions, guidance="核对疑点", status="completed", strings=2,
        membership_supported=True, label_bindings_supported=True,
        investigation=dict(total=2, automatic=2, pending={}, extractable=True),
        measured={"region_results": ["details"] * 2000},
    )
    tools.tools["run_engine"] = AsyncMock()
    tools.tools["run_engine"].ainvoke.return_value = result
    response = asyncio.run(tools.invoke("run_engine", {}, sandbox))
    report = json.loads(response["content"][0]["text"])
    assert report["file"] == sandbox.export.return_value
    assert report["instructions"] == instructions
    assert report["guidance"] == "核对疑点"
    assert report["status"] == "completed" and report["strings"] == 2
    assert report["investigation"] == dict(total=2, automatic=2, extractable=True, pending=0)
    assert "measured" not in report
    assert len(json.loads(sandbox.export.await_args.args[0])["measured"]["region_results"]) == 2000
    assert len(json.dumps(response)) < 2000


@pytest.mark.parametrize("large", [False, True])
def test_pi_can_continue_investigation_after_proposing_candidate(large):
    from pv_agent.pi_booklet import BookletTools

    gateway = Mock()
    gateway.available.return_value = []
    tools = BookletTools(gateway, Mock(), [], None, None, None)
    sandbox = AsyncMock()
    sandbox.export.return_value = "/workspace/report.json"
    summary = dict(candidate_id="revised", base_candidate_id="original", status="needs_correction",
                   open_issues=2, unresolved_issues=1)
    tools._propose = AsyncMock(return_value=dict(summary, region_results=["details"] * (2000 if large else 1)))
    response = asyncio.run(tools.invoke("propose_candidate", {}, sandbox))
    report = json.loads(response["content"][0]["text"])
    assert summary.items() <= report.items()
    assert report["next_query"] == {"read_candidate": {"candidate_id": "revised", "section": "investigation"}}
    if large:
        assert report["file"] == sandbox.export.return_value and "region_results" not in report
        assert len(json.loads(sandbox.export.await_args.args[0])["region_results"]) == 2000
    else:
        sandbox.export.assert_not_awaited()


def test_parallel_children_use_independent_workspaces_and_shared_inputs(tmp_path, monkeypatch):
    from pv_agent import pi_booklet

    gateway = Mock()
    gateway.available.return_value = []
    refs = {"table": ("/inputs/ref0.pdf", b"table")}
    budget = Mock()
    tools = pi_booklet.BookletTools(gateway, budget, [], tmp_path / "book.pdf", tmp_path, None, references=refs)
    both = asyncio.Event()
    folders = set()

    async def experiment(drawing, folder, prompt, settings, **kwargs):
        assert kwargs["budget"] is budget
        assert kwargs["references"] == refs
        folder.mkdir(parents=True)
        folders.add(folder)
        if len(folders) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 2)
        (folder / "candidate.json").write_text(json.dumps({"page": prompt}))
        (folder / "evidence.png").write_bytes(b"pixels")
        return {"conclusion": prompt}

    monkeypatch.setattr(pi_booklet, "run_experiment", experiment)
    args = {"prompt": ["P1", "P2"]}
    reply = asyncio.run(tools.invoke("delegate_investigation", args, None))
    assert [json.loads(r["text"])["candidate"]["page"] for r in reply["content"] if r["type"] == "text"] == args["prompt"]
    assert len(folders) == 2


def test_wiring_can_bind_electrical_observations_without_a_native_access_table(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def run():
        settings = AgentSettings(_env_file=None, otel_enabled=False)
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, settings, 1, lambda *_: None)
            await gateway.bind("book.pdf", {})
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            electrical = dict(inverter_id="Q1", mppt="MPPT1", terminal="PV1", source_ref=ref,
                              status="inferred", basis="synthetic drawing hypothesis")
            row = dict(string_id="Q1-01", label=0, modules=[0, 1], path=[2], electrical=electrical)
            region = dict(source_ref=ref, basis="original wiring", strings=[row])
            result = await propose_candidate(gateway, {"wiring_observations": {"P1-R1": region}})
            labels = await _call(gateway, "lead", "read_candidate",
                                 {"candidate_id": result["candidate_id"], "section": "labels"})
            label = labels["records"][0]
            assert [label[k] for k in ("inverter_id", "mppt", "terminal")] == ["Q1", "MPPT1", "PV1"]
            assert label["mppt_status"] == "inferred"
            assert not gateway.receipt.exists()

    asyncio.run(run())


def test_pi_overview_points_to_original_tiles_and_keeps_crop_references(tmp_path):
    import pymupdf
    from pv_agent.pi_booklet import BookletTools
    from pv_topology.contracts.confirmations import _covered
    from pv_topology.workflow.evidence import _nonoverlay_view_matches

    path = tmp_path / "book.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page(width=3000, height=1800)
        page.draw_line((80, 900), (2900, 900))
        doc.save(path)

    async def run():
        async with client_for(tmp_path) as client:
            settings = AgentSettings(_env_file=None, otel_enabled=False)
            gateway = Gateway(tmp_path, client, settings, None, lambda *_: None)
            await gateway.bind(path.name, {}, start_survey=False)
            tools = BookletTools(gateway, Mock(), [], path, tmp_path, None)

            async def view(**args):
                result = await tools.invoke("view_unit", args, None)
                assert result["content"][1]["type"] == "image"
                return json.loads(result["content"][0]["text"])

            batch = await view(unit_id=["P1"], scale=1)
            assert not batch["can_cite"] and batch["next_views"] == [{"unit_id": "P1", "scale": 1}]
            overview = await view(**batch["next_views"][0])
            assert overview["scale"] < 1 and not overview["can_cite"]
            details = [await view(**args) for args in overview["next_views"]]
            assert len(details) == 2 and all(row["can_cite"] for row in details)
            ledger = gateway.store.read_artifact(gateway.task, "units")
            assert not _nonoverlay_view_matches(ledger, overview["source_ref"])
            refs = [row["source_ref"] for row in details]
            assert all(_nonoverlay_view_matches(ledger, ref) for ref in refs)
            assert _covered(refs, overview["source_ref"])
            assert not _covered(refs[:1], overview["source_ref"])

    asyncio.run(run())

def test_pi_confirmation_lists_original_crops_separately_from_full_pages(tmp_path):
    from pv_agent.pi_booklet import BookletTools
    from test_agent_automatic_delivery import booklet

    path = tmp_path / "book.pdf"
    booklet(path)

    async def run():
        async with client_for(tmp_path) as client:
            settings = AgentSettings(_env_file=None, otel_enabled=False)
            gateway = Gateway(tmp_path, client, settings, None, lambda *_: None)
            await gateway.bind(path.name, {})
            await gateway.extract_automatically()
            tools = BookletTools(gateway, Mock(), [], path, tmp_path, None)

            async def invoke(name, **args):
                result = await tools.invoke(name, args, None)
                return json.loads(result["content"][0]["text"])

            initial = await invoke("confirmation_requirements", pending_only=True)
            assert initial["unconfirmed_units"] == ["P1", "P2"]
            assert initial["summary"] == {"missing_fields": len(initial["relations"]), "unconfirmed_units": 2,
                                           "open_issues_by_type": {}}
            assert initial["relations"] and not initial["full_views"] and not initial["crop_views"]
            assert {item["unit_id"] for item in initial["missing_views"]} == {"P1", "P2"}
            page = await invoke("view_unit", unit_id="P1", scale=1)
            overlay = await invoke("view_unit", unit_id="P1", bbox=[0, 0, 90, 90], overlay=True)
            crop = await invoke("view_unit", unit_id="P1", bbox=[0, 0, 100, 100])
            assert page["can_cite"] and crop["can_cite"] and not overlay["can_cite"]
            requirements = await invoke("confirmation_requirements")
            assert page["source_ref"] in requirements["full_views"]
            assert crop["source_ref"] not in requirements["full_views"]
            assert crop["source_ref"] in requirements["crop_views"]
            assert overlay["source_ref"] not in requirements["crop_views"]
            assert {view["unit_id"] for view in requirements["missing_views"]} == {"P2"}
            assert all(row["needs_confirmation"] for row in requirements["relations"])
            table = await invoke("view_unit", unit_id="P2", scale=1)
            first = requirements["relations"][0]
            await gateway.confirm_booklet(
                unit_ids=["P1", "P2"], region_ids=[], source_refs=[page["source_ref"], table["source_ref"]],
                observation="fixture", decisions=[dict(target_object=first["target_object"], field=first["field"],
                                                       status="confirmed", evidence_class="direct", reason="fixture")],
            )
            pending = await invoke("confirmation_requirements", pending_only=True)
            assert pending["relations"] == requirements["relations"][1:]
            assert not pending["missing_views"]
            assert pending["unconfirmed_units"] == []
            assert pending["summary"]["missing_fields"] == len(initial["relations"]) - 1
            gateway.gaps = [{"type": "duplicate_label", "detail": "previous draft"}]
            selected = await invoke("extract")
            assert not gateway.gaps
            assert selected["acceptance"]["missing_fields"] == len(pending["relations"])
            assert selected["acceptance"]["reviewed_fields"] == 1
            assert selected["acceptance"]["next_query"] == {"confirmation_requirements": {"pending_only": True}}
            all_rows = await invoke("confirmation_requirements")
            assert all_rows["relations"][0]["needs_confirmation"] is False

    asyncio.run(run())


@pytest.mark.parametrize("grouped", [False, True])
def test_pi_proposal_preserves_evidence_backed_unresolved_candidates(tmp_path, grouped):
    from pv_topology.contracts import ISSUE_CANDIDATE_FIELDS
    from pv_topology.workflow.issues import issue_group
    from test_unresolved_candidates import CANDIDATES, _decision

    wiring_pdf(tmp_path / "book.pdf")

    async def run():
        async with client_for(tmp_path) as client:
            settings = AgentSettings(_env_file=None, otel_enabled=False)
            gateway = Gateway(tmp_path, client, settings, 1, lambda *_: None)
            await gateway.bind("book.pdf", {})
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            await _call(gateway, "lead", "extract", {"config": wiring_config()})
            original = gateway.store.read_artifact(gateway.task, "issues")
            changes = [_decision(row, ref, CANDIDATES[row["type"]]) for row in original["issues"]]
            if grouped:
                for change, issue in zip(changes, original["issues"]):
                    change.pop("issue_id")
                    change.update(type="unresolved_group", group=issue_group(issue))
            result = await propose_candidate(gateway, {"corrections": changes})
            assert result["status"] == "completed_with_unresolved"
            assert gateway.store.read_artifact(gateway.task, "issues") == original
            for bad in (dict(checked_refs=[]), dict(checked_refs=[dict(ref, unit_id="P2")]), dict(reason=" ")):
                with pytest.raises(ValueError):
                    await propose_candidate(gateway, {"corrections": [dict(changes[0], **bad)]})
            await _call(gateway, "lead", "commit_candidate", {"candidate_id": result["candidate_id"]})
            saved = gateway.store.read_artifact(gateway.task, "issues")
            assert saved["open"] == 0 and saved["unresolved"] == len(changes)
            for issue in saved["issues"]:
                assert issue["checked_refs"] == [ref]
                assert issue["resolution"] == "checked original drawing"
                assert issue[ISSUE_CANDIDATE_FIELDS[issue["type"]]] == CANDIDATES[issue["type"]]

    asyncio.run(run())


def test_mixed_wiring_requires_explicit_coverage_and_replays_both_regions(tmp_path):
    from test_incremental_cache import _two_region_pdf, _config
    from pv_agent.delivery import inspect_delivery

    _two_region_pdf(tmp_path / "book.pdf")

    async def run():
        settings = AgentSettings(_env_file=None, otel_enabled=False)
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, settings, 2, lambda *_: None)
            await gateway.bind("book.pdf", {})
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            regions = [dict(region_id=name, role="wiring", bounds=[0, offset, 140, offset+90], parameters=name+"_p")
                       for name, offset in (("north", 0), ("south", 90))]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": dict(WIRING, regions=regions)}})
            await _call(gateway, "lead", "extract", {"config": _config()})
            row = dict(string_id="Q1-01", group_id="Q1", label=0, modules=[0, 1], path=[2])
            north = dict(source_ref=ref, basis="cable through both panels", strings=[row])
            for bad in [{"north": north}, {"north": north, "typo": "automatic"},
                        {"north": north, "south": north}]:
                with pytest.raises(ValueError):
                    await propose_candidate(gateway, {"wiring_observations": bad})
            proposal = {"wiring_observations": {"north": north, "south": "automatic"}}
            result = await propose_candidate(gateway, proposal)
            cid = result["candidate_id"]
            await _call(gateway, "lead", "commit_candidate", {"candidate_id": cid})
            topology = gateway.store.read_artifact(gateway.task, "topology")
            assert {s["string_id"] for s in topology["strings"]} == {"Q1-01", "Q1-02"}
            fixes = [dict(_electrical(row["route_id"], ref, f"MPPT{i}", f"PV{i}"),
                          region_id=row["source_ref"]["region_id"], inverter_id="Q1")
                     for i, row in enumerate(topology["strings"], 1)]
            corrected = await propose_candidate(gateway, {"corrections": fixes})
            cid = corrected["candidate_id"]
            await _call(gateway, "lead", "commit_candidate", {"candidate_id": cid})
            root = gateway.store.task_directory(gateway.task)
            for name in ("north", "south"):
                data = json.loads((root / "regions" / name / "extraction.json").read_bytes())
                assert ("observation_digest" in data) == (name == "north")
            review = inspect_delivery(gateway.store, gateway.task, 2, "mixed", {"candidate": cid},
                                      use_verified_cache=False)
            assert review.delivery, review.problems
            assert len(review.delivery.snapshot.topology["modules"]) == 4

    asyncio.run(run())


def test_one_original_label_cannot_identify_two_wires(tmp_path):
    from pv_topology.extract.observations import observed_wiring
    from test_incremental_cache import _two_region_pdf

    drawing = tmp_path / "book.pdf"
    _two_region_pdf(drawing)
    region = dict(mode="pdf", page=1, region_id="all", bounds=None)
    observation = dict(source_ref=dict(bbox=[0, 0, 140, 180]), basis="nearest label",
                       strings=[dict(string_id="Q1-01", label=0, modules=[i, i+1], path=[i+2]) for i in (0, 4)])
    with pytest.raises(ValueError, match="reused original label"):
        observed_wiring(drawing, region, observation)


def test_pi_accepts_only_viewed_electrical_refs_in_wiring_and_corrections(tmp_path):
    wiring_pdf(tmp_path / "book.pdf")

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None, otel_enabled=False), 1, lambda *_: None)
            await gateway.bind("book.pdf", {})
            refs = []
            for args in ({}, {"bbox": [10, 10, 60, 60]}):
                view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1", **args})
                refs.append(json.loads(view[0]["text"])["source_ref"])
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            electrical = dict(inverter_id="Q1", mppt="MPPT1", terminal="PV1", source_refs=refs,
                              status="inferred", basis="detail and plan")
            row = dict(string_id="Q1-01", label=0, modules=[0, 1], path=[2], electrical=electrical)
            region = dict(source_ref=refs[0], basis="original wiring", strings=[row])
            proposal = {"wiring_observations": {"P1-R1": region}}
            result = await propose_candidate(gateway, proposal)
            labels = await _call(gateway, "lead", "read_candidate",
                                 {"candidate_id": result["candidate_id"], "section": "labels"})
            label, = labels["records"]
            assert all(ref in label["source_refs"] for ref in refs)
            await _call(gateway, "lead", "commit_candidate", {"candidate_id": result["candidate_id"]})
            change = dict(electrical, type="electrical", region_id="P1-R1", route_id=label["route_id"])
            assert (await propose_candidate(gateway, {"corrections": [change]}))["candidate_id"]
            for bad in ([], [refs[0], dict(refs[1], unit_id="P99")]):
                electrical["source_refs"] = bad
                with pytest.raises(ValueError):
                    await propose_candidate(gateway, proposal)

    asyncio.run(run())


@pytest.mark.parametrize("branch", ["investigation", "correction", "defer"])
def test_pi_can_investigate_and_revise_an_isolated_candidate(tmp_path, branch):
    from pv_agent.delivery import inspect_delivery
    from test_unresolved_candidates import _decision

    wiring_pdf(tmp_path / "book.pdf")

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None, otel_enabled=False), 1, lambda *_: None)
            await gateway.bind("book.pdf", {})
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            row = dict(string_id="Q1-01", label=0, modules=[0, 1], path=[2])
            obs = dict(source_ref=ref, basis="original wiring", strings=[row])
            result = await propose_candidate(gateway, {"wiring_observations": {"P1-R1": obs}})
            assert result["status"] == "needs_correction"
            base = result["candidate_id"]
            groups = result["issue_groups"]
            assert "read_artifact" not in json.dumps(groups)
            assert base in groups["read_all"] and "read_candidate" in groups["read_all"]
            directory = gateway.store.task_directory(gateway.task)
            trials = list((directory / "trials").iterdir())
            original = (directory / "candidates" / base / "validated.json").read_bytes()
            issues = json.loads(original)["issues"]["issues"]
            ledger = gateway.store.read_artifact(gateway.task, "units")
            if branch in ("investigation", "correction"):
                data = await _call(gateway, "lead", "read_candidate",
                                   dict(candidate_id=base, section="investigation", limit=1))
                assert data["total"] == len(issues) and data["next_offset"] == 1
                record, = data["records"]
                assert record["issue_id"] in {issue["issue_id"] for issue in issues}
                assert record["group"] in {entry["group"] for entry in groups["groups"]}
                assert record["string_id"] == "Q1-01" and record["can_defer"]
                assert gateway.store.read_artifact(gateway.task, "units") == ledger
                crop = record["views"][0]
                assert crop["unit_id"] == "P1" and crop["bbox"] != ref["bbox"]
                image = await _call(gateway, "lead", "view_unit", crop)
                assert image[1]["type"] == "image_url"
                assert not json.loads(image[0]["text"])["overlay"]
                if branch == "investigation":
                    proposal = dict(base_candidate_id=base, corrections=[
                        dict(type="unresolved_group", group=record["group"], reason="checked original", checked_refs=[ref])
                    ])
                    partial = await propose_candidate(gateway, proposal)
                    remaining = await _call(gateway, "lead", "read_candidate",
                                            dict(candidate_id=partial["candidate_id"], section="investigation"))
                    assert remaining["total"] == len(issues) - 1
                    assert all(item["group"] != record["group"] for item in remaining["records"])
                    followup = await propose_candidate(gateway, dict(
                        base_candidate_id=partial["candidate_id"],
                        corrections=[_decision(item, ref) for item in remaining["records"]]))
                    assert followup["unresolved_issues"] == len(issues) and not followup["open_issues"]
                    assert list((directory / "trials").iterdir()) == trials
                    return
                ledger = gateway.store.read_artifact(gateway.task, "units")
                change = _electrical(record["route_id"], ref, "MPPT1", "PV1")
                change["source_refs"] = [change.pop("source_ref"), json.loads(image[0]["text"])["source_ref"]]
                changes = [change]
                expected = "completed"
            else:
                changes = [_decision(i, ref) for i in issues]
                expected = "completed_with_unresolved"
            revised = await propose_candidate(gateway, dict(base_candidate_id=base, corrections=changes))
            assert revised["status"] == expected
            assert revised["base_candidate_id"] == base
            listed = await _call(gateway, "lead", "list_candidates", {})
            entries = {entry["candidate_id"]: entry for entry in listed["candidates"]}
            assert entries[revised["candidate_id"]]["base_candidate_id"] == base
            assert not entries[base].get("base_candidate_id")
            assert not revised["open_issues"]
            assert revised["unresolved_issues"] == (len(issues) if branch == "defer" else 0)
            diff = await _call(gateway, "lead", "diff_candidates", dict(candidate_a=base,
                                                                         candidate_b=revised["candidate_id"]))
            assert not diff["inputs"]["changed_regions"] and not diff["inputs"]["evidence_changed"]
            assert list((directory / "trials").iterdir()) == trials
            assert original == (directory / "candidates" / base / "validated.json").read_bytes()
            assert not gateway.receipt.exists() and gateway.delivery is None
            assert not (directory / "result" / "topology.json").exists()
            assert gateway.store.read_artifact(gateway.task, "units") == ledger
            if branch == "defer":
                args = dict(base_candidate_id=base, config={"corrections": changes})
                denied = await gateway.invoke("analyst", "merge_regions", args, set())
                assert "outside assigned scope" in denied["error"]
                mixed = await gateway.invoke("lead", "merge_regions", dict(args, selections={}), gateway.units)
                assert "Omit selections" in mixed["error"]
                for bad in [dict(changes[0], issue_id="stale"),
                            dict(changes[0], checked_refs=[dict(ref, bbox=[1, 1, 2, 2])])]:
                    with pytest.raises(ValueError):
                        await propose_candidate(gateway, dict(base_candidate_id=base, corrections=[bad]))
            await _call(gateway, "lead", "commit_candidate", {"candidate_id": revised["candidate_id"]})
            assert gateway.store.read_artifact(gateway.task, "result")["status"] == expected
            review = inspect_delivery(gateway.store, gateway.task, 1, "revised", {"candidate": revised["candidate_id"]},
                                      use_verified_cache=False)
            assert review.delivery, review.problems
            with pytest.raises(ValueError, match="Stale"):
                await propose_candidate(gateway, dict(base_candidate_id=base, corrections=changes))

    asyncio.run(run())


def test_pi_compares_replayed_hypotheses_without_selecting_a_winner(tmp_path, monkeypatch):
    from pv_agent import pi_booklet
    from pv_agent.delivery import inspect_delivery
    from test_unresolved_candidates import _decision

    drawing = tmp_path / "book.pdf"
    wiring_pdf(drawing)
    replay = AsyncMock()
    monkeypatch.setattr(pi_booklet, "replay_scripts", replay)

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None, otel_enabled=False), 1, lambda *_: None)
            await gateway.bind(drawing.name, {})
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": WIRING}})
            row = dict(string_id="Q1-01", label=0, modules=[0, 1], path=[2])
            obs = dict(source_ref=ref, basis="original wiring", strings=[row])
            base = (await propose_candidate(gateway, {"wiring_observations": {"P1-R1": obs}}))["candidate_id"]
            questions = await _call(gateway, "lead", "read_candidate", dict(candidate_id=base, section="investigation"))
            issues = questions["records"]
            ids = sorted(i["issue_id"] for i in issues)
            route = issues[0]["route_id"]
            first = _electrical(route, ref, "MPPT1", "PV1")
            proposal = dict(base_candidate_id=base, hypotheses={
                "as printed": dict(corrections=[first]),
                "unseen": dict(corrections=[dict(first, source_ref=dict(ref, unit_id="P99"))]),
                "swapped": dict(corrections=[dict(first, mppt="MPPT2", terminal="PV2")]),
                "inferred": dict(corrections=[dict(first, status="inferred")]),
                "indeterminate": dict(corrections=[_decision(i, ref) for i in issues]),
                "different base": dict(base_candidate_id="other", corrections=[first]),
                "broken path": dict(wiring_observations={"P1-R1": dict(obs, strings=[dict(row, path=[9999])])}),
            })
            budget = Mock()
            tools = pi_booklet.BookletTools(gateway, budget, [], drawing, tmp_path / "pi", None)
            sandbox = AsyncMock()
            raw = json.dumps(proposal).encode()
            sandbox.read.side_effect = [raw, b"script"]
            sandbox.snapshot.return_value = b"scripts"
            response = await tools.invoke("propose_candidate", {}, sandbox)
            assert "error" not in response, response
            report = json.loads(response["content"][0]["text"])
            assert report["base_candidate_id"] == base
            branches = report["hypotheses"]
            assert "view_unit" in branches["unseen"]["error"] and "candidate_id" not in branches["unseen"]
            assert "error" in branches["different base"] and "error" in branches["broken path"]
            a, b = branches["as printed"], branches["swapped"]
            assert a["status"] == b["status"] == "completed"
            assert a["candidate_id"] != b["candidate_id"]
            assert a["issue_changes"]["absent"] == ids
            assert not a["issue_changes"]["deferred"] and not a["issue_changes"]["introduced"]
            inferred = branches["inferred"]
            assert inferred["issue_changes"]["introduced"] and inferred["issue_changes"]["absent"] == ids
            assert sum(inferred["open_by_group"].values()) == inferred["open_issues"] > 0
            assert branches["indeterminate"]["issue_changes"]["deferred"] == ids
            assert not branches["indeterminate"]["issue_changes"]["absent"]
            undo = await _call(gateway, "lead", "diff_candidates", dict(
                candidate_a=branches["indeterminate"]["candidate_id"], candidate_b=base))
            assert undo["issue_changes"]["reopened"] == ids
            assert a["changed_records"]["connections"] == 1 and not a["changed_records"]["modules"]
            assert not a["changed_regions"] and not b["changed_regions"]
            replay.assert_awaited_once()
            assert replay.await_args.args[6] == raw
            assert budget.reserve_tool_call.call_count == len(branches) - 1
            folder = tmp_path / "pi" / "proposals" / report["experiment_id"]
            assert (folder / "candidate.json").read_bytes() == raw
            assert json.loads((folder / "comparison.json").read_bytes()) == report
            directory = gateway.store.task_directory(gateway.task)
            assert len(list((directory / "trials").iterdir())) == 2
            listed = await _call(gateway, "lead", "list_candidates", {})
            assert len(listed["valid_candidate_ids"]) == 3
            assert not listed["selection"] and not gateway.receipt.exists()
            assert not (directory / "result" / "topology.json").exists()
            delta = await _call(gateway, "lead", "diff_candidates",
                                dict(candidate_a=a["candidate_id"], candidate_b=b["candidate_id"]))
            assert "mppt" in delta["connections"]["changed"][0]["fields"]
            await _call(gateway, "lead", "commit_candidate", dict(candidate_id=a["candidate_id"],
                        rationale="MPPT1 and PV1 printed on the plan", evidence_refs=[ref]))
            review = inspect_delivery(gateway.store, gateway.task, 1, "compared", {"candidate": a["candidate_id"]},
                                      use_verified_cache=False)
            assert review.delivery, review.problems

    asyncio.run(run())


def test_pi_remeasures_only_replaced_wiring_and_matches_full_recompute(tmp_path):
    from test_incremental_cache import _two_region_pdf, _config

    _two_region_pdf(tmp_path / "book.pdf")

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None, otel_enabled=False), 2, lambda *_: None)
            await gateway.bind("book.pdf", {})
            view = await _call(gateway, "lead", "view_unit", {"unit_id": "P1"})
            ref = json.loads(view[0]["text"])["source_ref"]
            regions = [dict(region_id=name, role="wiring", bounds=[0, offset, 140, offset+90], parameters=name+"_p")
                       for name, offset in (("north", 0), ("south", 90))]
            await _call(gateway, "lead", "classify_units", {"units": {"P1": dict(WIRING, regions=regions)}})
            await _call(gateway, "lead", "extract", {"config": _config()})
            before = gateway.store.read_artifact(gateway.task, "topology")

            def wiring(number, start):
                electrical = dict(inverter_id="Q1", mppt=f"MPPT{number}", terminal=f"PV{number}",
                                  basis="printed labels", source_ref=ref)
                row = dict(string_id=f"Q1-0{number}", group_id="Q1", label=number - 1,
                           modules=[start, start+1], path=[start+2], electrical=electrical)
                return dict(source_ref=ref, basis="cable crosses panels", strings=[row])

            north, south = wiring(1, 0), wiring(2, 4)
            parent = await propose_candidate(gateway, {"wiring_observations": {"north": north, "south": "automatic"}})
            base = parent["candidate_id"]
            root = gateway.store.task_directory(gateway.task)
            original = (root / "candidates" / base / "validated.json").read_bytes()
            prior = set((root / "trials").iterdir())
            revised = await propose_candidate(gateway, dict(base_candidate_id=base, wiring_observations={"south": south}))
            assert revised["status"] == "completed", revised
            trial, = set((root / "trials").iterdir()) - prior
            assert list(json.loads((trial / "digests.json").read_bytes())) == ["south"]
            delta = await _call(gateway, "lead", "diff_candidates",
                                dict(candidate_a=base, candidate_b=revised["candidate_id"]))
            assert [r["region_id"] for r in delta["inputs"]["changed_regions"]] == ["south"]
            full = await propose_candidate(gateway, {"wiring_observations": {"north": north, "south": south}})
            diff = await _call(gateway, "lead", "diff_candidates",
                               dict(candidate_a=revised["candidate_id"], candidate_b=full["candidate_id"]))
            for section in ("strings", "modules", "connections", "devices", "device_relations", "issues"):
                assert not any(diff[section].values()), section
            reset = await propose_candidate(gateway, dict(base_candidate_id=revised["candidate_id"],
                                                         wiring_observations={"south": "automatic"}))
            restored = await _call(gateway, "lead", "diff_candidates",
                                   dict(candidate_a=base, candidate_b=reset["candidate_id"]))
            assert not any(restored["connections"].values())
            assert original == (root / "candidates" / base / "validated.json").read_bytes()
            assert before == gateway.store.read_artifact(gateway.task, "topology")
            for bad in ({"typo": south}, {}, {"south": dict(south, source_ref=dict(ref, unit_id="P9"))}):
                with pytest.raises(ValueError):
                    await propose_candidate(gateway, dict(base_candidate_id=base, wiring_observations=bad))
            await _call(gateway, "lead", "commit_candidate",
                        dict(candidate_id=revised["candidate_id"], rationale="original cables", evidence_refs=[ref]))
            assert gateway.store.read_artifact(gateway.task, "result")["status"] == "completed"

    asyncio.run(run())


def test_pi_diagnoses_pdf_facts_without_creating_candidate(tmp_path):
    from pv_agent.pi_booklet import BookletTools
    from test_drawing_facts import read_drawing

    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    gateway = Mock(delivery=None, settings=AgentSettings(_env_file=None))
    gateway.available.return_value = []
    tools = BookletTools(gateway, Mock(), [], path, tmp_path, None)
    assert "drawing_facts" in {schema["name"] for schema in tools.schemas}
    sandbox = AsyncMock()

    def request(action, **kwargs):
        result = asyncio.run(tools.invoke("drawing_facts", dict(action=action, **kwargs), sandbox))
        return json.loads(result["content"][0]["text"])

    inventory = request("inventory")
    assert inventory["units"][0]["unit_id"] == "U1"
    assert "relations" in request("schema")["required"]
    doc = read_drawing(path, inventory["inventory_id"])
    sandbox.read.return_value = json.dumps(doc).encode()
    assert not request("validate", scope="R1")["issues"]
    assert "MISSING_STRING_CONNECTIONS" in {i["code"] for i in request("validate")["issues"]}
    sandbox.read.assert_called_with("facts.json")
    assert not gateway.delivery and list(tmp_path.iterdir()) == [path]


def test_engine_workflow_tools_stay_deferred_until_run_engine(tmp_path):
    from langchain_core.tools import StructuredTool
    from pv_agent import runtime
    from pv_agent.pi_booklet import BookletTools

    async def stub():
        return {}

    def tool(name):
        return StructuredTool.from_function(coroutine=stub, name=name, description=name)

    gateway = Mock()
    gateway.available.return_value = [tool("view_unit"), tool("extract")]
    path = tmp_path / "book.pdf"
    deferred = BookletTools(gateway, Mock(), [tool("run_engine"), tool("request_delivery")],
                            path, tmp_path, None)
    schemas = {schema["name"]: schema for schema in deferred.schemas}
    for name in ("view_unit", "drawing_facts", "delegate_investigation", "run_engine"):
        assert name in deferred.default_active_tools, name
        assert schemas[name].get("defaultActive", True) is not False
    for name in ("request_delivery", "confirm_booklet", "confirmation_requirements", "confirm_from_file", "review_batches"):
        assert name not in schemas and name not in deferred.default_active_tools and name not in deferred.deferred_tools
    for name in ("extract", "propose_candidate"):
        assert name in deferred.deferred_tools, name
        assert schemas[name]["defaultActive"] is False

    active = BookletTools(gateway, Mock(), [tool("run_engine")], path, tmp_path, None, engine_active=True)
    assert active.deferred_tools == ()
    assert {"view_unit", "extract", "run_engine", "drawing_facts"} <= set(active.default_active_tools)
    assert "record_string_count" not in runtime.LEAD_PROMPT
    assert "confirmation_requirements" not in runtime.LEAD_PROMPT
    assert "record_string_count" in runtime.ENGINE_GUIDANCE


def test_pi_compares_workspace_facts_without_trusting_reports(tmp_path):
    from pv_agent.pi_booklet import BookletTools
    from test_drawing_facts import read_drawing

    path = tmp_path / "book.pdf"
    wiring_pdf(path)
    gateway = Mock(delivery=None, settings=AgentSettings(_env_file=None))
    gateway.available.return_value = []
    tools = BookletTools(gateway, Mock(), [], path, tmp_path, None)
    sandbox = AsyncMock()

    def request(**kwargs):
        return asyncio.run(tools.invoke("drawing_facts", dict(action="validate", scope="R1", **kwargs), sandbox))

    for previous in ("../old.json", "/inputs/parent.json", "temp.py"):
        assert "error" in request(previous=previous)
    sandbox.read.assert_not_awaited()
    doc = read_drawing(path, tools._inventory.inventory_id)
    files = {"facts.json": json.dumps(doc).encode()}
    doc["relations"][0]["edges"] = []
    files["trial/old.json"] = json.dumps(doc).encode()
    sandbox.read.side_effect = files.__getitem__
    result = json.loads(request(previous="trial/old.json")["content"][0]["text"])
    assert len(result["delta"]["absent"]) == 1
    assert result["issues"] == [] and "station_coverage" in result["not_checked"]
    files["trial/old.json"] = json.dumps(result).encode()
    assert json.loads(request(previous="trial/old.json")["content"][0]["text"])["delta"]["unavailable"]
    assert not gateway.delivery and list(tmp_path.iterdir()) == [path]
