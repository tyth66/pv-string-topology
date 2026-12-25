"""Reproduction of submitted facts, independent of the original program's working files."""
import asyncio
from contextlib import asynccontextmanager
import json
from unittest.mock import AsyncMock, Mock

import pytest

from pv_agent.fact_baseline import freeze_baseline
from pv_topology.contracts.facts import parse_replay_output
from pv_topology.workflow.fact_validation import DrawingInventory, validate
from test_drawing_facts import explain_access, original_review, read_drawing
from test_minimal_pipeline import wiring_pdf

MEMBERS = "/relations/R1/membership"
ORDER = "/relations/R1/order"


def candidate(path):
    wiring_pdf(path)
    inventory = DrawingInventory.from_bytes(path.read_bytes())
    doc = read_drawing(path, inventory.inventory_id)
    explain_access(doc)
    doc["computations"] = [
        dict(id="calc", archive="scripts", argv=["python", "analysis.py", "a b"], lock="sandbox",
             inputs=["drawing.pdf"], outputs=["computed.json"], fact_paths=[MEMBERS, ORDER])
    ]
    return inventory, doc


def test_declarations_cannot_reference_outputs_or_metadata(tmp_path):
    inventory, doc = candidate(tmp_path / "drawing.pdf")
    for changes in (dict(inputs=["facts.json"]), dict(fact_paths=["/schema"]), dict(outputs=["../out.json"]),
                    dict(fact_paths=[MEMBERS, MEMBERS]), dict(fact_paths=["/relations/R1/basis"]),
                    dict(argv=["python", "-c", "1"]), dict(archive="result.zip"), dict(lock="unknown")):
        raw = json.dumps(dict(doc, computations=[dict(doc["computations"][0], **changes)]))
        assert "INVALID_COMPUTATION" in validate(raw, context=inventory).blocking, changes


@pytest.fixture
def experiment(tmp_path, monkeypatch):
    pytest.importorskip("opensandbox")
    from pv_agent import fact_replay
    from pv_agent.pi_booklet import BookletTools

    path = tmp_path / "drawing.pdf"
    inventory, doc = candidate(path)
    gateway = Mock(delivery=None)
    from pv_agent.settings import AgentSettings

    gateway.settings = AgentSettings(_env_file=None, sandbox_image="test-image")
    gateway._bound_task.return_value = "job"
    gateway.available.return_value = []
    tools = BookletTools(gateway, Mock(), [], path, tmp_path, None)
    workspace = AsyncMock()
    workspace.snapshot.return_value = b"only .py files"
    output = {MEMBERS: ["M2", "M1"], ORDER: ["M1", "M2"]}
    runs = []

    @asynccontextmanager
    async def clean(settings, data, source, record, *, references):
        assert references["inventory"][0] == "/inputs/inventory.json"
        assert source == "/inputs/drawing.pdf" and data == path.read_bytes()
        workspace.suspend.assert_awaited()
        record.update(id="fresh", engine_sha256="engine")
        replay = AsyncMock()
        replay.command.side_effect = [(0, "dependency-list"), (0, "")]
        replay.read.return_value = json.dumps(output).encode()
        runs.append(replay)
        yield replay

    monkeypatch.setattr(fact_replay, "drawing_sandbox", clean)

    def submit():
        workspace.read.return_value = json.dumps(doc).encode()
        result = asyncio.run(tools.invoke("drawing_facts", {"action": "replay"}, workspace))
        assert "error" not in result, result
        assert not gateway.delivery
        return json.loads(result["content"][0]["text"])

    return inventory, doc, output, runs, submit


