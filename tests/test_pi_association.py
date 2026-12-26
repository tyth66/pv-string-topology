import asyncio
from hashlib import sha256
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("opensandbox")
pytest.importorskip("pydantic_settings")

from pv_agent import pi_association
from pv_agent.association_review import ReviewIncomplete
from pv_agent.settings import AgentSettings
from pv_topology.contracts.association import associate
from pv_topology.contracts.device_snapshot import read_devices
from test_association import drawing, inverter
from test_device_snapshot import _payload


@pytest.fixture
def investigation():
    snapshot, _ = drawing({"A": [["S01"]]})
    snapshot.evidence.update(
        sources=[dict(uid="src", sha256=sha256(b"pdf").hexdigest()),
                 dict(uid="ref", sha256=sha256(b"dxf").hexdigest())],
        units=[dict(uid="u1", source_uid="src", page=2, layout=None, decision="extract"),
               dict(uid="u2", source_uid="ref", page=None, layout="Model", decision="extract")],
    )
    devices = read_devices(_payload([inverter("X", [[1, -2]])]), "819")
    return SimpleNamespace(
        original_files={"main.pdf": b"pdf", "other.dxf": b"dxf"}, snapshot=snapshot, devices=devices,
        mapping=associate(snapshot, devices, drawing_version="version"),
        run_id="one", drawing_version="version", review_checkpoint={},
        save_review=Mock(), save_experiment=Mock(return_value={"evidence.png": {"sha256": "digest"}}),
    )


def test_complete_native_model_table_requires_original_verifier_without_an_experiment(investigation, monkeypatch):
    locator = dict(unit_uid="u1", code_word=3, model_words=[4, 5])
    candidate = dict(code="A", text="model", locator=locator)
    verified = {"A": dict(locator, model="verified model", evidence_uid="A")}
    monkeypatch.setattr(pi_association, "model_candidates", lambda *_: [candidate])
    verifier = Mock(return_value=verified)
    monkeypatch.setattr(pi_association, "verify_models", verifier)
    settings = AgentSettings(_env_file=None)
    assert asyncio.run(pi_association.investigate(investigation, settings)) == {"inverter_models": verified}
    verifier.assert_called_once_with(investigation.snapshot, investigation.original_files, [locator])
    investigation.save_experiment.assert_not_called()
    verifier.side_effect = ValueError("Original PDF digest mismatch")
    with pytest.raises(ValueError, match="digest mismatch"):
        asyncio.run(pi_association.investigate(investigation, settings))
    investigation.snapshot.topology["inverters"].append(dict(investigation.snapshot.topology["inverters"][0], uid="B"))
    second = dict(candidate, code="B", locator=dict(locator, code_word=6, model_words=[5, 7]))
    monkeypatch.setattr(pi_association, "model_candidates", lambda *_: [candidate, second])
    runner = AsyncMock(side_effect=ReviewIncomplete("requires investigation"))
    monkeypatch.setattr(pi_association, "run_experiment", runner)
    with pytest.raises(ReviewIncomplete, match="requires investigation"):
        asyncio.run(pi_association.investigate(investigation, settings))
    runner.assert_awaited_once()


def test_pi_replays_only_frozen_inputs_and_rechecks_original_on_resume(investigation, monkeypatch):
    settings = AgentSettings(_env_file=None)

    async def experiment(source, output, prompt, settings, *, references, validate_candidate, tools, progress, resume_from):
        assert source.read_bytes() == b"pdf"
        assert references["ref"] == ("/inputs/ref0.dxf", b"dxf")
        assert json.loads(references["case"][1])["units"][0]["page"] == 2
        assert json.loads(references["devices"][1])[0]["id"] == "X"
        assert "topology" in json.loads(references["station"][1])
        output.mkdir()
        validate_candidate({"models": []})
        return {"model_calls": 4}

    runner = AsyncMock(side_effect=experiment)
    verifier = Mock(return_value={})
    monkeypatch.setattr(pi_association, "run_experiment", runner)
    monkeypatch.setattr(pi_association, "verify_models", verifier)
    assert asyncio.run(pi_association.investigate(investigation, settings)) == {"inverter_models": {}}
    investigation.review_checkpoint = investigation.save_review.call_args.args[0]
    asyncio.run(pi_association.investigate(investigation, settings))
    assert verifier.call_count == 2
    runner.assert_awaited_once()
    investigation.save_experiment.assert_called_once()
    investigation.devices = read_devices(_payload([inverter("X", [[-1, 2]])]), "819")
    asyncio.run(pi_association.investigate(investigation, settings))
    assert runner.await_count == 2
    investigation.original_files["main.pdf"] = b"changed"
    with pytest.raises(ReviewIncomplete, match="Original"):
        asyncio.run(pi_association.investigate(investigation, settings))
    assert runner.await_count == 2


