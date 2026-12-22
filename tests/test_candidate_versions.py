"""Candidate inventory, original-evidence selection, A/B/A reuse and final freeze."""

from pathlib import Path
import re
import tempfile
from uuid import uuid4

import pytest
pytest.importorskip("pydantic_settings")

from pv_topology import tools
from pv_topology.tools import candidate_versions as versions
from pv_topology.workspace.artifacts import ArtifactCache
from pv_topology.workspace.io import read_json
from test_minimal_pipeline import wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "synthetic visible string"}


def _booklet(root: Path):
    wiring_pdf(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": dict(WIRING)})
    return store, task, meta["source_ref"]


def _correction(route_id: str, reference: dict, mppt: str, terminal: str) -> dict:
    return {
        "type": "electrical",
        "region_id": "P1-R1",
        "route_id": route_id,
        "inverter_id": "INV-A",
        "mppt": mppt,
        "terminal": terminal,
        "basis": "synthetic device labels",
        "source_ref": reference,
    }


def _build_candidate(store, task, config, trial_id, *, expected="completed"):
    candidate_id = tools.merge_regions(store, task, {"P1-R1": trial_id}, config)["candidate_id"]
    tools.match_candidate(store, task, candidate_id)
    tools.compile_candidate(store, task, candidate_id)
    assert tools.validate_candidate(store, task, candidate_id)["status"] == expected
    return candidate_id


def _fixture(tmp_path):
    store, task, reference = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    configs = {
        name: {**config, "corrections": [_correction(route_id, reference, f"MPPT{index}", f"PV{index}")]}
        for index, name in enumerate(("a", "b", "c"), 1)
    }
    candidates = {name: _build_candidate(store, task, cfg, trial) for name, cfg in configs.items()}
    return store, task, reference, config, trial, configs, candidates


def test_a_b_a_reuses_shared_trial_and_candidate_snapshots(tmp_path):
    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    a, b = candidates["a"], candidates["b"]
    directory = store.task_directory(task)
    assert (directory / "trials" / trial).is_dir()

    listed = versions.list_candidates(store, task)
    assert set(listed["valid_candidate_ids"]) == set(candidates.values())
    diff = versions.diff_candidates(store, task, a, b)
    assert diff["changed"] is True
    assert any("mppt" in item["fields"] for item in diff["connections"]["changed"])
    assert all("string_uid" in item and "string_id" not in item
               for item in diff["connections"]["changed"])
    assert diff["inputs"]["evidence_changed"] is False

    assert tools.commit_candidate(store, task, a)["status"] == "completed"
    assert tools.commit_candidate(store, task, b)["status"] == "completed"
    assert tools.commit_candidate(store, task, a)["status"] == "completed"
    assert (directory / "trials" / trial).is_dir()
    assert all((directory / "candidates" / candidate_id).is_dir() for candidate_id in candidates.values())
    with pytest.raises(ValueError, match="evidence-backed selection"):
        versions.require_candidate_selection(store, task, a)

    selection = versions.select_candidate(
        store, task, a, rationale="A matches the clearer original electrical labels", evidence_refs=[reference])
    assert versions.require_candidate_selection(store, task, a)["selection_digest"] == selection["selection_digest"]
    with pytest.raises(ValueError, match="does not match"):
        versions.require_candidate_selection(store, task, b)


def test_candidate_stage_raw_digest_detects_tampering(tmp_path):
    store, task, _reference, _config, _trial, _configs, candidates = _fixture(tmp_path)
    candidate = candidates["a"]
    root = store.task_directory(task) / "candidates" / candidate
    inputs = read_json(root / "inputs.json")
    assert set(inputs["files"]) == {"merged", "connected", "compiled", "validated"}
    validated = root / "validated.json"
    original = validated.read_bytes()
    validated.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="changed after it was built"):
        versions._load_candidate(store, task, candidate)
    validated.write_bytes(original)
    assert versions._load_candidate(store, task, candidate)["valid"] is True


