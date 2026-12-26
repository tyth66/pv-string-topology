import asyncio
import base64
from contextlib import asynccontextmanager
from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")

from pv_agent import pi_runtime
from pv_agent.pi_sandbox import DrawingSandbox
from pv_agent.settings import AgentSettings


PNG = b"\x89PNG\r\n\x1a\nexample"


@pytest.fixture
def settings():
    return AgentSettings(_env_file=None, sandbox_domain="sandbox.test", vlm_api_key="test-key")


@pytest.mark.parametrize("model", ["provider/deepseek-v4.1-flash", "deepseek-v4-pro", "unrelated"])
def test_pi_transmits_explicit_thinking_off_for_deepseek_v4(settings, model, monkeypatch, tmp_path):
    settings.vlm_model = model

    async def start(*args, **kwargs):
        assert args[args.index("--thinking") + 1] == "off"
        config = json.loads((Path(kwargs["cwd"]) / "models.json").read_bytes())
        entry, = config["providers"]["pv"]["models"]
        assert entry["id"] == model and entry["input"] == ["text", "image"]
        if model == "unrelated":
            assert "compat" not in entry and "reasoning" not in entry
        else:
            assert entry["reasoning"] and entry["compat"]["thinkingFormat"] == "deepseek"
        return SimpleNamespace(returncode=0, communicate=AsyncMock())

    monkeypatch.setattr(asyncio, "create_subprocess_exec", start)
    monkeypatch.setattr(pi_runtime, "_conversation", AsyncMock())
    asyncio.run(pi_runtime._run_pi("pi", settings, None, "prompt", tmp_path, {}, None))


def conversation(settings, events, **kwargs):
    report = {"tools": [], "model_calls": 0}
    result, sent = asyncio.run(drive_conversation(settings, events, report, **kwargs))
    return result, sent, report


async def drive_conversation(settings, events, report, **kwargs):
    lines = iter(json.dumps(event).encode() + b"\n" for event in events)

    async def readuntil():
        line = next(lines, None)
        if line is None:
            raise asyncio.IncompleteReadError(b"", None)
        return line

    sent = []
    process = SimpleNamespace(
        stdin=SimpleNamespace(write=lambda line: sent.append(json.loads(line)), drain=AsyncMock()),
        stdout=SimpleNamespace(readuntil=readuntil), wait=AsyncMock(return_value=0),
    )
    sandbox = SimpleNamespace(operation=AsyncMock(return_value={"data": base64.b64encode(PNG).decode()}))
    if kwargs.pop("review_only", False):
        sandbox = None
    result = await pi_runtime._conversation(process, sandbox, "test", settings, report, **kwargs)
    return result, sent


def read_events(call_id):
    return [
        {"type": "extension_ui_request", "method": "input", "id": "bridge", "title": "pv-sandbox",
         "placeholder": json.dumps({"op": "read", "id": "file", "path": "/workspace/evidence.png"})},
        {"type": "tool_execution_end", "toolCallId": call_id, "toolName": "read", "isError": False,
         "result": {"content": [{"type": "image"}]}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "stop",
                                          "content": [{"type": "text", "text": "observed"}]}},
        {"type": "agent_settled", "aborted": False},
    ]


def test_rpc_waits_for_settlement_and_matches_the_image_call(settings):
    digest, sent, report = conversation(settings, [
        {"type": "response", "success": True}, {"type": "agent_end"}, *read_events("file"),
    ])
    assert digest == sha256(PNG).hexdigest()
    assert sent[1]["id"] == "bridge"
    assert report["conclusion"] == "observed"
    with pytest.raises(ValueError, match="inspect"):
        conversation(settings, read_events("different-image"))
    with pytest.raises(RuntimeError, match="before agent_settled"):
        conversation(settings, read_events("file")[:-1])


def test_parallel_tools_cannot_exceed_budget(settings):
    settings.max_tool_calls = 1
    with pytest.raises(RuntimeError, match="tool budget"):
        conversation(settings, [{"type": "tool_execution_start"}] * 2)