def test_replayed_script_has_no_mapping_authority(investigation, monkeypatch):
    async def forged(source, output, *args, **kwargs):
        output.mkdir()
        kwargs["validate_candidate"]({"models": [], "inverter_scopes": [{"device_ids": ["X"]}]})
        return {"model_calls": 1}

    monkeypatch.setattr(pi_association, "run_experiment", forged)
    with pytest.raises(ReviewIncomplete, match="Expected only .*locators, got .*inverter_scopes"):
        asyncio.run(pi_association.investigate(investigation, AgentSettings(_env_file=None)))
    investigation.save_review.assert_not_called()
    investigation.save_experiment.assert_not_called()


def test_investigation_budget_cannot_publish_a_partial_mapping(investigation, monkeypatch):
    from pv_agent.budget import TaskBudgetExceeded

    exhausted = TaskBudgetExceeded("model_calls", limit=5, used=5, detail="Pi model budget exceeded")
    monkeypatch.setattr(pi_association, "run_experiment", AsyncMock(side_effect=exhausted))
    with pytest.raises(ReviewIncomplete, match="budget exceeded"):
        asyncio.run(pi_association.investigate(investigation, AgentSettings(_env_file=None)))
    investigation.save_review.assert_not_called()
    investigation.save_experiment.assert_not_called()


def test_investigation_rejects_incomplete_or_forged_checkpoints(investigation, monkeypatch):
    async def experiment(source, output, prompt, settings, *, references, validate_candidate, tools, progress, resume_from):
        output.mkdir()
        validate_candidate({"models": [], "plans": [], "access": []})
        return {"model_calls": 1}

    settings = AgentSettings(_env_file=None)
    runner = AsyncMock(side_effect=experiment)
    monkeypatch.setattr(pi_association, "run_experiment", runner)
    asyncio.run(pi_association.investigate(investigation, settings))
    state = investigation.save_review.call_args.args[0]
    for bad in (dict(state, inverter_scopes=[]), {k: v for k, v in state.items() if k != "plans"}):
        investigation.review_checkpoint = bad
        with pytest.raises(ReviewIncomplete, match="checkpoint"):
            asyncio.run(pi_association.investigate(investigation, settings))
    runner.assert_awaited_once()
    investigation.save_review.assert_called_once()


def test_new_evidence_source_drives_dispatch_submission_and_replay(investigation, monkeypatch):
    context = investigation
    context.original_files.pop("main.pdf")
    context.snapshot.evidence["sources"].pop(0)
    context.snapshot.evidence["units"].pop(0)
    context.snapshot.evidence["units"][0]["kind"] = "layout"
    assert not pi_association.has_work(context)
    locator = {"unit_uid": "u2"}
    checked = []

    def prepare(ctx):
        def verify(rows):
            checked.append(rows)
            if rows != [locator]:
                raise ValueError("Expected the original reference")
            return {"reviews": [{"unit_uids": [rows[0]["unit_uid"]]}]}

        return [{"locator": locator}], verify

    source = pi_association.EvidenceSource(lambda ctx: any(u["kind"] == "layout" for u in ctx.snapshot.evidence["units"]),
                                           prepare, "references", "locator", "核对原图")
    monkeypatch.setitem(pi_association.SOURCES, "reference", source)
    assert pi_association.has_work(context)

    async def experiment(source, output, prompt, settings, *, references, validate_candidate, tools, progress, resume_from):
        assert source.suffix == ".dxf" and source.read_bytes() == b"dxf"
        case = json.loads(references["case"][1])
        key = case["evidence_types"]["reference"]["targets"]
        item, = case[key]
        output.mkdir()
        validate_candidate({"reference": [item["locator"]]})
        return {"model_calls": 1}

    runner = AsyncMock(side_effect=experiment)
    monkeypatch.setattr(pi_association, "run_experiment", runner)
    settings = AgentSettings(_env_file=None)
    facts = asyncio.run(pi_association.investigate(context, settings))
    assert facts["reviews"] == [{"unit_uids": ["u2"]}]
    context.review_checkpoint = context.save_review.call_args.args[0]
    assert "reviews" not in context.review_checkpoint
    assert asyncio.run(pi_association.investigate(context, settings)) == facts
    assert checked == [[locator], [locator]]
    runner.assert_awaited_once()


