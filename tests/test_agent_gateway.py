import asyncio
from datetime import timedelta
import json
import sys
from types import SimpleNamespace

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("jsonschema")
pytest.importorskip("langchain_core")
pytest.importorskip("opentelemetry")
pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")
pytest.importorskip("mcp")
pymupdf = pytest.importorskip("pymupdf")
SecretStr = pytest.importorskip("pydantic").SecretStr

from pv_agent.gateway import Gateway, WorkspacePersistenceError, client_for
from pv_agent.settings import AgentSettings
import pv_agent.sandbox as sandbox_module
from pv_topology.extract.region_extraction import fingerprint
import pv_topology.interfaces.mcp_server as mcp_server


def _draw_wiring_page(page, label):
    for x in (32, 60):
        page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
    page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
    page.insert_text((34, 41), label, fontsize=8)


def _wiring_pdf(path, labels=("Q1-01(2)",)):
    with pymupdf.open() as document:
        for label in labels:
            page = document.new_page(width=140, height=90)
            _draw_wiring_page(page, label)
        document.save(path)


def _pdf_config(pages=(1,)):
    return {
        "mode": "pdf",
        "scope": {"regions": [{"pages": list(pages), "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "native_text", "id_pattern": r"(Q\d+-\d+)\((\d+)\)",
                      "match_distance_pt": 12, "match_margin_pt": 2},
        }},
    }


def _settings(**kwargs):
    return AgentSettings(_env_file=None, **kwargs)


def test_fastmcp_gateway_config_role_isolation_and_audit(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))

    async def exercise():
        events = []
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None,
                          lambda status, data: events.append((status, data)))
        async with gateway.client:
            with pytest.raises(ValueError, match="task directory"):
                await gateway.bind("../book.pdf", {})
            booklet = await gateway.bind("book.pdf", {})
            assert booklet["task_id"] == gateway.task
            assert gateway.units == {"P1", "P2"}
            assert (await gateway.bind("book.pdf", {}))["task_id"] == gateway.task

            lead = {tool.name: tool for tool in gateway.available("lead")}
            reviewer = {tool.name: tool for tool in gateway.available("reviewer", {"P1"})}
            analyst = {tool.name: tool for tool in gateway.available("analyst", {"P1"})}
            assert len(lead) == 16
            assert set(reviewer) == {"view_unit", "query_primitives", "calibrate_region"}
            assert set(analyst) == {
                "view_unit", "query_primitives", "calibrate_region", "plan_regions", "trial_regions",
                "read_trial", "trial_glyphs", "merge_regions", "match_access", "compile_topology",
                "validate_topology", "read_candidate",
            }
            assert "read_artifact" not in analyst and "extract" not in reviewer

            extract = lead["extract"]
            schema = extract.args_schema
            assert "extraction_config" in schema["properties"]
            assert "config" not in schema["properties"]
            assert "task_id" not in schema["properties"]
            assert schema["additionalProperties"] is False
            assert "extraction_config" in extract.description

            view = await reviewer["view_unit"].ainvoke({"unit_id": "P1"})
            assert [block["type"] for block in view] == ["text", "image_url"]
            assert view[1]["image_url"]["url"].startswith("data:image/png;base64,")
            view_meta = json.loads(view[0]["text"])
            assert view_meta["source_ref"]["unit_id"] == "P1"

            primitives = await reviewer["query_primitives"].ainvoke({"unit_id": "P1", "kind": "text"})
            assert isinstance(primitives, str)
            assert json.loads(primitives)["records"][0]["text"] == "Q1-01(2)"

            denied_overlay = await reviewer["view_unit"].ainvoke({"unit_id": "P1", "overlay": True})
            denied_unit = await reviewer["view_unit"].ainvoke({"unit_id": "P2"})
            assert "error" in denied_overlay and "error" in denied_unit
            assert "error" in await gateway.invoke(
                "reviewer", "read_artifact", {"role": "topology"}, {"P1"})
            assert "error" in await gateway.invoke(
                "reviewer", "extract", {}, {"P1"})
            assert "error" in await gateway.invoke(
                "reviewer", "view_unit", {"task_id": "0" * 32, "unit_id": "P1"}, {"P1"})

            await gateway.invoke("lead", "view_unit", {"unit_id": "P2"}, gateway.units)
            classified = json.loads(await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible modules and cable"},
                "P2": {"decision": "ignore", "roles": [], "reason": "blank page"},
            }}, gateway.units))
            assert classified["classified"] == 2

            extracted = await extract.ainvoke({"extraction_config": {
                "declared_totals": {"module_count": 99, "source_ref": view_meta["source_ref"]},
            }})
            assert isinstance(extracted, str)
            result = json.loads(extracted)
            assert result["region_results"]["P1-R1"]["modules"] == 2
            assert result["module_check"]["design"] == 99
            assert result["module_check"]["consistent"] is False
            assert (tmp_path / "selection.json").is_file()

            actions = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
            assert any(item["role"] == "reviewer" and item["tool"] == "extract" and item.get("error")
                       for item in actions)
            assert any(item["role"] == "reviewer" and item["tool"] == "view_unit" and "args" in item
                       for item in actions)
            assert any(status == "running" for status, _ in events)

    asyncio.run(exercise())


