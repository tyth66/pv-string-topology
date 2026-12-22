from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

pytest.importorskip("deepagents")
pytest.importorskip("langchain_core")
pytest.importorskip("langgraph")
pytest.importorskip("pydantic_settings")

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import BaseModel, Field

from pv_agent import history, runtime
from pv_agent.budget import TaskBudget
from pv_agent.settings import AgentSettings


class _Request:
    def __init__(self, messages: list[BaseMessage]) -> None:
        self.messages = list(messages)

    def override(self, *, messages: list[BaseMessage]) -> _Request:
        return _Request(messages)


def _ai(*calls: tuple[str, str, dict[str, Any]]) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[
            {"name": name, "args": args, "id": call_id, "type": "tool_call"}
            for call_id, name, args in calls
        ],
    )


def _tool(call_id: str, payload: Any, *, status: str = "success") -> ToolMessage:
    content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return ToolMessage(content=content, tool_call_id=call_id, name="tool", status=status)


def _source_ref() -> dict[str, Any]:
    return {
        "source_id": "main",
        "unit_id": "P1",
        "region_id": "P1-R1",
        "page": 1,
        "coordinate_frame": "display_pt",
        "bbox": [0, 0, 120, 80],
    }


def _query_payload(marker: str, *, offset: int = 0, next_offset: int | None = 50) -> dict[str, Any]:
    records = [
        {
            "text": f"{marker}-{index} " + "x" * 180,
            "bbox_approx_pt": [1, 2, 3, 4],
            "line": index,
        }
        for index in range(24)
    ]
    return {
        "source_ref": _source_ref(),
        "kind": "text",
        "offset": offset,
        "next_offset": next_offset,
        "projection": "text_lines",
        "columns": ["text", "bbox_approx_pt", "line", "record_offset", "record_count"],
        "records": records,
        "source_record_count": len(records),
        "detail": "Use detail=true for exact MCP records.",
    }


def _artifact_payload(role: str, marker: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "role": role,
        "projection": "summary",
        "source_ref": _source_ref(),
        "unit_id": "P1",
        "counts": {"strings": 48, "routes": 48, "labels": 48},
        "summary": {"module_count": 96, "string_count": 48},
        "selection": {"decision": "extract", "reason": "reviewed"},
    }
    if role == "topology":
        payload.update({
            "page": 1,
            "pages": 2,
            "string_total": 48,
            "open_issues": 3,
            "records": [{"string_id": f"S{index}", "marker": marker, "text": "x" * 100} for index in range(24)],
            "strings": [{"string_id": f"S{index}"} for index in range(48)],
        })
    elif role == "issues":
        payload.update({
            "group": "missing_terminal",
            "issue_group": "missing_terminal",
            "page": 1,
            "pages": 3,
            "group_total": 12,
            "issues_total": 30,
            "open": 25,
            "unresolved": 5,
            "records": [{"issue_id": f"I{index}", "type": "missing_terminal", "text": marker * 4} for index in range(24)],
        })
    else:
        payload.update({
            "artifact_bytes": 200000,
            "routes": [{"route_id": f"R{index}", "text": marker} for index in range(24)],
            "labels": [{"label_id": f"L{index}", "text": marker} for index in range(24)],
            "access_rows": [{"row_id": f"A{index}"} for index in range(24)],
        })
    return payload


def _lead_middleware(tmp_path: Path, role: str) -> Any:
    settings = _settings()
    backend = runtime._backend(tmp_path, settings)
    budget = TaskBudget(tmp_path, settings, {"units": []})
    return runtime._middleware(backend, settings, [], budget=budget, agent_role=role)[0]


def _settings(**kwargs: Any) -> AgentSettings:
    kwargs.setdefault("otel_enabled", False)
    kwargs.setdefault("task_timeout_seconds", 30.0)
    return AgentSettings(_env_file=None, **kwargs)