@pytest.mark.parametrize(("failure", "follow_up"), [
    (None, None), ("changed_image", None), ("changed_json", None), ("replay_error", None),
    (None, "unresolved"), (None, "last_call"),
])
def test_only_clean_replay_releases_experiment_files(tmp_path, monkeypatch, settings, failure, follow_up):
    drawing = tmp_path / "test.pdf"
    drawing.write_bytes(b"original")
    output = tmp_path / "experiment"
    sandboxes = []

    @asynccontextmanager
    async def create(config, data, source, record, *, references):
        assert references == {"ref": ("/inputs/ref0.pdf", b"table")}
        assert (data, source) == (b"original", "/inputs/drawing.pdf")
        if sandboxes:
            assert sandboxes[0].record["closed"], "hold at most one sandbox per experiment"
        files = {"analysis.py": b"script", "candidate.json": b'{"sample":1}', "evidence.png": PNG}
        if sandboxes and failure == "changed_json":
            files["candidate.json"] = b'{"sample":2}'
        lab = SimpleNamespace(
            record=record, read=AsyncMock(side_effect=files.__getitem__),
            command=AsyncMock(return_value=(int(failure == "replay_error"), "execution log")),
            snapshot=AsyncMock(return_value=b"scripts"), restore=AsyncMock(),
        )
        sandboxes.append(lab)
        try:
            yield lab
        finally:
            record["closed"] = True

    monkeypatch.setattr(pi_runtime, "drawing_sandbox", create)
    monkeypatch.setattr(pi_runtime.shutil, "which", lambda name: "/bin/pi")
    digest = sha256(b"earlier" if failure == "changed_image" else PNG).hexdigest()

    async def submit(executable, settings, sandbox, prompt, output, report, checkpoint, *, review, **kwargs):
        if follow_up:
            events = [{"type": "message_start", "message": {"role": "assistant"}}, *read_events("file")]
            result, _ = await drive_conversation(settings, events * 2, report, review=review)
            return result
        return await review(digest, {})

    monkeypatch.setattr(pi_runtime, "_run_pi", submit)
    if follow_up == "last_call":
        settings.max_model_calls = 2
    run = pi_runtime.run_experiment(drawing, output, "inspect", settings,
                                    references={"ref": ("/inputs/ref0.pdf", b"table")},
                                    validate_candidate=(lambda obj: "Review identity") if follow_up else None)
    if failure:
        with pytest.raises(ValueError, match="evidence|Replay|replay"):
            asyncio.run(run)
        assert not (output / "candidate.json").exists()
        assert not (output / "evidence.png").exists()
    else:
        asyncio.run(run)
        assert len(sandboxes) == 2
        sandboxes[0].snapshot.assert_awaited_once_with(scripts_only=True)
        sandboxes[1].restore.assert_awaited_once_with(b"scripts")
        assert (output / "analysis.py").read_bytes() == b"script"
        assert (output / "scripts.tar.gz").read_bytes() == b"scripts"
        sandboxes[1].command.assert_awaited_once_with("python analysis.py")
        assert (output / "evidence.png").read_bytes() == PNG
        assert json.loads((output / "candidate.json").read_bytes()) == {"sample": 1}
    report = json.loads((output / "report.json").read_bytes())
    assert report["status"] == ("failed" if failure else "experiment_reproduced")
    if follow_up:
        expected = ["coverage", "replay"] if follow_up == "unresolved" else ["replay"]
        assert [c["stage"] for c in report["checks"]] == expected
    assert report["investigation"]["closed"]
    if failure != "changed_image":
        assert report["replay"]["closed"]


def test_sandbox_file_and_command_operations_share_unprivileged_user():
    result = SimpleNamespace(exit_code=0, error=None, logs=SimpleNamespace(stdout=[], stderr=[]))
    run = AsyncMock(return_value=result)
    lab = DrawingSandbox(SimpleNamespace(commands=SimpleNamespace(run=run)), 30)
    asyncio.run(lab.operation({"op": "write", "path": "/workspace/a b", "content": "x'$(id)"}))
    asyncio.run(lab.operation({"op": "bash", "command": "pwd", "timeout": 300}))
    assert len(run.await_args_list) == 2
    for call in run.await_args_list:
        opts = call.kwargs["opts"]
        assert opts.uid == opts.gid == 65534
        assert opts.envs == {"HOME": "/workspace", "PYTHONPATH": "/opt/pv"}
        assert opts.timeout.total_seconds() == 30
    assert run.await_args_list[0].args[0].endswith("> '/workspace/a b'")