def test_write_tools_persist_files_revision_and_selection_before_progress(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    config = _pdf_config((1,))
    revision_path = tmp_path / "workspace_revision.json"
    revision_path.write_text(json.dumps({"revision": 7}), encoding="utf-8")

    async def exercise():
        events = []
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)

        def progress(status, data):
            revision = data.get("workspace_revision")
            if revision is None:
                return
            task_dir = tmp_path / "runs" / gateway.task
            units = json.loads((task_dir / "units.json").read_text(encoding="utf-8"))
            selection = tmp_path / "selection.json"
            events.append({
                "status": status,
                "revision": revision,
                "file_revision": json.loads(revision_path.read_text(encoding="utf-8"))["revision"],
                "views": len(units.get("views") or []),
                "decisions": len(units.get("decisions") or {}),
                "trials": len(list((task_dir / "trials").glob("*"))) if (task_dir / "trials").is_dir() else 0,
                "trial_digests": len(list((task_dir / "trials").glob("*/digests.json")))
                if (task_dir / "trials").is_dir() else 0,
                "candidates": len(list((task_dir / "candidates").glob("*")))
                if (task_dir / "candidates").is_dir() else 0,
                "candidate_inputs": len(list((task_dir / "candidates").glob("*/inputs.json")))
                if (task_dir / "candidates").is_dir() else 0,
                "selection": json.loads(selection.read_text(encoding="utf-8")) if selection.is_file() else None,
                "result": (task_dir / "result" / "result.json").is_file(),
            })

        gateway.progress = progress
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            await gateway.invoke("lead", "view_unit", {"unit_id": "P2"}, gateway.units)
            classified = json.loads(await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible wiring"},
                "P2": {"decision": "ignore", "roles": [], "reason": "blank page"},
            }}, gateway.units))
            assert classified["classified"] == 2
            plan = json.loads(await gateway.invoke(
                "lead", "plan_regions", {"config": config}, gateway.units))
            region_id = plan["regions"][0]["region_id"]
            trial = json.loads(await gateway.invoke("lead", "trial_regions", {
                "region_ids": [region_id], "config": config,
            }, gateway.units))
            candidate = json.loads(await gateway.invoke("lead", "merge_regions", {
                "selections": {region_id: trial["trial_id"]}, "config": config,
            }, gateway.units))
            extracted = json.loads(await gateway.invoke("lead", "extract", {
                "config": config,
            }, gateway.units))
            assert candidate["candidate_id"]
            assert extracted["region_results"][region_id]["status"] == "done"
            invalidated = json.loads(await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "changed after extract"},
            }}, gateway.units))
            assert invalidated["result_invalidated"] is True

        assert [event["revision"] for event in events] == [8, 9, 10, 11, 12, 13, 14]
        assert all(event["file_revision"] == event["revision"] for event in events)
        assert events[0]["views"] == 1
        assert events[1]["views"] == 2
        assert events[2]["decisions"] == 2
        assert events[3]["trials"] == 1
        assert events[3]["trial_digests"] == 1
        assert events[4]["candidates"] == 1
        assert events[4]["candidate_inputs"] == 1
        assert events[5]["selection"] == {"tool": "extract", "candidate": None}
        assert events[5]["result"] is True
        assert events[6]["selection"] is None
        assert events[6]["result"] is False
        assert json.loads(revision_path.read_text(encoding="utf-8")) == {"revision": 14}

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", [ValueError, OSError, TimeoutError])
def test_write_tool_persistence_failure_propagates_as_execution_failure(tmp_path, failure):
    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)

        def fail_progress(status, data):
            if "workspace_revision" in data:
                raise failure("snapshot store unavailable")

        gateway.progress = fail_progress
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            with pytest.raises(WorkspacePersistenceError) as caught:
                await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)

        assert isinstance(caught.value.__cause__, failure)
        assert not isinstance(caught.value, (ValueError, TypeError, TimeoutError, ConnectionError, OSError))
        assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {"revision": 1}

    asyncio.run(exercise())