def test_older_queries_compact_but_latest_current_error_and_small_outputs_stay_raw() -> None:
    q1 = _query_payload("QUERY_ONE", offset=0, next_offset=50)
    q2 = _query_payload("QUERY_TWO", offset=50, next_offset=100)
    q3 = _query_payload("QUERY_THREE", offset=100, next_offset=None)
    small = {"source_ref": _source_ref(), "records": [{"text": "tiny"}], "kind": "text"}
    crash = "tool crashed without json " + "z" * 2000
    messages: list[BaseMessage] = [
        HumanMessage(content="start"),
        _ai(("q1", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 0, "limit": 50, "detail": True})),
        _tool("q1", q1),
        _ai(("q2", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 50, "limit": 50})),
        _tool("q2", q2),
        _ai(("bad-error", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 0})),
        _tool("bad-error", {"error": "boom", "records": [{"text": "x" * 2000}]}),
        _ai(("bad-status", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 0})),
        _tool("bad-status", {"records": [{"text": "x" * 2000}]}, status="error"),
        _ai(("bad-raw", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 0})),
        _tool("bad-raw", crash),
        _ai(("small", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 0, "limit": 1})),
        _tool("small", small),
        _ai(("q3", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 100, "limit": 50})),
        _tool("q3", q3),
    ]
    original_q1 = messages[2].content
    original_ai_call = messages[1].tool_calls[0]["args"].copy()

    current = history._compact_older_tool_history(_Request(messages))
    by_id = {message.tool_call_id: message for message in current.messages if isinstance(message, ToolMessage)}
    for call_id in ("q1", "q2"):
        compacted = json.loads(by_id[call_id].content)
        assert compacted["history_compacted"] == "query_primitives"
        assert compacted["tool_call_id"] == call_id
        assert "detail=true" in compacted["refetch"]
        assert "request" not in compacted
        summary = compacted["summary"]
        assert summary["source_ref"] == _source_ref()
        assert summary["unit_id"] == "P1"
        assert summary["kind"] == "text"
        assert summary["projection"] == "text_lines"
        assert summary["columns"] == ["text", "bbox_approx_pt", "line", "record_offset", "record_count"]
        assert summary["returned_records"] == 24
        assert summary["source_record_count"] == 24
        assert summary["offset"] == (0 if call_id == "q1" else 50)
        assert summary["next_offset"] == (50 if call_id == "q1" else 100)
    assert by_id["q3"].content == json.dumps(q3, ensure_ascii=False)
    assert by_id["bad-error"].content == messages[6].content
    assert by_id["bad-status"].content == messages[8].content
    assert by_id["bad-raw"].content == crash
    assert by_id["small"].content == json.dumps(small, ensure_ascii=False)
    assert messages[2].content == original_q1
    assert messages[1].tool_calls[0]["args"] == original_ai_call

    with_extract = [
        *messages,
        _ai(("extract-1", "extract", {"extraction_config": {}})),
        _tool("extract-1", {"status": "needs_correction", "open_issues": 2}),
    ]
    latest = history._compact_older_tool_history(_Request(with_extract))
    latest_by_id = {m.tool_call_id: m for m in latest.messages if isinstance(m, ToolMessage)}
    assert latest_by_id["q3"].content == json.dumps(q3, ensure_ascii=False)
    assert latest_by_id["extract-1"].content == json.dumps(
        {"status": "needs_correction", "open_issues": 2}, ensure_ascii=False,
    )