def test_model_failure_after_tool_use_is_not_success(settings):
    events = read_events("file")
    events[-2]["message"].update(stopReason="error", errorMessage="provider failure")
    with pytest.raises(RuntimeError, match="model_api_error"):
        conversation(settings, events)


def test_cleanup_after_failed_sandbox_upload(monkeypatch, settings):
    from pv_agent import pi_sandbox

    sandbox = SimpleNamespace(
        id="temporary", commands=SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(error=None, exit_code=0))),
        files=SimpleNamespace(write_file=AsyncMock(side_effect=OSError("upload failed"))),
        kill=AsyncMock(), close=AsyncMock(),
    )
    create = AsyncMock(return_value=sandbox)
    monkeypatch.setattr(pi_sandbox.Sandbox, "create", create)
    record = {}

    async def run():
        async with pi_sandbox.drawing_sandbox(settings, b"pdf", "/inputs/drawing.pdf", record):
            pytest.fail("setup must fail before dispatch")

    with pytest.raises(OSError, match="upload failed"):
        asyncio.run(run())
    assert create.await_args.kwargs["network_policy"].default_action == "deny"
    sandbox.files.write_file.assert_awaited_once_with("/inputs/drawing.pdf", b"pdf", mode=444)
    assert record["cleanup"] == {"killed": True, "closed": True}


def test_pi_shared_recovery_budget_owns_limits_and_length_is_incomplete(settings, tmp_path):
    from pv_agent.budget import TaskBudget

    budget = TaskBudget(tmp_path, settings)
    settings.max_model_calls = 1
    gateway = SimpleNamespace(gaps=[{"type": "evidence"}], delivery=None)
    events = [
        {"type": "extension_ui_request", "method": "input", "id": "check", "title": "pv-sandbox",
         "placeholder": json.dumps({"op": "model"})},
        {"type": "message_start", "message": {"role": "assistant"}},
    ] * 2
    events.extend([{"type": "message_end", "message": {"role": "assistant", "stopReason": "length"}},
                   {"type": "agent_settled", "aborted": False}])
    _, sent, _ = conversation(settings, events, budget=budget, gateway=gateway)
    assert budget.snapshot()["used"]["model_calls"] == 2
    assert "模型调用 2/" in json.loads(sent[-1]["value"])["note"]
    assert gateway.gaps[0] == {"type": "evidence"}
    assert gateway.gaps[1]["reason"] == "model_output_limit"
    with pytest.raises(RuntimeError, match="model budget"):
        conversation(settings, events)


def test_long_terminal_output_is_available_without_filling_the_transcript():
    lab = DrawingSandbox(AsyncMock(), 30)
    output = "first" + "组件" * 18000 + "last"
    lab.command = AsyncMock(return_value=(3, output))
    lab.export = AsyncMock(return_value="/workspace/result.txt")
    reply = asyncio.run(lab.operation({"op": "bash", "command": "run"}))
    assert reply["exitCode"] == 3
    assert len(reply["output"]) < 2200
    assert reply["output"].startswith("first") and reply["output"].endswith("last")
    assert "/workspace/result.txt" in reply["output"]
    lab.export.assert_awaited_once_with(output.encode(), suffix=".txt")


def test_standalone_pi_receives_call_budget_and_actual_cumulative_usage(settings):
    settings.max_model_calls = 4
    settings.max_tool_calls = 10
    check = {"type": "extension_ui_request", "method": "input", "id": "check", "title": "pv-sandbox",
             "placeholder": json.dumps({"op": "model"})}
    _, sent, report = conversation(settings, [
        check, {"type": "message_start", "message": {"role": "assistant"}},
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "toolUse",
                                           "usage": {"totalTokens": 4123}}},
        {"type": "tool_execution_start"}, check, *read_events("file"),
    ])
    note = json.loads(sent[2]["value"])["note"]
    assert "3 次" in note and "9 次" in note and "4123" in note
    assert report["total_tokens"] == 4123