def test_workspace_persistence_failure_aborts_agent_execution(tmp_path):
    pytest.importorskip("deepagents")
    pytest.importorskip("langchain_litellm")
    pytest.importorskip("langgraph")
    from langchain_core.language_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from pydantic import Field

    from pv_agent import runtime

    class ScriptedModel(BaseChatModel):
        responses: list[AIMessage]
        calls: list[int] = Field(default_factory=list)

        @property
        def _llm_type(self) -> str:
            return "pv-gateway-persistence-test"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            response = self.responses[len(self.calls)]
            self.calls.append(1)
            return ChatResult(generations=[ChatGeneration(message=response)])

    _wiring_pdf(tmp_path / "book.pdf")

    async def exercise():
        settings = _settings()
        gateway = Gateway(tmp_path, client_for(tmp_path), settings, None, lambda status, data: None)

        def fail_progress(status, data):
            if "workspace_revision" in data:
                raise OSError("task mirror unavailable")

        gateway.progress = fail_progress
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            model = ScriptedModel(responses=[
                AIMessage(content="", tool_calls=[{
                    "name": "view_unit", "args": {"unit_id": "P1"}, "id": "view-1", "type": "tool_call",
                }]),
                AIMessage(content="The tool error was swallowed and I continued"),
            ])
            agent = runtime.build_booklet_agent(tmp_path, gateway, settings, model=model, skill_files={})
            with pytest.raises(WorkspacePersistenceError) as caught:
                await agent.ainvoke(
                    {"messages": [HumanMessage(content="inspect the page")]},
                    config={"recursion_limit": 20},
                )

        assert isinstance(caught.value.__cause__, OSError)
        assert model.calls == [1]
        assert json.loads((tmp_path / "workspace_revision.json").read_text(encoding="utf-8")) == {"revision": 1}

    asyncio.run(exercise())


def test_analyst_scope_limits_trials_and_candidates(tmp_path):
    _wiring_pdf(tmp_path / "book.pdf", ("Q1-01(2)", "Q2-01(2)"))
    config = _pdf_config((1, 2))

    async def exercise():
        events = []
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None,
                          lambda status, data: events.append((status, data)))
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            for unit_id in ("P1", "P2"):
                await gateway.invoke("lead", "view_unit", {"unit_id": unit_id}, gateway.units)
            await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "wiring page one"},
                "P2": {"decision": "extract", "roles": ["wiring"], "reason": "wiring page two"},
            }}, gateway.units)

            plan = json.loads(await gateway.invoke(
                "analyst", "plan_regions", {"config": config}, {"P1"}))
            assert [region["region_id"] for region in plan["regions"]] == ["P1-R1"]
            assert plan["pending_units"] == []

            analyst = {tool.name: tool for tool in gateway.available("analyst", {"P1"})}
            raw_trial = await analyst["trial_regions"].ainvoke({
                "region_ids": ["P1-R1"], "extraction_config": config,
            })
            trial = json.loads(raw_trial)
            assert trial["region_results"]["P1-R1"]["modules"] == 2
            assert "error" in await gateway.invoke(
                "analyst", "trial_regions", {"region_ids": ["P2-R1"], "config": config}, {"P1"})

            lead_trial = json.loads(await gateway.invoke(
                "lead", "trial_regions", {"region_ids": ["P2-R1"], "config": config}, gateway.units))
            trial_id = trial["trial_id"]
            other_trial_id = lead_trial["trial_id"]
            readable = json.loads(await gateway.invoke("analyst", "read_trial", {
                "trial_id": trial_id, "region_id": "P1-R1", "section": "routes",
            }, {"P1"}))
            assert readable["total"] == 1
            assert "error" in await gateway.invoke("analyst", "read_trial", {
                "trial_id": other_trial_id, "region_id": "P2-R1", "section": "routes",
            }, {"P1"})

            selections = {"P1-R1": trial_id, "P2-R1": other_trial_id}
            assert "error" in await gateway.invoke(
                "analyst", "merge_regions", {"selections": selections, "config": config}, {"P1"})
            candidate = json.loads(await gateway.invoke(
                "lead", "merge_regions", {"selections": selections, "config": config}, gateway.units))
            candidate_id = candidate["candidate_id"]
            assert "error" in await gateway.invoke(
                "analyst", "read_candidate", {"candidate_id": candidate_id, "section": "routes"}, {"P1"})
            assert "error" in await gateway.invoke(
                "analyst", "compile_topology", {"candidate_id": candidate_id}, {"P1"})
            allowed = json.loads(await gateway.invoke(
                "analyst", "read_candidate", {"candidate_id": candidate_id, "section": "routes"},
                {"P1", "P2"}))
            assert allowed["section"] == "routes"
            assert "error" in await gateway.invoke(
                "analyst", "read_artifact", {"role": "result"}, {"P1", "P2"})

    asyncio.run(exercise())