def test_superseded_artifacts_compact_after_needs_correction_and_commit() -> None:
    topology = _artifact_payload("topology", "TOPO_OLD")
    issues = _artifact_payload("issues", "ISSUES_OLD")
    manifest = _artifact_payload("manifest", "MANIFEST_OLD")
    skill = {"name": "SKILL.md", "content": "SKILL_FULL_CONTENT " + "s" * 3000}
    glyphs = {"region_id": "P1-R1", "sheets": [{"text": "GLYPHS_FULL_CONTENT " + "g" * 3000}]}
    discovery = {"unit_id": "P1", "projection": "discovery", "record": {"note": "DISCOVERY_FULL " + "d" * 3000}}
    small = {"role": "topology", "summary": {"note": "tiny"}, "records": [{"string_id": "S1"}]}
    messages: list[BaseMessage] = [
        HumanMessage(content="start"),
        _ai(
            ("topo", "read_artifact", {"page": 1}),
            ("issues", "read_artifact", {"role": "issues", "group": "missing_terminal", "page": 1}),
            ("manifest", "read_artifact", {"role": "manifest", "page": 1}),
            ("skill", "read_artifact", {"role": "skill"}),
            ("glyphs", "read_artifact", {"role": "glyphs", "region_id": "P1-R1", "page": 1}),
            ("discovery", "read_artifact", {"role": "discovery", "page": 1}),
            ("small", "read_artifact", {"role": "topology", "page": 2}),
        ),
        _tool("topo", topology),
        _tool("issues", issues),
        _tool("manifest", manifest),
        _tool("skill", skill),
        _tool("glyphs", glyphs),
        _tool("discovery", discovery),
        _tool("small", small),
        _ai(("extract-1", "extract", {"extraction_config": {}})),
        _tool("extract-1", {"status": "needs_correction", "open_issues": 2}),
        _ai(("new-topo", "read_artifact", {"role": "topology", "page": 3})),
        _tool("new-topo", _artifact_payload("topology", "TOPO_NEW")),
    ]
    original_bytes = {m.tool_call_id: len(m.content.encode("utf-8")) for m in messages if isinstance(m, ToolMessage)}
    updated = history._compact_older_tool_history(_Request(messages))
    by_id = {m.tool_call_id: m for m in updated.messages if isinstance(m, ToolMessage)}

    topo = json.loads(by_id["topo"].content)
    assert topo["history_compacted"] == "superseded_read_artifact"
    assert topo["summary"]["role"] == "topology"
    assert topo["summary"]["source_ref"] == _source_ref()
    assert topo["summary"]["unit_id"] == "P1"
    assert topo["summary"]["page"] == 1
    assert topo["summary"]["pages"] == 2
    assert topo["summary"]["string_total"] == 48
    assert topo["summary"]["counts"] == {"strings": 48, "routes": 48, "labels": 48}
    assert topo["summary"]["summary"] == {"module_count": 96, "string_count": 48}
    assert topo["summary"]["selection"] == {"decision": "extract", "reason": "reviewed"}
    assert topo["summary"]["returned_records"] == 24
    assert topo["summary"]["omitted_counts"] == {"strings": 48}

    issue_summary = json.loads(by_id["issues"].content)["summary"]
    assert issue_summary["role"] == "issues"
    assert issue_summary["group"] == "missing_terminal"
    assert issue_summary["issue_group"] == "missing_terminal"
    assert issue_summary["group_total"] == 12
    assert issue_summary["issues_total"] == 30
    assert issue_summary["open"] == 25
    assert issue_summary["unresolved"] == 5
    assert issue_summary["page"] == 1
    assert issue_summary["pages"] == 3
    assert issue_summary["returned_records"] == 24

    manifest_summary = json.loads(by_id["manifest"].content)["summary"]
    assert manifest_summary["counts"] == {"strings": 48, "routes": 48, "labels": 48}
    assert manifest_summary["summary"] == {"module_count": 96, "string_count": 48}
    assert manifest_summary["selection"] == {"decision": "extract", "reason": "reviewed"}
    assert manifest_summary["omitted_counts"] == {"routes": 24, "labels": 24, "access_rows": 24}

    assert by_id["skill"].content == json.dumps(skill, ensure_ascii=False)
    assert by_id["glyphs"].content == json.dumps(glyphs, ensure_ascii=False)
    assert by_id["discovery"].content == json.dumps(discovery, ensure_ascii=False)
    assert by_id["small"].content == json.dumps(small, ensure_ascii=False)
    assert by_id["new-topo"].content == json.dumps(_artifact_payload("topology", "TOPO_NEW"), ensure_ascii=False)
    assert by_id["extract-1"].content == json.dumps({"status": "needs_correction", "open_issues": 2}, ensure_ascii=False)
    for call_id in ("topo", "issues", "manifest"):
        assert len(by_id[call_id].content.encode("utf-8")) < original_bytes[call_id]

    with_commit = [
        *messages,
        _ai(("commit-1", "commit_candidate", {"candidate_id": "c1"})),
        _tool("commit-1", {"status": "completed", "candidate_id": "c1"}),
    ]
    after_commit = history._compact_older_tool_history(_Request(with_commit))
    commit_by_id = {m.tool_call_id: m for m in after_commit.messages if isinstance(m, ToolMessage)}
    assert json.loads(commit_by_id["new-topo"].content)["history_compacted"] == "superseded_read_artifact"
    assert commit_by_id["commit-1"].content == json.dumps(
        {"status": "completed", "candidate_id": "c1"}, ensure_ascii=False,
    )