def test_rejected_delivery_is_repaired_in_same_conversation(settings):
    review = AsyncMock(side_effect=[ValueError("access[1]: Missing marker"), "verified"])
    events = [{"type": "message_start", "message": {"role": "assistant"}}, *read_events("file")]
    result, sent, report = conversation(settings, events * 2, review=review)
    assert result == "verified"
    prompts = [m["message"] for m in sent if m["type"] == "prompt"]
    assert len(prompts) == 2 and "access[1]: Missing marker" in prompts[1]
    assert report["model_calls"] == 2
    assert [c["status"] for c in report["checks"]] == ["rejected", "accepted"]


def test_repair_needs_fresh_image_and_cannot_reset_limits(settings):
    events = [{"type": "message_start", "message": {"role": "assistant"}}, *read_events("file")]
    review = AsyncMock(side_effect=ValueError("invalid original"))
    with pytest.raises(ValueError, match="inspect evidence"):
        conversation(settings, events + events[-2:] * 2, review=review)
    assert review.await_count == 1
    settings.max_model_calls = 1
    with pytest.raises(pi_runtime.TaskBudgetExceeded):
        conversation(settings, events * 2, review=review)
    settings.max_model_calls = 5
    settings.max_tool_calls = 1
    with pytest.raises(pi_runtime.TaskBudgetExceeded):
        conversation(settings, [{"type": "tool_execution_start"}, *events] * 2, review=review)


def test_identical_rejection_stops_and_infrastructure_errors_do_not_prompt(settings):
    fail = AsyncMock(side_effect=ValueError("same incorrect candidate"))
    with pytest.raises(ValueError, match="same incorrect candidate"):
        conversation(settings, read_events("file") * 4, review=fail)
    assert fail.await_count == 2
    unavailable = AsyncMock(side_effect=RuntimeError("sandbox unavailable"))
    with pytest.raises(RuntimeError, match="sandbox unavailable"):
        conversation(settings, read_events("file") * 2, review=unavailable)
    unavailable.assert_awaited_once()


def test_reformatting_rejected_source_locators_does_not_extend_investigation(tmp_path, monkeypatch, settings):
    drawing = tmp_path / "test.pdf"
    drawing.write_bytes(b"original")
    output = tmp_path / "experiment"
    submissions = [b'{"access":[1],"plans":[]}', b'{ "plans": [], "access": [1] }',
                   b'{"access":[2]}']
    checked = []

    @asynccontextmanager
    async def create(*args, **kwargs):
        async def read(name):
            return PNG if name == "evidence.png" else submissions[len(checked)]

        yield SimpleNamespace(read=read)

    def validate(candidate):
        checked.append(candidate)
        raise ValueError("Expected original marker")

    async def run(executable, settings, sandbox, prompt, output, report, checkpoint, *, review, **kwargs):
        await drive_conversation(settings, read_events("file") * len(submissions), report, review=review)

    monkeypatch.setattr(pi_runtime, "drawing_sandbox", create)
    monkeypatch.setattr(pi_runtime, "pi_executable", lambda settings: "pi")
    monkeypatch.setattr(pi_runtime, "_run_pi", run)
    with pytest.raises(ValueError, match="Expected original marker"):
        asyncio.run(pi_runtime.run_experiment(drawing, output, "inspect", settings, validate_candidate=validate))
    checks = json.loads((output / "report.json").read_bytes())["checks"]
    assert len(checks) == len(checked) == 2
    assert checks[0]["candidate_sha256"] != checks[1]["candidate_sha256"]
    assert checks[0]["canonical_candidate_sha256"] == checks[1]["canonical_candidate_sha256"]