def test_gateway_python_analysis_reads_only_allowed_artifacts(tmp_path, monkeypatch):
    _wiring_pdf(tmp_path / "book.pdf")
    captured = {}

    async def fake_analyze(root, settings, code, inputs):
        captured.update(root=root, settings=settings, code=code, inputs=inputs)
        return {
            "experiment": "experiment-1",
            "exit_code": 0,
            "inputs": "input-digest",
            "script": "script-digest",
            "stdout": "analysis result",
        }

    monkeypatch.setattr("pv_agent.gateway.analyze", fake_analyze)

    async def exercise():
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda status, data: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            await gateway.invoke("lead", "view_unit", {"unit_id": "P1"}, gateway.units)
            await gateway.invoke("lead", "classify_units", {"units": {
                "P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible modules and cable"},
            }}, gateway.units)
            await gateway.invoke("lead", "extract", {}, gateway.units)

            result = await gateway.run_python("print('analysis')", {"x": 1}, ["topology", "manifest"])
            assert result["exit_code"] == 0
            assert captured["root"] == tmp_path.resolve()
            assert captured["code"] == "print('analysis')"
            assert captured["inputs"]["data"] == {"x": 1}
            assert "strings" in captured["inputs"]["topology"]
            assert "routes" in captured["inputs"]["manifest"]

            denied = await gateway.run_python("print('escape')", {}, ["result"])
            assert "Unsupported artifact" in denied["error"]
            assert captured["code"] == "print('analysis')"

            actions = [json.loads(line) for line in (tmp_path / "actions.jsonl").read_text().splitlines()]
            python_audit = [item for item in actions if item["tool"] == "run_python"]
            assert python_audit[0]["inputs"] == "input-digest"
            assert python_audit[0]["script"] == "script-digest"
            assert "print('analysis')" not in (tmp_path / "actions.jsonl").read_text()

    asyncio.run(exercise())


def test_skill_doc_prefers_source_then_installed_share(tmp_path, monkeypatch):
    source = tmp_path / "source" / "SKILL.md"
    share = tmp_path / "prefix" / "share" / "pv-string-topology" / "SKILL.md"
    monkeypatch.setattr(mcp_server, "SKILL_DOC", source)
    monkeypatch.setattr(sys, "prefix", str(tmp_path / "prefix"))

    share.parent.mkdir(parents=True)
    share.write_text("installed skill", encoding="utf-8")
    assert mcp_server._skill_doc_path() == share

    source.parent.mkdir(parents=True)
    source.write_text("source skill", encoding="utf-8")
    assert mcp_server._skill_doc_path() == source

    source.unlink()
    share.unlink()
    with pytest.raises(ValueError, match="unavailable"):
        mcp_server._skill_doc_path()