@pytest.mark.parametrize(
    "failure",
    [
        {"status": "error", "content": {"status": "needs_correction"}},
        {"status": "success", "content": {"error": "ToolError", "status": "needs_correction"}},
        {"status": "success", "content": {"is_error": True, "status": "needs_correction"}},
        {"status": "success", "content": "not json"},
    ],
)
def test_failed_selection_is_never_treated_as_a_superseding_write(failure: dict[str, Any]) -> None:
    topology = _artifact_payload("topology", "TOPO_RAW")
    messages: list[BaseMessage] = [
        HumanMessage(content="start"),
        _ai(("topo", "read_artifact", {"role": "topology", "page": 1})),
        _tool("topo", topology),
        _ai(("extract-1", "extract", {"extraction_config": {}})),
        _tool("extract-1", failure["content"], status=failure["status"]),
        _ai(("current", "read_artifact", {"role": "manifest", "page": 1})),
        _tool("current", _artifact_payload("manifest", "CURRENT_RAW")),
    ]
    updated = history._compact_older_tool_history(_Request(messages))
    by_id = {m.tool_call_id: m for m in updated.messages if isinstance(m, ToolMessage)}
    assert by_id["topo"].content == json.dumps(topology, ensure_ascii=False)
    assert by_id["extract-1"].content == (
        failure["content"] if isinstance(failure["content"], str)
        else json.dumps(failure["content"], ensure_ascii=False)
    )


def test_real_gateway_needs_correction_extract_supersedes_old_artifact(tmp_path: Path) -> None:
    pymupdf = pytest.importorskip("pymupdf")
    from pv_agent.gateway import Gateway, client_for

    with pymupdf.open() as document:
        page = document.new_page(width=140, height=90)
        for x in (32, 60):
            page.draw_rect((x, 40, x + 20, 50), color=(.4, .4, .4), width=.4)
        page.draw_line((25, 45), (84, 45), color=(0, .5, 0), width=.65)
        page.insert_text((34, 41), "Q1-01(2)", fontsize=8)
        document.save(tmp_path / "book.pdf")
    config = {
        "mode": "pdf",
        "scope": {"regions": [{"pages": [1], "parameters": "view"}]},
        "parameters": {"view": {
            "module": {"stroke": [.4, .4, .4], "size_pt": [20, 10], "size_tolerance_pt": .05},
            "cable": {"encoding": "stroked-polylines", "stroke": [[0, .5, 0]],
                      "width_range": [.62, .67], "min_span": 15, "join_tolerance": .05},
            "label": {"style": "native_text", "id_pattern": r"(Q1-\d+)\((\d+)\)",
                      "match_distance_pt": 12, "match_margin_pt": 2},
        }},
    }

    async def exercise() -> tuple[str, dict[str, Any], dict[str, Any]]:
        gateway = Gateway(tmp_path, client_for(tmp_path), _settings(), None, lambda *args: None)
        async with gateway.client:
            await gateway.bind("book.pdf", {})
            lead = {tool.name: tool for tool in gateway.available("lead")}
            await lead["view_unit"].ainvoke({"unit_id": "P1"})
            await lead["classify_units"].ainvoke({
                "units": {"P1": {"decision": "extract", "roles": ["wiring"], "reason": "visible wiring"}},
            })
            first = json.loads(await lead["extract"].ainvoke({"extraction_config": config}))
            assert first["status"] == "needs_correction"
            old = await lead["read_artifact"].ainvoke({"role": "topology"})
            assert isinstance(old, str)
            second = json.loads(await lead["extract"].ainvoke({"extraction_config": config}))
            assert second["status"] == "needs_correction"
            receipt = json.loads((tmp_path / "selection.json").read_text(encoding="utf-8"))
            assert receipt["tool"] == "extract"
            return old, second, receipt

    old, second, _receipt = asyncio.run(exercise())
    messages: list[BaseMessage] = [
        HumanMessage(content="start"),
        _ai(("old-topo", "read_artifact", {"role": "topology"})),
        _tool("old-topo", old),
        _ai(("extract-2", "extract", {"extraction_config": config})),
        _tool("extract-2", second),
    ]
    updated = history._compact_older_tool_history(_Request(messages))
    compacted = updated.messages[2]
    assert isinstance(compacted, ToolMessage)
    assert compacted.content != old
    payload = json.loads(compacted.content)
    assert payload["history_compacted"] == "superseded_read_artifact"
    assert payload["summary"]["role"] == "topology"
    assert payload["summary"]["summary"]["string_count"] == 1
    assert payload["summary"]["omitted_counts"]["strings"] == 1
    saved = len(old.encode("utf-8")) - len(compacted.content.encode("utf-8"))
    assert saved > 512


