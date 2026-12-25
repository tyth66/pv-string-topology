import asyncio
from copy import deepcopy
import json
from unittest.mock import AsyncMock, Mock

import pytest

from pv_agent.pi_booklet import BookletTools
from pv_agent.runtime import AgentAudit
from pv_agent.pi_sandbox import MAX_FACT_FILE
from pv_topology.workflow.fact_validation import DrawingInventory, diagnose, validate
from test_engineering_verification import PDF, candidate, corrupt, rows


def fragment():
    d = candidate()
    d["survey"] = d["survey"][:1]
    d["objects"] = [x for x in d["objects"] if x["kind"] in ("string", "module")]
    d["relations"] = rows(d, "series")
    d["evidence"] = [x for x in d["evidence"] if x["unit_id"] == "U1"]
    d["claims"] = []
    for row in d["objects"]:
        if row["kind"] == "string":
            row["refs"].remove("E-T1")
    return d


def test_fragment_can_verify_members_before_access_without_global_credit():
    context = DrawingInventory.from_bytes(PDF)
    d = fragment()
    raw = json.dumps(d)
    result = diagnose(raw, context=context, fragment=True)
    assert result["requirements"]["confirmed"] == 4
    assert not result["summary"]["blocking"], result["issues"]
    assert "station_coverage" in result["not_checked"]
    assert result["fragment"]["pending_units"] == ["U2"]
    assert result["fragment"]["eligible_for_delivery"] is False
    assert result["fragment"]["missing_relations"]["string_connections"] == ["S07", "S08"]
    assert validate(raw, context=context).blocking
    corrupt(d, "members")
    changed = diagnose(json.dumps(d), context=context, previous=raw, fragment=True)
    assert changed["summary"]["blocking"]
    assert changed["delta"]["added"]


def test_pi_fragment_reads_selected_file_without_whole_station_milestone(tmp_path):
    path = tmp_path / "book.pdf"
    path.write_bytes(PDF)
    gateway = Mock()
    gateway.settings._fact_parent = None
    gateway.available.return_value = []
    gateway._bound_task.return_value = "job"
    audit = AgentAudit(tmp_path)
    budget = Mock()
    budget.snapshot.return_value = {"elapsed_seconds": 5}
    budget.after_tool_call.return_value = []
    tools = BookletTools(gateway, budget, [], path, tmp_path, audit)
    sandbox = AsyncMock()
    sandbox.read.return_value = json.dumps(fragment()).encode()
    reply = asyncio.run(tools.invoke("drawing_facts", {"action": "validate", "file": "drafts/a.json"}, sandbox))
    assert json.loads(reply["content"][0]["text"])["fragment"]["eligible_for_delivery"] is False
    sandbox.read.assert_awaited_once_with("drafts/a.json", limit=MAX_FACT_FILE)
    assert not budget.after_tool_call.called
    assert not (tmp_path / "fact-reviews").exists()
    sandbox.read.reset_mock()
    for args in ({"action": "validate", "file": "../other.json"}, {"action": "review", "file": "drafts/a.json"},
                 {"action": "submit", "file": "drafts/a.json"}, {"action": "review", "file": "facts.json"}):
        assert "error" in asyncio.run(tools.invoke("drawing_facts", args, sandbox))
    sandbox.read.assert_not_called()

    sandbox.export.return_value = "issues.json"
    checks = []
    for kwargs in ({}, {"file": "facts.json"}):
        reply = asyncio.run(tools.invoke("drawing_facts", {"action": "validate", **kwargs}, sandbox))
        sandbox.read.assert_awaited_with("facts.json", limit=MAX_FACT_FILE)
        result = json.loads(reply["content"][0]["text"])
        assert "fragment" not in result
        assert result["summary"]["blocking"] > 0
        checks.append(result["summary"])
    assert checks[0] == checks[1]
    assert budget.after_tool_call.call_count == 2


@pytest.mark.parametrize("args,code", [
    ({"action": "submit", "bad": "SECRET"}, "INVALID_SUBMISSION"),
    ({"action": "validate", "file": "/tmp/SECRET.json"}, "INVALID_DRAFT_PATH"),
])
def test_tool_errors_have_redacted_codes_and_terminal_timestamps(tmp_path, args, code):
    gateway = Mock()
    gateway.available.return_value = []
    audit = AgentAudit(tmp_path)
    tools = BookletTools(gateway, Mock(), [], None, tmp_path, audit)
    reply = asyncio.run(tools.invoke("drawing_facts", args, None))
    assert reply["code"] == code
    assert "SECRET" not in audit.path.read_text()
    end = json.loads(audit.path.read_text().splitlines()[-1])
    assert end["code"] == code
    assert end["returned"] >= end["started"]


def test_pi_groups_invalid_wire_and_access_records_before_source_checks(tmp_path):
    path = tmp_path / "drawing.pdf"
    path.write_bytes(PDF)
    gateway = Mock()
    gateway.settings._fact_parent = None
    gateway.available.return_value = []
    gateway._bound_task.return_value = "job"
    budget = Mock()
    budget.snapshot.return_value = {"elapsed_seconds": 5}
    budget.after_tool_call.return_value = []
    tools = BookletTools(gateway, budget, [], path, tmp_path, AgentAudit(tmp_path))
    doc = candidate()
    series = rows(doc, "series")[0]
    connection = rows(doc, "string_connections")[0]
    doc["relations"] = []
    for index in range(90):
        row = deepcopy(connection if index % 3 == 2 else series)
        row.update(id=f"R{index}", subject=f"S{index}")
        if index % 3 == 2:
            row["connection_order"]["refs"] = None
        elif index % 3 == 1:
            row["order"]["value"] = True
        else:
            row["order"] = False
        doc["relations"].append(row)
    sandbox = AsyncMock()
    sandbox.export.return_value = "issues.json"
    sandbox.read.return_value = json.dumps(doc).encode()
    response = asyncio.run(tools.invoke("drawing_facts", {"action": "validate"}, sandbox))
    message = json.loads(response["content"][0]["text"])
    groups = message["feedback"]["clusters"]
    assert {g["field"]: g["count"] for g in groups} == {
        "order": 30, "order.value": 30, "connection_order.refs": 30,
    }
    assert len(json.dumps(groups)) < 4000
    full = json.loads(sandbox.export.await_args.args[0])
    assert len(full["issues"]) == 90
    assert {s for g in full["clusters"] for s in g["subjects"]} == {f"S{i}" for i in range(90)}
    assert all(g["locations"] and g["expected_structure"] for g in full["clusters"])


