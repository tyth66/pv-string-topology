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


@pytest.mark.parametrize("count,answer", [(4, '{"1":"接线图两串","2":"接入表两行"}'), (3, None), (4, '{}')])
def test_prepare_creates_one_verified_draft_without_overwriting_or_accepting_it(tmp_path, monkeypatch, count, answer):
    from pv_agent import page_review
    from pv_agent.pi_booklet import BookletTools
    from pv_agent.runtime import _booklet_tools
    from test_agent_automatic_delivery import booklet

    path = tmp_path / "book.pdf"
    booklet(path, count=count)
    reviewer = AsyncMock(return_value=answer)
    monkeypatch.setattr(page_review, "review_originals", reviewer)

    async def run():
        async with client_for(tmp_path) as client:
            gateway = Gateway(tmp_path, client, AgentSettings(_env_file=None), None, lambda *_: None)
            await gateway.bind(path.name, {}, inventory_only=True)
            budget = Mock()
            budget.after_tool_call.return_value = []
            tools = BookletTools(gateway, budget, _booklet_tools(gateway, budget, None),
                                 path, tmp_path, None, fact_root=tmp_path / "facts")
            sandbox = AsyncMock()
            sandbox.operation.side_effect = [{"error": "missing"}, {}, {}]
            sandbox.export.return_value = "/workspace/report.json"
            bad = await tools.invoke("drawing_facts", {"action": "prepare", "scope": "U1"}, sandbox)
            assert "error" in bad
            sandbox.operation.assert_not_called()
            response = await tools.invoke("drawing_facts", {"action": "prepare"}, sandbox)
            result = json.loads(response["content"][0]["text"])
            assert result["draft"]["summary"]["strings"] == 2
            assert result["draft"]["file"] == "facts.json"
            assert result["validation_file"] == sandbox.export.return_value
            if answer is None:
                assert result["summary"]["blocking"] > 0 and result["source_coverage"]["missing_units"] == 2
                reviewer.assert_not_called()
            elif answer == '{}':
                assert result["survey_error"] and result["source_coverage"]["missing_units"] == 2
                assert "coverage_id" not in result["source_coverage"]
            else:
                assert result["source_coverage"]["complete"] and result["source_coverage"]["coverage_id"]
                assert [n["observation"] for n in result["observations"]] == ["接线图两串", "接入表两行"]
                assert list(result["source_counts"].values()) == [
                    {"routes": 2, "members": 8}, {"access_rows": 2, "declared_modules": 8}]
                assert len(reviewer.await_args.kwargs["images"]) == 2
            assert "submission" not in result and gateway.delivery is None
            write = sandbox.operation.await_args_list[1].args[0]
            assert write["op"] == "write" and write["path"] == "facts.json" and write["exclusive"]
            sandbox.read.return_value = write["content"].encode()
            separate = await tools.invoke("drawing_facts", {"action": "validate"}, sandbox)
            assert result["facts_digest"] == json.loads(separate["content"][0]["text"])["facts_digest"]
            assert "error" in await tools.invoke("drawing_facts", {"action": "prepare"}, sandbox)
            assert sandbox.operation.await_count == 3
            assert not (tmp_path / "accepted.json").exists()
            approve = dict(action="approve", basis="已核对两页原图，两串各四块，接入表两行。")
            assert "error" in await tools.invoke("drawing_facts", dict(approve, replay_id="engine"), sandbox)
            if not result["source_coverage"]["complete"]:
                assert "error" in await tools.invoke("drawing_facts", approve, sandbox)
                assert gateway.delivery is None
                return
            sandbox.read.return_value = b"{}"
            changed = await tools.invoke("drawing_facts", approve, sandbox)
            assert "accepted" not in str(changed) and gateway.delivery is None
            sandbox.read.return_value = write["content"].encode()
            approved = await tools.invoke("drawing_facts", approve, sandbox)
            assert json.loads(approved["content"][0]["text"])["accepted"] == gateway.delivery.version

    asyncio.run(run())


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
            assert "coverage_id" not in details[0]
            assert details[1]["coverage_id"]
            more = await view(unit_id="P1", bbox=[100, 100, 300, 300], scale=2)
            assert more["coverage_id"] != details[1]["coverage_id"]
            coverage = await tools.invoke("drawing_facts", {"action": "coverage"}, None)
            assert more["coverage_id"] == json.loads(coverage["content"][0]["text"])["coverage_id"]
            ledger = gateway.store.read_artifact(gateway.task, "units")
            assert not _nonoverlay_view_matches(ledger, overview["source_ref"])
            refs = [row["source_ref"] for row in details]
            assert all(_nonoverlay_view_matches(ledger, ref) for ref in refs)
            assert _covered(refs, overview["source_ref"])
            assert not _covered(refs[:1], overview["source_ref"])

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
    from pv_agent.pi_sandbox import MAX_FACT_FILE
    sandbox.read.assert_called_with("facts.json", limit=MAX_FACT_FILE)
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
    deferred = BookletTools(gateway, Mock(), [tool("run_engine")],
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
    sandbox.read.side_effect = lambda path, *, limit: files[path]
    result = json.loads(request(previous="trial/old.json")["content"][0]["text"])
    assert len(result["delta"]["absent"]) == 1
    assert result["issues"] == [] and "station_coverage" in result["not_checked"]
    files["trial/old.json"] = json.dumps(result).encode()
    assert json.loads(request(previous="trial/old.json")["content"][0]["text"])["delta"]["unavailable"]
    assert not gateway.delivery and list(tmp_path.iterdir()) == [path]