def test_only_lead_enables_text_history_compaction(tmp_path: Path) -> None:
    lead = _lead_middleware(tmp_path, "lead")
    subagent = _lead_middleware(tmp_path, "general-purpose")
    assert lead._compact_history is True
    assert subagent._compact_history is False
    assert runtime._HistoryImageFilesystemMiddleware is history._HistoryImageFilesystemMiddleware


class _RecordingModel(BaseChatModel):
    responses: list[Any]
    calls: list[list[BaseMessage]] = Field(default_factory=list)
    index: int = 0

    @property
    def _llm_type(self) -> str:
        return "pv-history-recording"

    def bind_tools(self, tools: Any, **kwargs: Any) -> _RecordingModel:
        return self

    def _respond(self, messages: list[BaseMessage]) -> ChatResult:
        self.calls.append(list(messages))
        response = self.responses[self.index]
        self.index += 1
        if isinstance(response, str):
            response = AIMessage(content=response)
        return ChatResult(generations=[ChatGeneration(message=response)])

    def _generate(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: Any = None, **kwargs: Any,
    ) -> ChatResult:
        return self._respond(messages)

    async def _agenerate(
        self, messages: list[BaseMessage], stop: list[str] | None = None,
        run_manager: Any = None, **kwargs: Any,
    ) -> ChatResult:
        return self._respond(messages)


class _QueryArgs(BaseModel):
    unit_id: str
    kind: str = "text"
    offset: int = 0
    limit: int = 50
    detail: bool = False


class _ReadArgs(BaseModel):
    role: str = "topology"
    page: int | None = None
    group: str | None = None
    string_id: str | None = None


class _ExtractArgs(BaseModel):
    extraction_config: dict[str, Any] | None = None


class _CommitArgs(BaseModel):
    candidate_id: str


class _FakeGateway:
    def __init__(self, root: Path, tools: list[StructuredTool]) -> None:
        self.root = Path(root)
        self.task = "a" * 32
        self.units = {"P1"}
        self.booklet = {"units": [{"unit_id": "P1"}]}
        self.tools = tools

    def available(self, role: str, scope: Any = None) -> list[Any]:
        return list(self.tools) if role == "lead" else []