def test_fragment_reports_absent_parent_as_dependency_without_weakening_full_station():
    doc = candidate()
    doc["relations"] = [row for row in doc["relations"] if row["kind"] != "mppt_inverters"]
    context = DrawingInventory.from_bytes(PDF)
    raw = json.dumps(doc)
    part = diagnose(raw, context=context, fragment=True)
    assert "MISSING_PARENT" not in {i["code"] for i in part["issues"]}
    assert part["fragment"]["missing_relations"]["mppt_inverters"]
    assert "MISSING_PARENT" in validate(raw, context=context).blocking


def test_draft_save_keeps_previously_usable_file_if_commit_fails(tmp_path, monkeypatch):
    import os
    from pv_topology.engineering import facts

    target = tmp_path / "facts.json"
    target.write_bytes(b"previous")
    draft = facts.load(candidate())

    def fail(temp, destination):
        assert destination == target
        assert json.loads(temp.read_bytes()) == draft.to_dict()
        raise OSError("commit failure")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="commit failure"):
        draft.save(target)
    assert target.read_bytes() == b"previous"
    assert list(tmp_path.iterdir()) == [target]


def test_detailed_engine_pdf_images_can_be_reused_for_station_review(tmp_path):
    from pv_agent.gateway import Gateway, client_for
    from pv_agent.settings import AgentSettings
    from pv_topology.workspace.fact_sources import source_coverage

    path = tmp_path / "book.pdf"
    path.write_bytes(PDF)

    async def run():
        async with client_for(tmp_path) as client:
            settings = AgentSettings(_env_file=None, otel_enabled=False)
            gateway = Gateway(tmp_path, client, settings, None, lambda *_: None)
            await gateway.bind(path.name, {}, inventory_only=True)
            tools = BookletTools(gateway, Mock(), [], path, tmp_path, None)
            out = await tools.invoke("view_unit", dict(unit_id="U1", scale=.5), None)
            assert "view_id" not in json.loads(out["content"][0]["text"])
            assert not source_coverage(tmp_path, gateway.drawing_inventory, gateway.task)["view_count"]
            result = await tools.invoke("view_unit", dict(unit_id=["U1", "U2"], scale=1), None)
            views = [json.loads(block["text"]) for block in result["content"] if block["type"] == "text"]
            assert len(views) == 2 and all("view_id" in meta for meta in views)
            coverage = source_coverage(tmp_path, gateway.drawing_inventory, gateway.task)
            assert coverage["complete"]
            raw = json.dumps(candidate()).encode()
            sandbox = AsyncMock()
            sandbox.read.return_value = raw
            digest = validate(raw, context=gateway.drawing_inventory).facts_digest
            review = await tools.invoke("drawing_facts", dict(action="review", coverage_id=coverage["coverage_id"],
                                        facts_digest=digest, basis="复用同像素原图"), sandbox)
            assert json.loads(review["content"][0]["text"])["review_id"]
    asyncio.run(run())


def test_check_event_only_logs_metrics_from_mixed_corroboration():
    from pv_agent.fact_feedback import check_event

    context = DrawingInventory.from_bytes(PDF)
    raw = json.dumps(fragment()).encode()
    result = diagnose(raw, context=context, previous=raw, fragment=True)
    for item in (result["diagnostics"], result["diagnostics"]["previous_validation"]):
        item["cad_corroboration"] = {"fields": [{"subject": "PRIVATE-SUBJECT"}]}
    original = deepcopy(result)
    event = check_event("validate", result, raw)
    assert "PRIVATE-SUBJECT" not in json.dumps(event)
    assert result == original
    assert event["diagnostics"]["cache"]["misses"] == 2


def test_large_draft_read_limit_is_separate_from_interactive_read(tmp_path):
    from pv_agent.pi_sandbox import DrawingSandbox, MAX_FILE

    lab = DrawingSandbox(None, 30)
    path = tmp_path / "facts.json"
    data = json.dumps(candidate()).encode() + b" " * (MAX_FILE + 1)
    path.write_bytes(data)

    async def command(script, *, limit):
        proc = await asyncio.create_subprocess_exec(
            "bash", "-c", script, cwd=tmp_path, stdout=asyncio.subprocess.PIPE
        )
        output, _ = await proc.communicate()
        return proc.returncode, output[:limit].decode()

    lab.command = command
    assert "error" in asyncio.run(lab.operation({"op": "read", "path": "facts.json"}))
    assert asyncio.run(lab.read("facts.json", limit=MAX_FACT_FILE)) == data
    with path.open("wb") as stream:
        stream.truncate(MAX_FACT_FILE + 1)
    with pytest.raises(ValueError, match="regular file"):
        asyncio.run(lab.read("facts.json", limit=MAX_FACT_FILE))
