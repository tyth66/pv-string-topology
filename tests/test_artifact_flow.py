"""Publication transaction and candidate reuse regressions for artifact caching."""

from pathlib import Path
from unittest.mock import patch

import pytest
pytest.importorskip("pydantic_settings")

from pv_topology import tools
from pv_topology.tools import candidate_versions as versions
from pv_topology.workspace.artifacts import ArtifactCache
from pv_topology.workspace.io import read_json
import pv_topology.tools.station as station
from test_minimal_pipeline import wiring_config, wiring_pdf


WIRING = {"decision": "extract", "roles": ["wiring"], "reason": "synthetic visible string"}
PROVENANCE = {"tool": "test_artifact_flow", "rules": 1}
FORMAL_ROLES = ("result", "topology", "manifest", "issues", "labels", "corrections")


def _booklet(root):
    wiring_pdf(root / "array.pdf")
    store = tools.TaskStore(root)
    task = tools.discover(store, "array.pdf")["task_id"]
    _, meta = tools.view_unit(store, task, "P1")
    tools.classify_units(store, task, {"P1": dict(WIRING)})
    return store, task, meta["source_ref"]


def _snapshot(directory):
    return {
        path.relative_to(directory).as_posix(): None if path.is_dir() else path.read_bytes()
        for path in sorted(directory.rglob("*"))
    }


def _artifact_node_snapshot(directory):
    root = directory / ".artifacts"
    return {
        path.relative_to(root).as_posix(): path.read_bytes()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _corrupt_artifact_nodes(directory):
    files = sorted(path for path in (directory / ".artifacts").rglob("*") if path.is_file())
    assert files
    for path in files:
        path.write_bytes(b"{corrupted")
    return _artifact_node_snapshot(directory)


def _electrical_correction(route_id, reference, mppt="MPPT1", terminal="PV1"):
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


def test_failed_publish_rolls_back_artifacts_results_and_directories(tmp_path, monkeypatch):
    store, task, _ = _booklet(tmp_path)
    tools.extract(store, task, wiring_config())
    directory = store.task_directory(task)
    assert (directory / ".artifacts").is_dir()
    before = _snapshot(directory)

    changed = wiring_config()
    changed["parameters"]["view"]["cable"]["min_span"] = 80
    replace = Path.replace

    def interrupt(path, target):
        if target == directory / "result/topology.json" and "previous" not in path.parts:
            raise OSError("interrupted publication")
        return replace(path, target)

    with monkeypatch.context() as patch_context:
        patch_context.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted publication"):
            tools.extract(store, task, changed)

    assert _snapshot(directory) == before


def test_failed_first_publish_removes_new_directories(tmp_path, monkeypatch):
    store, task, _ = _booklet(tmp_path)
    directory = store.task_directory(task)
    before = _snapshot(directory)
    replace = Path.replace

    def interrupt(path, target):
        if target == directory / "result/topology.json" and "previous" not in path.parts:
            raise OSError("interrupted first publication")
        return replace(path, target)

    with monkeypatch.context() as patch_context:
        patch_context.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted first publication"):
            tools.extract(store, task, wiring_config())

    assert _snapshot(directory) == before


def test_extract_keeps_unrelated_artifact_nodes(tmp_path):
    store, task, _ = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    directory = store.task_directory(task)
    calls = 0

    def build_unrelated():
        nonlocal calls
        calls += 1
        return {"keep": True}

    ArtifactCache(directory).compute("test.unrelated", {"seed": 1}, build_unrelated)
    assert ArtifactCache(directory).compute("test.unrelated", {"seed": 1}, build_unrelated) == {"keep": True}
    assert calls == 1

    tools.extract(store, task, config)
    assert ArtifactCache(directory).compute("test.unrelated", {"seed": 1}, build_unrelated) == {"keep": True}
    assert calls == 1


def test_candidate_build_reuses_task_nodes_and_preserves_snapshots(tmp_path):
    store, task, _ = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    directory = store.task_directory(task)
    formal_before = {role: store.read_artifact(task, role) for role in FORMAL_ROLES}

    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]
    selections = {"P1-R1": trial}
    with patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest:
        candidate = tools.merge_regions(store, task, selections, config)["candidate_id"]
        tools.match_candidate(store, task, candidate)
        tools.compile_candidate(store, task, candidate)
        validated = tools.validate_candidate(store, task, candidate)

    assert compile_manifest.call_count == 0
    assert validated["status"] == "needs_correction"
    assert {role: store.read_artifact(task, role) for role in FORMAL_ROLES} == formal_before
    root = directory / "candidates" / candidate
    assert {path.name for path in root.iterdir()} == {
        "merged.json", "inputs.json", "connected.json", "compiled.json", "validated.json"}
    candidate_before = _snapshot(root)

    changed = wiring_config()
    changed["parameters"]["view"]["cable"]["min_span"] = 80
    trial_changed = tools.trial_regions(store, task, ["P1-R1"], changed)["trial_id"]
    changed_selections = {"P1-R1": trial_changed}
    with patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest:
        changed_candidate = tools.merge_regions(
            store, task, changed_selections, changed)["candidate_id"]
        tools.match_candidate(store, task, changed_candidate)
        tools.compile_candidate(store, task, changed_candidate)
        tools.validate_candidate(store, task, changed_candidate)

    assert compile_manifest.call_count == 1
    assert _snapshot(root) == candidate_before
    assert {role: store.read_artifact(task, role) for role in FORMAL_ROLES} == formal_before

    with patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest:
        result = tools.extract(store, task, changed)

    assert compile_manifest.call_count == 0
    assert result["topology_summary"]["string_count"] == 0