def _message_bytes(messages: list[BaseMessage]) -> int:
    total = 0
    for message in messages:
        item: dict[str, Any] = {"role": message.type, "content": message.content}
        if isinstance(message, AIMessage):
            item["tool_calls"] = message.tool_calls
        elif isinstance(message, ToolMessage):
            item.update({
                "tool_call_id": message.tool_call_id,
                "name": message.name,
                "status": message.status,
            })
        total += len(json.dumps(item, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    return total


def test_real_sdk_compacts_model_request_without_mutating_checkpoint(tmp_path: Path) -> None:
    async def query_primitives(unit_id: str, kind: str = "text", offset: int = 0,
                               limit: int = 50, detail: bool = False) -> str:
        marker = "QUERY_ONE_DETAIL" if offset == 0 else "QUERY_TWO_DETAIL"
        return json.dumps(_query_payload(marker, offset=offset, next_offset=offset + 50), ensure_ascii=False)

    async def read_artifact(role: str = "topology", page: int | None = None,
                            group: str | None = None, string_id: str | None = None) -> str:
        if role == "skill":
            return json.dumps({"name": "SKILL.md", "content": "SKILL_FULL " + "s" * 3000}, ensure_ascii=False)
        marker = {"topology": "TOPOLOGY_OLD_DETAIL", "manifest": "MANIFEST_OLD_DETAIL"}.get(role, role)
        return json.dumps(_artifact_payload(role, marker), ensure_ascii=False)

    async def extract(extraction_config: dict[str, Any] | None = None) -> str:
        return json.dumps({
            "status": "needs_correction",
            "open_issues": 2,
            "topology_summary": {"strings": 48},
            "region_results": {"P1-R1": {"status": "needs_correction"}},
        }, ensure_ascii=False)

    async def commit_candidate(candidate_id: str) -> str:
        return json.dumps({"status": "completed", "candidate_id": candidate_id}, ensure_ascii=False)

    tools = [
        StructuredTool.from_function(coroutine=query_primitives, name="query_primitives", description="query", args_schema=_QueryArgs),
        StructuredTool.from_function(coroutine=read_artifact, name="read_artifact", description="read", args_schema=_ReadArgs),
        StructuredTool.from_function(coroutine=extract, name="extract", description="extract", args_schema=_ExtractArgs),
        StructuredTool.from_function(coroutine=commit_candidate, name="commit_candidate", description="commit", args_schema=_CommitArgs),
    ]
    gateway = _FakeGateway(tmp_path, tools)
    model = _RecordingModel(responses=[
        _ai(
            ("q1", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 0, "limit": 50, "detail": True}),
            ("topo", "read_artifact", {"role": "topology", "page": 1}),
            ("skill", "read_artifact", {"role": "skill"}),
        ),
        _ai(("extract-1", "extract", {"extraction_config": {}})),
        _ai(("q2", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 50, "limit": 50})),
        _ai(("manifest", "read_artifact", {"role": "manifest", "page": 1})),
        _ai(("commit-1", "commit_candidate", {"candidate_id": "c1"})),
        "DONE",
    ])
    checkpointer = InMemorySaver()
    agent = runtime.build_booklet_agent(
        tmp_path, gateway, _settings(), checkpointer, model=model, skill_files={},
    )
    config = {"configurable": {"thread_id": "history-thread"}, "recursion_limit": 60}
    result = asyncio.run(agent.ainvoke({"messages": [HumanMessage(content="TRACE_SOURCE_START")], "files": {}}, config))
    assert result["messages"][-1].content == "DONE"
    assert len(model.calls) == 6

    def tools_by_id(messages: list[BaseMessage]) -> dict[str, ToolMessage]:
        return {m.tool_call_id: m for m in messages if isinstance(m, ToolMessage)}

    after_extract = tools_by_id(model.calls[2])
    assert json.loads(after_extract["topo"].content)["history_compacted"] == "superseded_read_artifact"
    assert "QUERY_ONE_DETAIL" in after_extract["q1"].content
    assert "SKILL_FULL" in after_extract["skill"].content

    after_query2 = tools_by_id(model.calls[3])
    assert json.loads(after_query2["q1"].content)["history_compacted"] == "query_primitives"
    assert "QUERY_TWO_DETAIL" in after_query2["q2"].content
    assert "TOPOLOGY_OLD_DETAIL" not in after_query2["topo"].content

    after_manifest = tools_by_id(model.calls[4])
    assert "MANIFEST_OLD_DETAIL" in after_manifest["manifest"].content
    assert json.loads(after_manifest["topo"].content)["history_compacted"] == "superseded_read_artifact"

    final_request = model.calls[5]
    final_tools = tools_by_id(final_request)
    assert json.loads(final_tools["q1"].content)["history_compacted"] == "query_primitives"
    assert json.loads(final_tools["topo"].content)["history_compacted"] == "superseded_read_artifact"
    assert json.loads(final_tools["manifest"].content)["history_compacted"] == "superseded_read_artifact"
    assert "QUERY_TWO_DETAIL" in final_tools["q2"].content
    assert "SKILL_FULL" in final_tools["skill"].content
    assert json.loads(final_tools["extract-1"].content)["status"] == "needs_correction"
    assert json.loads(final_tools["commit-1"].content)["status"] == "completed"
    for compacted_id in ("q1", "topo", "manifest"):
        compacted = json.loads(final_tools[compacted_id].content)
        assert set(compacted) == {"history_compacted", "refetch", "summary", "tool_call_id"}
        assert compacted["tool_call_id"] == compacted_id
    ai_q1 = next(
        message.tool_calls[0]
        for message in final_request
        if isinstance(message, AIMessage) and message.tool_calls and message.tool_calls[0]["id"] == "q1"
    )
    assert ai_q1["args"]["detail"] is True

    snapshot = asyncio.run(agent.aget_state(config))
    state_by_id = tools_by_id(snapshot.values["messages"])
    assert "QUERY_ONE_DETAIL" in state_by_id["q1"].content
    assert "TOPOLOGY_OLD_DETAIL" in state_by_id["topo"].content
    assert "MANIFEST_OLD_DETAIL" in state_by_id["manifest"].content
    assert state_by_id["q2"].content == final_tools["q2"].content

    raw_messages: list[BaseMessage] = []
    for message in final_request:
        if isinstance(message, ToolMessage) and message.tool_call_id in state_by_id:
            raw_messages.append(message.model_copy(update={"content": state_by_id[message.tool_call_id].content}))
        else:
            raw_messages.append(message)
    baseline = _message_bytes(raw_messages)
    actual = _message_bytes(final_request)
    assert baseline - actual > 512
    assert actual < baseline