def test_ambiguous_observation_ownership_is_rejected():
    verifiers = {"a": lambda rows: {"orders": [1]}, "b": lambda rows: {"orders": [2]}}
    with pytest.raises(ValueError, match="Conflicting evidence.*orders"):
        pi_association._verify({"a": [{}], "b": [{}]}, verifiers)


def test_timeout_reports_the_actual_investigation_limit(investigation, monkeypatch):
    settings = AgentSettings(_env_file=None, task_timeout_seconds=780)
    monkeypatch.setattr(pi_association, "run_experiment", AsyncMock(side_effect=TimeoutError()))
    with pytest.raises(ReviewIncomplete, match="timed out: experiment limit 780s"):
        asyncio.run(pi_association.investigate(investigation, settings))
    investigation.save_review.assert_not_called()
    investigation.save_experiment.assert_not_called()


def test_reclaimed_investigation_restores_only_the_committed_turn_and_charges_inflight_calls(
    investigation, monkeypatch,
):
    context = investigation
    archive = {}

    def store(path):
        data = path.read_bytes()
        digest = sha256(data).hexdigest()
        archive[digest] = data
        return digest

    context.save_workspace = store
    context.restore_workspace = lambda digest, path: path.write_bytes(archive[digest])
    attempts = []

    async def run(source, output, prompt, settings, *, validate_candidate, tools, progress, resume_from, references):
        output.mkdir()
        attempts.append(output)
        if len(attempts) == 1:
            assert resume_from is None
            progress.reserve("model_calls")
            progress.reserve("tool_calls")
            (output / "checkpoint.zip").write_bytes(b"session and workspace")
            progress.commit(output / "checkpoint.zip", [], trials=[{"mapping_id": "trial"}])
            progress.reserve("model_calls")
            raise ConnectionError("worker lost")
        assert not attempts[0].exists()
        assert (resume_from / "checkpoint.zip").read_bytes() == b"session and workspace"
        assert progress.state["model_calls"] == 2 and progress.state["tool_calls"] == 1
        assert progress.state["trials"] == [{"mapping_id": "trial"}]
        progress.reserve("model_calls")
        validate_candidate({"plans": []})
        return {"model_calls": 3}

    monkeypatch.setattr(pi_association, "run_experiment", run)
    settings = AgentSettings(_env_file=None, max_model_calls=3)
    with pytest.raises(ConnectionError, match="worker lost"):
        asyncio.run(pi_association.investigate(context, settings))
    context.save_experiment.assert_not_called()
    context.review_checkpoint = context.save_review.call_args.args[0]
    assert asyncio.run(pi_association.investigate(context, settings)) == {"inverter_models": {}}
    assert context.save_review.call_args.args[0]["model_calls"] == 3
    context.review_checkpoint = context.save_review.call_args.args[0]
    asyncio.run(pi_association.investigate(context, settings))
    assert len(attempts) == 2


@pytest.mark.parametrize("limit, expected_runs", [(0, 1), (1, 2)])
def test_timeout_recovery_uses_same_budget_and_only_configured_windows(
    investigation, monkeypatch, limit, expected_runs,
):
    settings = AgentSettings(_env_file=None, recovery_max_attempts=limit, task_timeout_seconds=30)
    investigation.save_workspace = Mock(return_value="digest")
    investigation.restore_workspace = Mock()
    rounds = []
    clock = Mock(return_value=100)
    monkeypatch.setattr(pi_association, "time", clock)

    async def timeout(source, output, prompt, config, *, progress, resume_from, **kwargs):
        rounds.append(progress.state["round"])
        assert progress.state["model_calls"] == len(rounds) - 1
        assert (resume_from is None) == (len(rounds) == 1)
        progress.reserve("model_calls")
        if len(rounds) == 1:
            progress.commit(output / "checkpoint.zip", [{"stage": "coverage", "status": "rejected", "reason": "gap"}], trials=[])
        else:
            assert progress.state["checks"][0]["reason"] == "gap"
        clock.return_value += config.task_timeout_seconds
        raise TimeoutError("deadline reached")

    monkeypatch.setattr(pi_association, "run_experiment", timeout)
    with pytest.raises(ReviewIncomplete, match="timed out"):
        asyncio.run(pi_association.investigate(investigation, settings))
    assert rounds == list(range(expected_runs))
    assert investigation.restore_workspace.call_count == limit
    investigation.save_experiment.assert_not_called()