def test_commit_candidate_and_delivery_bypass_corrupt_artifact_cache(tmp_path):
    pytest.importorskip("pydantic")
    from pv_agent.delivery import inspect_delivery

    store, task, reference = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    candidate_config = {**config, "corrections": [_electrical_correction(route_id, reference)]}
    trial = tools.trial_regions(store, task, ["P1-R1"], candidate_config)["trial_id"]
    candidate = tools.merge_regions(
        store, task, {"P1-R1": trial}, candidate_config)["candidate_id"]
    tools.match_candidate(store, task, candidate)
    tools.compile_candidate(store, task, candidate)
    assert tools.validate_candidate(store, task, candidate)["status"] == "completed"

    directory = store.task_directory(task)
    corrupt = _corrupt_artifact_nodes(directory)
    committed = tools.commit_candidate(store, task, candidate)
    assert committed["status"] == "completed"
    assert _artifact_node_snapshot(directory) == corrupt

    review = inspect_delivery(store, task, 1, "reviewed synthetic station", PROVENANCE)
    assert review.problems == []
    assert review.delivery is not None
    assert review.delivery.status == "completed"
    assert _artifact_node_snapshot(directory) == corrupt


def test_extract_with_cache_disabled_ignores_and_preserves_artifact_nodes(tmp_path):
    store, task, _ = _booklet(tmp_path)
    config = wiring_config()
    initial = tools.extract(store, task, config)
    directory = store.task_directory(task)
    corrupt = _corrupt_artifact_nodes(directory)

    with patch.object(station, "compile_manifest", wraps=station.compile_manifest) as compile_manifest:
        result = tools.extract(store, task, config, use_cache=False)

    assert compile_manifest.call_count == 1
    assert result["status"] == initial["status"]
    assert result["topology_summary"] == initial["topology_summary"]
    assert result["region_results"]["P1-R1"]["reused"] is False
    assert _artifact_node_snapshot(directory) == corrupt


def test_candidate_selection_matches_publication_and_rolls_back_on_publish_error(tmp_path, monkeypatch):
    pytest.importorskip("pydantic")
    from pv_agent.delivery import inspect_delivery

    store, task, reference = _booklet(tmp_path)
    config = wiring_config()
    tools.extract(store, task, config)
    route_id = tools.read_artifact(store, task, "topology")["strings"][0]["route_id"]
    trial = tools.trial_regions(store, task, ["P1-R1"], config)["trial_id"]

    def build(mppt, terminal):
        candidate_config = {
            **config,
            "corrections": [_electrical_correction(route_id, reference, mppt, terminal)],
        }
        candidate_id = tools.merge_regions(
            store, task, {"P1-R1": trial}, candidate_config)["candidate_id"]
        tools.match_candidate(store, task, candidate_id)
        tools.compile_candidate(store, task, candidate_id)
        assert tools.validate_candidate(store, task, candidate_id)["status"] == "completed"
        return candidate_id

    a, b = build("MPPT1", "PV1"), build("MPPT2", "PV2")
    directory = store.task_directory(task)

    versions.select_candidate(store, task, b, rationale="B matches the original labels",
                              evidence_refs=[reference])
    assert tools.commit_candidate(store, task, a)["status"] == "completed"
    with pytest.raises(ValueError, match="Multiple valid candidates"):
        versions.require_candidate_selection(store, task, b)
    review = inspect_delivery(store, task, 1, "claim B after committing A",
                              {"tool": "commit_candidate", "candidate": b})
    assert review.delivery is None
    assert any(item["type"] == "candidate_selection" for item in review.problems)

    versions.select_candidate(store, task, b, rationale="B matches the original labels",
                              evidence_refs=[reference])
    assert versions.require_candidate_selection(store, task, b)["candidate_id"] == b
    with pytest.raises(ValueError, match="Published artifacts do not match"):
        versions.require_candidate_selection(store, task, b, require_published=True)
    review = inspect_delivery(store, task, 1, "claim B while A is published",
                              {"tool": "commit_candidate", "candidate": b})
    assert review.delivery is None
    assert any("Published artifacts do not match" in item.get("detail", "")
               for item in review.problems)

    selection_a = versions.select_candidate(
        store, task, a, rationale="A matches the original labels", evidence_refs=[reference])
    formal_before = {role: store.read_artifact(task, role) for role in FORMAL_ROLES}
    replace = Path.replace

    def interrupt(path, target):
        if target == directory / "result/result.json" and "previous" not in path.parts:
            raise OSError("interrupted candidate publication")
        return replace(path, target)

    with monkeypatch.context() as context:
        context.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted candidate publication"):
            tools.commit_candidate(store, task, b, rationale="B should win", evidence_refs=[reference])

    selection = read_json(directory / "candidates" / "selection.json")
    assert selection["candidate_id"] == a
    assert selection["selection_digest"] == selection_a["selection_digest"]
    assert {role: store.read_artifact(task, role) for role in FORMAL_ROLES} == formal_before
    assert versions.require_candidate_selection(
        store, task, a, require_published=True)["selection_digest"] == selection_a["selection_digest"]