def test_standalone_pi_sees_the_experiment_deadline_before_each_request(settings):
    async def run():
        deadline = asyncio.get_running_loop().time() + 38
        report = {"tools": [], "model_calls": 0}
        check = {"type": "extension_ui_request", "method": "input", "id": "check", "title": "pv-sandbox",
                 "placeholder": json.dumps({"op": "model"})}
        _, sent = await drive_conversation(settings, [check, *read_events("file")], report, deadline=deadline)
        return json.loads(sent[1]["value"])["note"]

    note = asyncio.run(run())
    assert 0 < int(note.split("剩余时间 ")[1].split()[0]) <= 38
    assert "独立复跑" in note


def test_pi_commits_complete_turns_and_preserves_rejection_across_workers(settings, tmp_path):
    from unittest.mock import Mock

    progress = Mock()
    checkpoint = SimpleNamespace(root=tmp_path, save=AsyncMock(return_value={"workspace_sha256": "digest"}))
    model = {"type": "extension_ui_request", "method": "input", "id": "check", "title": "pv-sandbox",
             "placeholder": json.dumps({"op": "model"})}
    turn = [model, {"type": "message_start", "message": {"role": "assistant"}},
            {"type": "tool_execution_start"}, {"type": "turn_end", "message": {"stopReason": "toolUse"}}]
    review = AsyncMock(side_effect=ValueError("invalid source"))
    with pytest.raises(RuntimeError, match="before agent_settled"):
        conversation(settings, turn + read_events("file"), checkpoint=checkpoint, progress=progress, review=review)
    assert [call.args[0] for call in progress.reserve.call_args_list] == ["model_calls", "tool_calls"]
    first, rejected = progress.commit.call_args_list
    assert first.args == (tmp_path / "checkpoint.zip", [])
    assert first.kwargs == {"trials": []}
    checks = rejected.args[1]
    assert checks[0]["reason"] == "invalid source"
    report = {"tools": [], "model_calls": 1, "tool_calls": 1, "checks": list(checks)}
    with pytest.raises(ValueError, match="invalid source"):
        asyncio.run(drive_conversation(settings, read_events("file"), report, review=review))
    assert review.await_count == 2


def test_investigation_can_preview_without_ending_the_conversation_or_bypassing_review(settings):
    summary = {"mapping_id": "trial", "confirmed_strings": 2}
    tools = SimpleNamespace(invoke=AsyncMock(return_value={"content": [], "details": summary}))
    preview = {"type": "extension_ui_request", "method": "input", "id": "trial", "title": "pv-sandbox",
               "placeholder": json.dumps({"op": "professional", "name": "preview_association", "args": {}})}
    review = AsyncMock(return_value="replayed")
    result, sent, report = conversation(settings, [{"type": "tool_execution_start"}, preview, *read_events("file")],
                                        tools=tools, review=review)
    assert report["trials"] == [summary] and report["tool_calls"] == 1
    assert json.loads(sent[1]["value"])["details"] == summary
    assert result == "replayed"
    review.assert_awaited_once()
    with pytest.raises(ValueError, match="inspect"):
        conversation(settings, [preview, *read_events("wrong-image")], tools=tools)


@pytest.mark.parametrize("failed", [True, False])
def test_pi_sandbox_isolated_inputs_and_cleanup(settings, monkeypatch, failed):
    from pv_agent import pi_sandbox

    sandbox = SimpleNamespace(id="one", files=SimpleNamespace(write_file=AsyncMock()),
                              commands=SimpleNamespace(run=AsyncMock(return_value=SimpleNamespace(
                                  exit_code=0, error=None, logs=SimpleNamespace(stdout=[], stderr=[])))),
                              kill=AsyncMock(side_effect=RuntimeError("lost sandbox") if failed else None),
                              close=AsyncMock())
    create = AsyncMock(return_value=sandbox)
    monkeypatch.setattr(pi_sandbox.Sandbox, "create", create)
    record = {}

    async def run():
        async with pi_sandbox.drawing_sandbox(settings, b"pdf", "/inputs/drawing.pdf", record,
                                              references={"ref": ("/inputs/ref.pdf", b"ref")}) as workspace:
            await workspace.command("python analysis.py")

    if failed:
        with pytest.raises(RuntimeError, match="Sandbox cleanup failed"):
            asyncio.run(run())
    else:
        asyncio.run(run())
    assert create.await_args.kwargs["network_policy"].default_action == "deny"
    uploads = sandbox.files.write_file.await_args_list
    assert [call.args[0] for call in uploads] == ["/inputs/drawing.pdf", "/inputs/ref.pdf", "/inputs/engine.zip"]
    assert all(call.kwargs["mode"] == 444 for call in uploads)
    opts = sandbox.commands.run.await_args.kwargs["opts"]
    assert opts.uid == opts.gid == 65534
    assert opts.working_directory == "/workspace"
    assert record["cleanup"]["killed"] == (not failed)
    assert record["cleanup"]["closed"]
    sandbox.close.assert_awaited_once()