@pytest.mark.parametrize("counter", ["model_calls", "tool_calls"])
def test_redelivery_cannot_reopen_spent_calls(investigation, monkeypatch, counter):
    settings = AgentSettings(_env_file=None, max_model_calls=1, max_tool_calls=1)

    async def interrupted(*args, progress, **kwargs):
        progress.reserve(counter)
        raise ConnectionError("interrupted")

    runner = AsyncMock(side_effect=interrupted)
    monkeypatch.setattr(pi_association, "run_experiment", runner)
    with pytest.raises(ConnectionError):
        asyncio.run(pi_association.investigate(investigation, settings))
    investigation.review_checkpoint = investigation.save_review.call_args.args[0]
    with pytest.raises(ReviewIncomplete, match="budget exceeded"):
        asyncio.run(pi_association.investigate(investigation, settings))
    runner.assert_awaited_once()
    investigation.save_experiment.assert_not_called()


def test_early_provider_timeout_does_not_grant_an_extra_investigation_window(investigation, monkeypatch):
    settings = AgentSettings(_env_file=None, task_timeout_seconds=30, recovery_max_attempts=1)
    investigation.save_workspace = Mock(return_value="digest")
    investigation.restore_workspace = Mock()

    async def timeout(*args, progress, **kwargs):
        progress.commit(args[1] / "checkpoint.zip", [], trials=[])
        raise TimeoutError("provider connection")

    runner = AsyncMock(side_effect=timeout)
    monkeypatch.setattr(pi_association, "run_experiment", runner)
    with pytest.raises(ReviewIncomplete, match="provider connection"):
        asyncio.run(pi_association.investigate(investigation, settings))
    runner.assert_awaited_once()
    investigation.restore_workspace.assert_not_called()


def test_case_exposes_unresolved_paths_and_active_counts_without_deciding_identity(investigation):
    context = investigation
    context.devices = read_devices(_payload([inverter("Y", [[2, -1]]), inverter("X", [[-1, 2, 3]])]), "819")
    context.mapping = associate(context.snapshot, context.devices, drawing_version="version")
    _, _, refs, _, _ = pi_association._inputs(context)
    findings = json.loads(refs["case"][1])["findings"]
    assert findings["drawing_minus_active"] == -2
    assert findings["inverters"]["A"]["device_active_counts"] == {"X": 2, "Y": 1}
    assert findings["inverters"]["A"]["drawing_count"] == 1
    gap = findings["strings"]["A-1"]
    assert gap["original_code"] == "S01" and gap["status"] == "candidate"
    assert gap["device_candidates"] == ["X-s2", "Y-s2"]
    assert gap["evidence_refs"] == context.mapping["strings"]["A-1"]["evidence_refs"]
    assert "findings" not in context.mapping


def test_findings_keep_confirmed_mppt_discrepancy_separate_from_identity():
    from pv_topology.tools.comparison import association_findings

    snapshot, obs = drawing({"A": [["S01", "S02"]]})
    devices = read_devices(_payload([inverter("A", [[1], [-2, 3]])]), "819")
    mapping = associate(snapshot, devices, drawing_version="v1", observations=obs)
    findings = association_findings(snapshot, devices, mapping)
    assert findings["drawing_minus_active"] == 0
    assert set(findings["strings"]) == {"A-2"}
    gap = findings["strings"]["A-2"]
    assert gap["status"] == "confirmed" and gap["device_string_id"] == "A-s3"
    assert gap["drawing_mppt_no"] == 1 and gap["device_mppt_no"] == 2
    assert gap["mppt_check"] == "different"