def _install_fake_sandbox(monkeypatch, *, kill_error=None, run_error=None, exit_code=0):
    calls = {"events": [], "files": {}, "create": None, "command": None, "opts": None}

    class FakeFiles:
        async def write_file(self, path, content, mode=None):
            calls["events"].append(("write", path))
            calls["files"][path] = (content, mode)

    class FakeCommands:
        async def run(self, command, opts=None):
            calls["events"].append(("run", command))
            calls["command"] = command
            calls["opts"] = opts
            if run_error is not None:
                raise run_error
            return SimpleNamespace(
                exit_code=exit_code,
                logs=SimpleNamespace(stdout=[SimpleNamespace(text="ok\n")],
                                     stderr=[SimpleNamespace(text="warn\n")]),
                error=None,
            )

    class FakeSandbox:
        id = "sandbox-test"

        def __init__(self):
            self.files = FakeFiles()
            self.commands = FakeCommands()

        @classmethod
        async def create(cls, *args, **kwargs):
            calls["events"].append("create")
            calls["create"] = (args, kwargs)
            return cls()

        async def kill(self):
            calls["events"].append("kill")
            if kill_error is not None:
                raise kill_error

        async def close(self):
            calls["events"].append("close")

    monkeypatch.setattr(sandbox_module, "Sandbox", FakeSandbox)
    return calls


def test_sandbox_has_no_host_fallback_and_cleans_up_isolated_run(tmp_path, monkeypatch):
    class NoCreate:
        @classmethod
        async def create(cls, *args, **kwargs):
            raise AssertionError("Sandbox must not be created without a configured domain")

    monkeypatch.setattr(sandbox_module, "Sandbox", NoCreate)
    unavailable = asyncio.run(sandbox_module.analyze(
        tmp_path, _settings(), "print('no')", {"data": {"x": 1}}))
    assert "OpenSandbox is unavailable" in unavailable["error"]
    assert not (tmp_path / "experiments").exists()

    calls = _install_fake_sandbox(monkeypatch)
    settings = _settings(
        sandbox_domain="sandbox.invalid",
        sandbox_key=SecretStr("unit-test-sandbox-secret"),
        sandbox_image="python:3.12-slim",
        sandbox_timeout=12,
    )
    inputs = {"data": {"value": 3}}
    code = "print('analysis')"
    report = asyncio.run(sandbox_module.analyze(tmp_path, settings, code, inputs))

    assert report["exit_code"] == 0
    assert report["stdout"] == "ok\n"
    assert report["stderr"] == "warn\n"
    assert report["cleanup"] == {"killed": True, "closed": True}
    assert report["inputs"] == fingerprint(inputs)
    assert report["script"] == fingerprint(code)
    assert report["timeout_seconds"] == 12
    assert report["network"] == "deny"
    assert "unit-test-sandbox-secret" not in json.dumps(report)

    args, kwargs = calls["create"]
    assert args == ("python:3.12-slim",)
    assert kwargs["network_policy"].default_action == "deny"
    assert kwargs["resource"] == {"cpu": "1", "memory": "1Gi"}
    assert kwargs["timeout"] == timedelta(seconds=102)
    assert "volumes" not in kwargs and "env" not in kwargs
    assert calls["files"]["/tmp/input.json"][1] == 444
    assert calls["files"]["/tmp/analysis.py"][1] == 444
    assert calls["command"] == "python -I /tmp/analysis.py"
    assert calls["opts"].timeout == timedelta(seconds=12)
    assert calls["events"] == [
        "create", ("write", "/tmp/input.json"), ("write", "/tmp/analysis.py"),
        ("run", "python -I /tmp/analysis.py"), "kill", "close",
    ]

    experiment = tmp_path / "experiments" / report["experiment"]
    assert json.loads((experiment / "input.json").read_text()) == inputs
    assert (experiment / "analysis.py").read_text() == code
    assert json.loads((experiment / "report.json").read_text()) == report
    assert str(tmp_path) not in calls["files"]["/tmp/input.json"][0]


def test_sandbox_cleanup_failure_still_closes_and_persists_report(tmp_path, monkeypatch):
    calls = _install_fake_sandbox(monkeypatch, kill_error=RuntimeError("kill failed"),
                                  run_error=TimeoutError("wall timeout"))
    settings = _settings(sandbox_domain="sandbox.invalid", sandbox_timeout=5)
    report = asyncio.run(sandbox_module.analyze(tmp_path, settings, "print('slow')", {"data": {}}))

    assert report["error"] == "TimeoutError"
    assert report["cleanup"] == {
        "killed": False, "closed": True,
        "kill_error": "RuntimeError",
    }
    assert calls["events"][-2:] == ["kill", "close"]
    report_path = tmp_path / "experiments" / report["experiment"] / "report.json"
    assert json.loads(report_path.read_text()) == report