def test_station_tool_turn_commits_recovery_before_next_model_call(settings, tmp_path):
    from pv_agent.gateway import Gateway, client_for

    events = []
    gateway = Gateway(tmp_path, client_for(tmp_path), settings, None, lambda s, d: events.append((s, d)))
    checkpoint = SimpleNamespace(save=AsyncMock(return_value={"session_sha256": "digest"}))
    turn = {"type": "turn_end", "message": {"stopReason": "toolUse"}}
    with pytest.raises(RuntimeError, match="before agent_settled"):
        conversation(settings, [turn], checkpoint=checkpoint, gateway=gateway, budget=SimpleNamespace(root=tmp_path))
    checkpoint.save.assert_awaited_once()
    assert events == [("running", {"workspace_revision": 1, "checkpoint": "pi_turn"})]
    assert gateway.effective_revision == 0


def test_multimegabyte_draft_uses_staging_and_unprivileged_destination():
    from hashlib import sha256
    sandbox = AsyncMock()
    sandbox.commands.run.return_value = SimpleNamespace(
        exit_code=0, error=None, logs=SimpleNamespace(stdout=[], stderr=[]))
    content = "组件'007" * 260000
    path = "drafts/新版本 A.json"
    reply = asyncio.run(DrawingSandbox(sandbox, 30).operation(dict(op="write", path=path, content=content)))
    assert reply == {}
    staged = "/inputs/write-" + sha256(content.encode()).hexdigest()
    sandbox.files.write_file.assert_awaited_once_with(staged, content.encode(), mode=444)
    call = sandbox.commands.run.await_args
    assert call.args == (f"cat {staged} > '{path}'",)
    assert call.kwargs["opts"].uid == 65534


def test_pi_large_turn_and_agent_history_do_not_drop_checkpoint_or_next_event(settings):
    async def run():
        reader = asyncio.StreamReader(limit=16 * 1024 * 1024)
        history = [{"type": "image", "data": "a" * (1024 * 1024)}] * 17
        answer = {"role": "assistant", "stopReason": "toolUse"}
        events = [
            dict(type="message_end", message=answer),
            dict(type="turn_end", message=answer, toolResults=history),
            dict(type="agent_end", messages=history),
            dict(type="message_end", message=dict(role="assistant", stopReason="stop",
                                                 content=[dict(type="text", text="结束")])),
            dict(type="agent_settled", aborted=False),
        ]
        for event in events:
            reader.feed_data(json.dumps(event, separators=(",", ":")).encode() + b"\n")
        reader.feed_eof()
        process = SimpleNamespace(stdin=SimpleNamespace(write=lambda data: None, drain=AsyncMock()), stdout=reader)
        checkpoint = SimpleNamespace(save=AsyncMock(return_value={}))
        report = {"tools": [], "model_calls": 0}
        await pi_runtime._conversation(process, None, "test", settings, report, checkpoint)
        assert report["conclusion"] == "结束"
        assert checkpoint.save.await_count == 2

    asyncio.run(run())


def test_review_output_limit_is_distinct_from_invalid_evidence(settings):
    from pv_agent.review_json import ReviewTruncated

    events = [
        {"type": "message_end", "message": {"role": "assistant", "stopReason": "length"}},
        {"type": "agent_settled", "aborted": False},
    ]
    with pytest.raises(ReviewTruncated):
        conversation(settings, events, review_only=True)