def test_pi_replay_then_trusted_freeze(experiment, tmp_path):
    inventory, doc, _, runs, submit = experiment
    report = submit()
    assert "replay" in report["checked"] and not any(i["severity"] == "blocking" for i in report["issues"])
    run, = runs
    run.restore.assert_awaited_once_with(b"only .py files")
    assert run.command.await_args.args == ("python analysis.py 'a b'",)
    from pv_agent.pi_sandbox import MAX_FACT_FILE
    run.read.assert_awaited_once_with("computed.json", limit=MAX_FACT_FILE)
    folder = tmp_path / "fact-replays" / report["replay_id"]
    review = original_review(tmp_path, inventory, doc, "job", replay_id=report["replay_id"])

    def freeze(task="job", observation=review):
        return freeze_baseline(tmp_path / "trusted" / "baseline.json", json.dumps(doc), context=inventory,
                               task_id=task, review=observation, replay_dir=folder)

    with pytest.raises(ValueError, match="SOURCE_REVIEW_REQUIRED"):
        freeze(observation=None)
    with pytest.raises(ValueError, match="REPLAY_BINDING"):
        freeze(task="other")
    receipt = freeze()
    assert receipt["replay_id"] == report["replay_id"]
    saved = tmp_path / "trusted" / "fact-replays" / report["replay_id"]
    assert (saved / "scripts.tar.gz").read_bytes() == b"only .py files"
    doc["relations"].reverse()
    assert freeze() == receipt
    doc["objects"][-1]["original_code"] = "changed"
    with pytest.raises(ValueError, match="REPLAY_BINDING"):
        freeze()
    doc["objects"][-1]["original_code"] = "Q1-01"
    (folder / "scripts.tar.gz").write_bytes(b"modified")
    with pytest.raises(ValueError, match="REPLAY_CORRUPTED"):
        freeze()
    from pv_agent.fact_replay import replay_archive
    result = asyncio.run(replay_archive(Mock(sandbox_image="test-image"), inventory, json.dumps(doc),
                                        task_id="job", folder=saved, budget=Mock()))
    assert result["replay_id"] == report["replay_id"] and len(runs) == 2
    with pytest.raises(RuntimeError, match="environment"):
        asyncio.run(replay_archive(Mock(sandbox_image="other"), inventory, json.dumps(doc),
                                   task_id="job", folder=saved, budget=Mock()))
    runs[-1].restore.assert_not_awaited()


@pytest.mark.parametrize(("bad", "code"), [
    ({MEMBERS: ["M1", "M2"], ORDER: ["M2", "M1"]}, "REPLAY_MISMATCH"),
    ({MEMBERS: ["M2", "M1"]}, "REPLAY_FIELDS"),
    ({MEMBERS: ["M1", "M2"], ORDER: ["M1", "M2"], "extra": 1}, "REPLAY_FIELDS"),
])
def test_discrepancies_are_not_receipts(experiment, tmp_path, bad, code):
    _, _, out, _, submit = experiment
    out.clear()
    out.update(bad)
    report = submit()
    issue, = [i for i in report["issues"] if i["severity"] == "blocking"]
    assert issue["code"] == code and issue["targets"] == ["calc"]
    assert "replay_id" not in report
    if code == "REPLAY_MISMATCH":
        assert issue["fields"] == [ORDER] and issue["observed"] == ["M2", "M1"]
    assert not (tmp_path / "fact-replays").exists()


def test_failed_preflight_never_runs_a_program(experiment):
    _, doc, _, runs, submit = experiment
    doc["relations"][0]["edges"].clear()
    assert "SERIES_EDGE_MISMATCH" in {i["code"] for i in submit()["issues"]}
    assert not runs


@pytest.mark.parametrize("output", [b'{"p": 1, "p": 2}', b'{"p": NaN}', b'{"p": 1e999}', b'[]'])
def test_invalid_output_document_is_rejected(output):
    with pytest.raises(ValueError):
        parse_replay_output(output)


def test_each_program_has_a_fresh_workspace(experiment):
    _, doc, _, runs, submit = experiment
    doc["computations"].append(dict(doc["computations"][0], id="second", argv=["python", "other.py"]))
    assert "replay_id" in submit()
    first, second = runs
    assert first is not second
    assert second.command.await_args.args == ("python other.py",)


def test_count_cannot_be_replaced_by_a_boolean(experiment):
    _, doc, out, _, submit = experiment
    count = "/objects/S1/declared_module_count"
    doc["computations"][0]["fact_paths"].append(count)
    out[count] = True
    report = submit()
    assert any(i["code"] == "REPLAY_MISMATCH" and i["fields"] == [count] for i in report["issues"])


