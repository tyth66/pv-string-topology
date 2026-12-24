"""Publication transaction and candidate reuse regressions for artifact caching."""

from pathlib import Path
from unittest.mock import patch

import pytest
pytest.importorskip("pydantic_settings")

from pv_topology import tools
from pv_topology.workspace.artifacts import ArtifactCache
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