def test_selection_rejects_fabricated_evidence_and_stale_competition(tmp_path):
    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    a = candidates["a"]
    fabricated = {**reference, "bbox": [0, 0, 1, 1]}
    with pytest.raises(ValueError, match="non-overlay view_unit"):
        versions.select_candidate(store, task, a, rationale="bad crop", evidence_refs=[fabricated])
    versions.select_candidate(store, task, a, rationale="best evidence", evidence_refs=[reference])

    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    extra = _build_candidate(
        store, task, {**config, "corrections": [_correction(route_id, reference, "MPPT9", "PV9")]}, trial)
    with pytest.raises(ValueError, match="competition changed"):
        versions.require_candidate_selection(store, task, a)
    assert extra in {item["candidate_id"] for item in versions.list_candidates(store, task)["candidates"]}


def test_commit_candidate_can_record_selection_without_cleaning(tmp_path):
    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    a = candidates["a"]
    report = tools.commit_candidate(
        store, task, a, rationale="A keeps the clearer MPPT connection", evidence_refs=[reference])
    assert report["status"] == "completed"
    listed = versions.list_candidates(store, task)
    assert listed["selection"]["candidate_id"] == a
    assert set(listed["valid_candidate_ids"]) == set(candidates.values())


def test_failed_delivery_and_invalid_freeze_do_not_remove_candidates(tmp_path):
    pytest.importorskip("pydantic")
    from pv_agent.delivery import inspect_delivery

    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    a = candidates["a"]
    versions.select_candidate(store, task, a, rationale="best evidence", evidence_refs=[reference])
    review = inspect_delivery(store, task, 2, "reviewed synthetic station", {"tool": "test", "rules": 1})
    assert review.delivery is None
    with pytest.raises(ValueError, match="does not match"):
        versions.freeze_candidate_selection(store, task, candidates["b"])
    directory = store.task_directory(task)
    assert all((directory / "candidates" / candidate_id).is_dir() for candidate_id in candidates.values())
    assert (directory / "trials" / trial).is_dir()