def test_real_sandbox_replays_original_pdf_without_working_answers(tmp_path):
    import os
    import shutil
    domain = os.environ.get("PV_TEST_PI_SANDBOX_DOMAIN")
    if not domain:
        pytest.skip("Pi integration sandbox not configured")
    pytest.importorskip("opensandbox")
    from pv_agent.pi_booklet import BookletTools
    from pv_agent.fact_replay import replay_archive
    from pv_agent.pi_sandbox import drawing_sandbox
    from pv_agent.pi_workspace import Workspace
    from pv_agent.settings import AgentSettings

    path = tmp_path / "drawing.pdf"
    inventory, doc = candidate(path)
    gateway = Mock(delivery=None)
    gateway.settings = AgentSettings(_env_file=None, sandbox_domain=domain, task_timeout_seconds=120)
    gateway._bound_task.return_value = "job"
    gateway.available.return_value = []
    tools = BookletTools(gateway, Mock(), [], path, tmp_path, None)
    files = {
        "facts.json": json.dumps(doc),
        "computed.json": "stale output",
        "members.py": """import pymupdf
def members():
    with pymupdf.open('/inputs/drawing.pdf') as pdf:
        drawings = pdf[0].get_drawings()
        wire = drawings[-1]['rect']
        return ['M' + str(d['seqno'] + 1) for d in drawings if d['items'][0][0] == 're'
                and wire.x0 < d['rect'].x0 < wire.x1 and d['rect'].y0 < wire.y0 < d['rect'].y1]
""",
        "analysis.py": """import json, sys
from pathlib import Path
from members import members
assert sys.argv[1:] == ['a b']
assert not Path('facts.json').exists() and not Path('computed.json').exists()
order = members()
Path('computed.json').write_text(json.dumps({
    '/relations/R1/membership': order[::-1], '/relations/R1/order': order
}))
""",
    }

    def create(record):
        return drawing_sandbox(gateway.settings, inventory.source, "/inputs/drawing.pdf", record)

    async def run():
        async with Workspace(create, [], 120) as workspace:
            for name, content in files.items():
                assert await workspace.operation(dict(op="write", path=name, content=content)) == {}
            result = await tools.invoke("drawing_facts", {"action": "replay"}, workspace)
            assert "error" not in result, result
            report = json.loads(result["content"][0]["text"])
            assert "replay_id" in report, report["issues"]
            assert await workspace.read("computed.json") == b"stale output"
            return report

    report = asyncio.run(run())
    receipt = freeze_baseline(tmp_path / "trusted" / "baseline.json", files["facts.json"], context=inventory,
                              task_id="job", review=original_review(tmp_path, inventory, doc, "job", replay_id=report["replay_id"]),
                              replay_dir=tmp_path / "fact-replays" / report["replay_id"])
    assert receipt["replay_id"] == report["replay_id"]
    shutil.rmtree(tmp_path / "fact-replays")
    saved = tmp_path / "trusted" / "fact-replays" / receipt["replay_id"]
    repeated = asyncio.run(replay_archive(gateway.settings, inventory, files["facts.json"],
                                          task_id="job", folder=saved, budget=Mock()))
    assert repeated["replay_id"] == receipt["replay_id"]


def test_declared_source_tree_controls_clean_replay(experiment):
    inventory, doc, _, runs, submit = experiment
    job, = doc["computations"]
    job["argv"][1] = "chosen/run.py"
    doc["scripts"] = ["chosen/run.py", "chosen/lib/panels.py"]
    report = validate(json.dumps(doc), context=inventory)
    assert report.blocking == ["REPLAY_REQUIRED"]
    doc["scripts"].reverse()
    assert validate(json.dumps(doc), context=inventory).facts_digest == report.facts_digest
    for invalid in (["other.py"], ["chosen/run.py", "chosen/run.py"], ["chosen/run.py", "scratch.json"],
                    ["chosen/run.py", "../secret.py"], ["chosen/run.py", "/inputs/old.py"],
                    ["chosen/run.py", "chosen/../lib.py"], ["chosen/run.py", "chosen//lib.py"]):
        doc["scripts"] = invalid
        assert "INVALID_SCRIPT_SELECTION" in {i["code"] for i in submit()["issues"]}
    doc["scripts"] = []
    assert "INVALID_FACTS" in validate(json.dumps(doc), context=inventory).blocking
    doc["scripts"] = ["chosen/run.py"]
    doc["computations"] = []
    assert "INVALID_SCRIPT_SELECTION" in validate(json.dumps(doc), context=inventory).blocking
    assert not runs


def test_pi_can_compare_trial_outputs_without_facts_or_engine(tmp_path):
    pytest.importorskip("opensandbox")
    from pv_agent.pi_booklet import BookletTools

    gateway = Mock(delivery=None)
    gateway.available.return_value = []
    tools = BookletTools(gateway, Mock(), [], tmp_path / "drawing.pdf", tmp_path, None)
    workspace = AsyncMock()
    left = {MEMBERS: ["M2", "M1"], ORDER: ["M2", "M1"], "/evidence/E1/seqnos": [4, 7],
            "/objects/S1/original_code": "S1"}
    right = {MEMBERS: ["M1", "M2"], ORDER: ["M1", "M2"], "/evidence/E1/seqnos": [7, 4],
             "/objects/S1/declared_module_count": 2}
    outputs = {"trials/a.json": left, "trials/b.json": right}
    workspace.read.side_effect = lambda path, *, limit: json.dumps(outputs[path]).encode()
    request = dict(action="compare", left="trials/a.json", right="trials/b.json")

    def compare(**changes):
        return asyncio.run(tools.invoke("drawing_facts", dict(request, **changes), workspace))

    reply = compare()
    assert "error" not in reply, reply
    result = json.loads(reply["content"][0]["text"])
    assert result == dict(unchanged=2, removed={"/objects/S1/original_code": "S1"},
                          added={"/objects/S1/declared_module_count": 2},
                          changed={ORDER: dict(left=["M2", "M1"], right=["M1", "M2"])})
    assert not list(tmp_path.iterdir())
    workspace.read.reset_mock()
    for path in ("../secret.json", "/inputs/case.json", "trials/a.py"):
        assert "error" in compare(right=path)
    override = dict(action="replay", scripts=["scratch.py"])
    assert "error" in asyncio.run(tools.invoke("drawing_facts", override, workspace))
    workspace.read.assert_not_awaited()
    right["/relations/R1/unknown"] = "x"
    assert "error" in compare()
    workspace.snapshot.assert_not_awaited()
    gateway._bound_task.assert_not_called()