def test_older_review_keeps_refetch_keys_and_latest_images_after_new_extraction():
    header = {"review_ref": "rv_first", "mode": "original", "page": 1, "pages": 2, "next_page": 2,
              "overview_tiles": 0, "tiles_returned": 1,
              "groups": [{"review_group_id": "RG-a", "issues": ["old detail" * 200]}]}
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,abcd"}}
    original = ToolMessage(name="review_evidence", tool_call_id="review",
                           content=[{"type": "text", "text": json.dumps(header)}, image])
    latest = ToolMessage(name="view_unit", tool_call_id="image", content=[image])
    messages = [
        _ai(("first", "extract", {})),
        _tool("first", {"status": "needs_correction", "open_issues": 2, "region_results": "x" * 2000}),
        _ai(("index", "read_artifact", {"role": "review_groups"})),
        _tool("index", {"groups": ["x" * 2000]}),
        _ai(("review", "review_evidence", {"groups": ["RG-a"]})), original,
        _ai(("image", "view_unit", {"unit_id": "P1"})), latest,
        _ai(("second", "extract", {})), _tool("second", {"status": "completed"}),
    ]
    request = history._compact_older_tool_history(history._compact_older_images(_Request(messages)))
    assert json.loads(request.messages[1].content)["history_compacted"] == "superseded_extract"
    assert json.loads(request.messages[3].content)["summary"]["role"] == "review_groups"
    summary = json.loads(request.messages[5].content)["summary"]
    assert (summary["review_ref"], summary["groups"], summary["page"]) == ("rv_first", ["RG-a"], 1)
    assert request.messages[7] is latest and request.messages[9] is messages[9]
    assert original.content[1] == image and "old detail" in original.content[0]["text"]


def test_history_compaction_reuses_cached_parsed_tool_entries():
    messages: list[BaseMessage] = [
        HumanMessage(content="start"),
        _ai(("q1", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 0})),
        _tool("q1", _query_payload("QUERY_ONE")),
        _ai(("q2", "query_primitives", {"unit_id": "P1", "kind": "text", "offset": 50})),
        _tool("q2", _query_payload("QUERY_TWO")),
    ]
    cache: dict[Any, Any] = {}
    with patch.object(history, "_tool_payload", wraps=history._tool_payload) as parse:
        first = history._compact_older_tool_history(_Request(messages), cache)
        parsed_first = parse.call_count
        second = history._compact_older_tool_history(_Request(messages), cache)

    assert parsed_first == 2
    assert parse.call_count == parsed_first
    assert [m.content for m in first.messages] == [m.content for m in second.messages]
    assert len(cache) == 2