def test_freeze_removes_only_eliminated_system_artifacts_and_is_idempotent(tmp_path):
    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    exclusive = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidate_c = _build_candidate(
        store, task, {**config, "corrections": [_correction(route_id, reference, "MPPT8", "PV8")]}, exclusive)
    a, b, c = candidates["a"], candidates["b"], candidate_c
    directory = store.task_directory(task)
    candidates_root, trials_root = directory / "candidates", directory / "trials"
    unknown_candidate = candidates_root / "not-a-candidate"
    unknown_trial = trials_root / "not-a-trial"
    unknown_candidate.mkdir()
    unknown_trial.mkdir()
    (unknown_candidate / "keep.txt").write_text("keep", encoding="utf-8")
    (unknown_trial / "keep.txt").write_text("keep", encoding="utf-8")
    external = tmp_path / "external"
    external.mkdir()
    symlink = candidates_root / ("0" * 32)
    symlink.symlink_to(external, target_is_directory=True)
    before_formal = {role: store.read_artifact(task, role) for role in ("result", "topology", "manifest")}

    selection = versions.select_candidate(store, task, a, rationale="best evidence", evidence_refs=[reference])
    frozen = versions.freeze_candidate_selection(store, task, a, selection_digest=selection["selection_digest"])
    assert frozen["cleanup_complete"] is True
    assert frozen["candidate_id"] == a
    assert (candidates_root / a).is_dir()
    assert not (candidates_root / b).exists()
    assert not (candidates_root / c).exists()
    assert (trials_root / trial).is_dir()
    assert not (trials_root / exclusive).exists()
    assert (unknown_candidate / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert (unknown_trial / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert symlink.is_symlink() and external.is_dir()
    assert (directory / ".artifacts").is_dir()
    assert {role: store.read_artifact(task, role) for role in before_formal} == before_formal
    assert read_json(candidates_root / "frozen.json")["cleanup_complete"] is True

    again = versions.freeze_candidate_selection(store, task, a)
    assert again["cleanup_complete"] is True
    assert versions.require_candidate_selection(store, task, a)["selection_digest"] == selection["selection_digest"]
    with pytest.raises(ValueError, match="already frozen"):
        versions.select_candidate(store, task, a, rationale="again", evidence_refs=[reference])


def test_freeze_cleanup_retries_after_partial_failure(tmp_path, monkeypatch):
    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    a = candidates["a"]
    versions.select_candidate(store, task, a, rationale="best evidence", evidence_refs=[reference])
    directory = store.task_directory(task)
    original = versions.rmtree
    calls = 0

    def fail_second(path):
        nonlocal calls
        calls += 1
        if calls == 2:
            marker = path / "inputs.json"
            if marker.is_file():
                marker.unlink()
            raise OSError("interrupted cleanup")
        return original(path)

    with monkeypatch.context() as context:
        context.setattr(versions, "rmtree", fail_second)
        with pytest.raises(OSError, match="interrupted cleanup"):
            versions.freeze_candidate_selection(store, task, a)
    frozen = read_json(directory / "candidates" / "frozen.json")
    assert frozen["cleanup_complete"] is False
    assert (directory / "candidates" / a).is_dir()

    completed = versions.freeze_candidate_selection(store, task, a)
    assert completed["cleanup_complete"] is True
    assert (directory / "candidates" / a).is_dir()
    assert all(not (directory / "candidates" / candidate_id).exists()
               for candidate_id in candidates.values() if candidate_id != a)
    assert (directory / "trials" / trial).is_dir()


def test_frozen_task_rejects_candidate_build_commit_and_publish(tmp_path):
    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    a = candidates["a"]
    versions.select_candidate(store, task, a, rationale="best evidence", evidence_refs=[reference])
    assert versions.freeze_candidate_selection(store, task, a)["cleanup_complete"] is True
    directory = store.task_directory(task)
    formal_before = {role: store.read_artifact(task, role)
                     for role in ("result", "topology", "manifest", "issues", "labels", "corrections")}
    frozen_before = read_json(directory / "candidates" / "frozen.json")

    for operation in (
        lambda: tools.merge_regions(store, task, {"P1-R1": trial}, configs["b"]),
        lambda: tools.commit_candidate(store, task, a),
        lambda: tools.extract(store, task, config),
        lambda: tools.trial_regions(store, task, ["P1-R1"], config),
    ):
        with pytest.raises(ValueError, match="frozen"):
            operation()

    assert {role: store.read_artifact(task, role) for role in formal_before} == formal_before
    assert read_json(directory / "candidates" / "frozen.json") == frozen_before


def test_pdf_glyph_evidence_snapshot_rejects_changed_atlas_and_missing_prepared(tmp_path):
    from test_glyph_review import _booklet as glyph_booklet

    store, task, raw_config = glyph_booklet(tmp_path)
    _, meta = tools.view_unit(store, task, "P1")
    reference = meta["source_ref"]
    initial = tools.extract(store, task, raw_config)
    raw_trial = tools.trial_regions(store, task, ["P1-R1"], raw_config)["trial_id"]
    raw_candidate = _build_candidate(store, task, raw_config, raw_trial, expected="needs_correction")
    directory = store.task_directory(task)
    raw_region = directory / "trials" / raw_trial / "regions" / "P1-R1"
    (raw_region / "glyph-atlas.png").write_bytes(b"tampered glyph atlas")
    with pytest.raises(ValueError, match="glyph evidence"):
        tools.trial_glyphs(store, task, raw_trial, "P1-R1")
    with pytest.raises(ValueError, match="cached glyph evidence"):
        tools.merge_regions(store, task, {"P1-R1": raw_trial}, raw_config)
    with pytest.raises(ValueError, match="stale candidate"):
        tools.commit_candidate(store, task, raw_candidate)

    atlas_id = initial["glyph_review"]["regions"]["P1-R1"]["atlas_id"]
    config = {**raw_config, "glyph_chars": {"P1-R1": {"atlas_id": atlas_id, "chars": "K7"}}}
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    candidate_config = {
        **config,
        "corrections": [{
            "type": "electrical", "region_id": "P1-R1", "route_id": route_id,
            "inverter_id": "INV-A", "mppt": "MPPT1", "terminal": "PV1",
            "basis": "synthetic device labels", "source_ref": reference,
        }],
    }
    trial = tools.trial_regions(store, task, ["P1-R1"], candidate_config)["trial_id"]
    candidate = _build_candidate(store, task, candidate_config, trial)
    snapshot = read_json(directory / "candidates" / candidate / "inputs.json")["evidence"]["P1-R1"]
    assert snapshot["files"]["prepared.json"]
    assert "glyph-atlas.png" in snapshot["products"]
    formal_before = {role: store.read_artifact(task, role)
                     for role in ("result", "topology", "manifest", "issues", "labels", "corrections")}
    region_dir = directory / "trials" / trial / "regions" / "P1-R1"
    atlas = region_dir / "glyph-atlas.png"
    original = atlas.read_bytes()

    atlas.write_bytes(b"tampered glyph atlas")
    with pytest.raises(ValueError, match="glyph evidence"):
        tools.trial_glyphs(store, task, trial, "P1-R1")
    with pytest.raises(ValueError, match="cached glyph evidence"):
        tools.merge_regions(store, task, {"P1-R1": trial}, candidate_config)
    with pytest.raises(ValueError, match="stale candidate"):
        tools.commit_candidate(store, task, candidate)
    assert {role: store.read_artifact(task, role) for role in formal_before} == formal_before

    atlas.write_bytes(original)
    (region_dir / "prepared.json").unlink()
    with pytest.raises(ValueError, match="glyph evidence"):
        tools.trial_glyphs(store, task, trial, "P1-R1")
    with pytest.raises(ValueError, match="cached glyph evidence"):
        tools.merge_regions(store, task, {"P1-R1": trial}, candidate_config)
    with pytest.raises(ValueError, match="stale candidate"):
        tools.commit_candidate(store, task, candidate)
    assert {role: store.read_artifact(task, role) for role in formal_before} == formal_before


def test_single_candidate_compatibility_and_classification_staleness(tmp_path):
    store, task, reference = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidate = _build_candidate(
        store, task, {**config, "corrections": [_correction(route_id, reference, "MPPT1", "PV1")]}, trial)

    assert versions.require_candidate_selection(store, task, candidate) is None
    tools.classify_units(store, task, {"P1": {"decision": "ignore", "roles": [], "reason": "changed"}})
    listed = versions.list_candidates(store, task)
    assert listed["valid_candidate_ids"] == []
    assert listed["candidates"][0]["status"] == "stale"
    with pytest.raises(ValueError, match="Stale candidate"):
        versions.require_candidate_selection(store, task, candidate)


def test_freeze_prunes_schema4_cache_to_winning_selection_closure(tmp_path):
    store, task, reference, config, trial, configs, candidates = _fixture(tmp_path)
    a, b = candidates["a"], candidates["b"]
    directory = store.task_directory(task)
    ArtifactCache(directory).compute("test.unrelated", {"seed": 1}, lambda: {"drop": True})

    def cache_files(candidate_id):
        inputs = read_json(directory / "candidates" / candidate_id / "inputs.json")
        return {f"{entry['name']}.{entry['cache_key'][:40]}.json"
                for selection in inputs["cache"].values()
                for entry in selection["entries"]}

    winning = cache_files(a)
    eliminated = cache_files(b) - winning
    before = {path.name for path in (directory / ".artifacts").glob("*.json")}
    assert winning <= before and eliminated and eliminated <= before

    versions.select_candidate(store, task, a, rationale="best evidence", evidence_refs=[reference])
    frozen = versions.freeze_candidate_selection(store, task, a)

    remaining = {path.name for path in (directory / ".artifacts").glob("*.json")}
    assert frozen["cache"] == {"pruned": True, "selections": 4}
    assert winning <= remaining
    assert eliminated.isdisjoint(remaining)
    assert not any(name.startswith("test.unrelated.") for name in remaining)
    assert all(re.fullmatch(r".+\.[0-9a-f]{40}\.json", name) for name in remaining)


def test_candidate_rechecks_proposed_artifacts_after_compilation(tmp_path):
    store, task, ref, config, trial, configs, _ = _fixture(tmp_path)
    proposal = {
        "revision_id": "verified-summary", "action": "propose",
        "target": {"kind": "artifact", "role": "result", "path": ["topology_summary", "string_count"]},
        "change": {"value": 2}, "basis": "compare drawing count", "source_ref": ref,
        "depends_on": [{"kind": "artifact", "role": "region", "path": ["P1-R1", "region", "page"]}],
    }
    invalid = _build_candidate(store, task, {**configs["a"], "revisions": [proposal]}, trial)
    listed = versions.list_candidates(store, task)
    assert invalid not in listed["valid_candidate_ids"]
    row = next(item for item in listed["candidates"] if item["candidate_id"] == invalid)
    assert row["invalidations"][0]["reason"] == "target_changed"
    with pytest.raises(ValueError, match="invalidations"):
        tools.commit_candidate(store, task, invalid)
    valid = _build_candidate(store, task, {
        **configs["a"], "revisions": [{**proposal, "change": {"value": 1}}]}, trial)
    assert valid in versions.list_candidates(store, task)["valid_candidate_ids"]
    tools.commit_candidate(store, task, valid, rationale="one string", evidence_refs=[ref])
    assert not tools.prepare_plan(store, task).invalidations


def test_registered_station_input_change_invalidates_candidate(tmp_path):
    from hashlib import sha256
    from pv_topology.workspace.store import bind_station

    store, task, reference = _booklet(tmp_path)
    source = tmp_path / "array.pdf"
    inputs = {
        "created_at": "2026-12-18T00:00:00Z", "expected": 1,
        "files": {"main.pdf": dict(object_key="drawing", size=source.stat().st_size,
                                   sha256=sha256(source.read_bytes()).hexdigest(), content_type="application/pdf")},
    }
    bind_station(tmp_path, "job", inputs)
    config = wiring_config()
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidate = tools.merge_regions(store, task, {"P1-R1": trial}, config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    bind_station(tmp_path, "job", {**inputs, "expected": 2})
    with pytest.raises(ValueError, match="Stale candidate"):
        tools.compile_candidate(store, task, candidate)


def test_candidate_diff_uses_uid_devices_and_parent_relations(tmp_path):
    store, task, ref = _booklet(tmp_path)
    config = {**wiring_config()}
    tools.extract(store, task, config)
    route = store.read_artifact(task, "topology")["strings"][0]["route_id"]
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    candidates = [_build_candidate(store, task, {
        **config, "corrections": [_correction(route, ref, mppt, "PV1")],
    }, trial) for mppt in ("MPPT1", "MPPT2")]
    diff = versions.diff_candidates(store, task, *candidates)
    assert diff["devices"]["added"] and diff["device_relations"]["added"]
    mppt = diff["connections"]["changed"][0]["fields"]["mppt"]
    assert mppt["a"]["target_uid"] != mppt["b"]["target_uid"]
    assert not any(diff["modules"].values())
    assert not any(diff["strings"].values())


hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st


@given(order=st.lists(st.sampled_from(["a", "b", "c"]), min_size=1, max_size=3, unique=True))
@settings(max_examples=5, deadline=None, derandomize=True)
def test_hypothesis_freezing_any_selected_candidate_keeps_only_it(order):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory) / uuid4().hex
        root.mkdir()
        _check_hypothesis_freeze(root, order)


def _check_hypothesis_freeze(root, order):
    store, task, reference, _config, _trial, _configs, candidates = _fixture(root)
    winner = order[-1]
    candidate_id = candidates[winner]
    before = set(versions.list_candidates(store, task)["valid_candidate_ids"])
    assert before == set(candidates.values())
    selection = versions.select_candidate(
        store, task, candidate_id, rationale=f"hypothesis order {order}", evidence_refs=[reference]
    )
    frozen = versions.freeze_candidate_selection(
        store, task, candidate_id, selection_digest=selection["selection_digest"]
    )
    assert frozen["cleanup_complete"] is True
    assert frozen["candidate_id"] == candidate_id
    frozen_ids = set(versions.list_candidates(store, task)["valid_candidate_ids"])
    assert frozen_ids == {candidate_id}
    assert (store.task_directory(task) / "candidates" / candidate_id).is_dir()
    assert versions.require_candidate_selection(store, task, candidate_id)["selection_digest"] == selection["selection_digest"]
    again = versions.freeze_candidate_selection(store, task, candidate_id)
    assert again["cleanup_complete"] is True