def test_selected_scripts_are_reproducible_and_exclude_unused_trials(tmp_path, monkeypatch):
    import io
    import tarfile
    pytest.importorskip("opensandbox")
    from pv_agent import fact_replay
    from pv_agent.settings import AgentSettings
    from pv_topology.workspace.fact_replay import load_replay

    inventory, doc = candidate(tmp_path / "drawing.pdf")
    doc["computations"][0]["argv"][1] = "route/main.py"
    doc["scripts"] = ["route/main.py", "route/helpers.py"]
    files = {"route/main.py": b"import helpers", "other.py": b"unused", "facts.json": b"stale"}
    workspace = AsyncMock()

    async def read(name):
        if name not in files:
            raise ValueError(f"missing {name}")
        return files[name]

    workspace.read.side_effect = read

    @asynccontextmanager
    async def clean(settings, data, source, record, *, references):
        assert references["inventory"][0] == "/inputs/inventory.json"
        record.update(engine_sha256="engine")
        sandbox = AsyncMock()
        sandbox.command.side_effect = [(0, "packages"), (0, "")]
        sandbox.read.return_value = json.dumps({MEMBERS: ["M2", "M1"], ORDER: ["M1", "M2"]}).encode()
        yield sandbox
        assert sandbox.command.await_args.args == ("python route/main.py 'a b'",)

    monkeypatch.setattr(fact_replay, "drawing_sandbox", clean)

    def replay():
        return asyncio.run(fact_replay.replay_facts(AgentSettings(_env_file=None), workspace, inventory,
                                                     json.dumps(doc), task_id="job", output=tmp_path, budget=Mock()))

    failed = replay()
    assert "replay_id" not in failed
    assert any(i["code"] == "REPLAY_SCRIPT_UNAVAILABLE" and i["targets"] == ["route/helpers.py"]
               for i in failed["issues"])
    workspace.suspend.assert_not_awaited()
    files["route/helpers.py"] = b"members = []"
    total = sum(len(files[name]) for name in doc["scripts"])
    with monkeypatch.context() as limits:
        for limit, reason in ((total - 1, "Selected sources"), (total, "Archive")):
            limits.setattr(fact_replay, "MAX_WORKSPACE", limit)
            failed = replay()
            issue, = [i for i in failed["issues"] if i["code"] == "REPLAY_SCRIPTS_TOO_LARGE"]
            assert issue["reason"].startswith(reason) and "replay_id" not in failed
            workspace.suspend.assert_not_awaited()
    accepted = replay()["replay_id"]
    _, data = load_replay(tmp_path / "fact-replays" / accepted)
    with tarfile.open(fileobj=io.BytesIO(data)) as scripts:
        assert scripts.getnames() == sorted(doc["scripts"])
        assert {name: scripts.extractfile(name).read() for name in scripts.getnames()} == {
            key: files[key] for key in doc["scripts"]}
    doc["scripts"].reverse()
    files["other.py"] = b"changed trial"
    assert replay()["replay_id"] == accepted
    files["route/helpers.py"] = b"members = ['M1']"
    assert replay()["replay_id"] != accepted
    workspace.snapshot.assert_not_awaited()


def test_experiment_diff_is_symmetric_for_coordinates_and_strict_for_counts():
    from pv_topology.workflow.fact_replay import compare_outputs

    count = "/objects/S~11/declared_module_count"
    box = "/evidence/E1/bbox"
    edges = "/relations/R1/edges"
    first = json.dumps({count: 2, box: [0, 0, 80, 40], edges: [["M1", "M2"], ["M2", "M3"]]})
    second = json.dumps({count: 2.0, box: [0., 0., 80., 40.], edges: [["M2", "M3"], ["M1", "M2"]]})
    for a, b in [(first, second), (second, first)]:
        result = compare_outputs(a, b)
        assert result["unchanged"] == 2 and list(result["changed"]) == [count]
    with pytest.raises(ValueError, match="Unknown computation fact path"):
        compare_outputs(first, '{"/objects/S~2/declared_module_count": 1}')
