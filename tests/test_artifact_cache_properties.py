"""Randomized dependency-cache properties and prune-closure checks."""

import random
from pathlib import Path
import tempfile

import pytest

from pv_topology.workspace.artifacts import ArtifactCache


def _expected(value, child_version):
    return {"leaf": {"value": value, "version": child_version}, "value": value}


def _prune_and_verify(task_dir, selection):
    archive = ArtifactCache(task_dir)
    report = archive.prune(selection)
    selected = {(entry["name"], entry["cache_key"]) for entry in selection["entries"]}
    assert report["missing_selected"] == []
    assert report["kept_entries"] == len(selected)
    files = {path.name for path in (task_dir / ".artifacts").iterdir()}
    expected = {
        archive._node_path(task_dir, name, cache_key).name
        for name, cache_key in selected
    }
    assert files == expected


@pytest.mark.parametrize("seed", range(10))
def test_artifact_cache_randomized_dependencies_and_prune_closure(tmp_path, seed):
    rng = random.Random(seed)
    task_dir = tmp_path / f"task-{seed}"
    value = 0
    child_version = 1
    parent_version = 1
    for step in range(20):
        action = rng.choice(["update_value", "update_child_version", "update_parent_version", "compute_parent", "compute_child"])
        if action == "update_value":
            value = rng.randrange(5)
        elif action == "update_child_version":
            child_version = rng.randrange(1, 3)
        elif action == "update_parent_version":
            parent_version = rng.randrange(1, 3)
        elif action == "compute_child":
            active = ArtifactCache(task_dir)
            child = active.compute(
                "leaf",
                {"value": value, "version": child_version},
                lambda: {"value": value, "version": child_version},
                version=child_version,
            )
            assert child == {"value": value, "version": child_version}
            _prune_and_verify(task_dir, active.selection())
        else:
            active = ArtifactCache(task_dir)

            def build_parent(active=active, value=value, child_version=child_version):
                child = active.compute(
                    "leaf",
                    {"value": value, "version": child_version},
                    lambda: {"value": value, "version": child_version},
                    version=child_version,
                )
                return {"leaf": child, "value": value}

            result = active.compute(
                "parent",
                {"value": value, "child_version": child_version},
                build_parent,
                version=parent_version,
            )
            assert result == _expected(value, child_version)
            # The freshly written/selected parent must be reusable without executing its build.
            def forbidden():
                raise AssertionError("cache miss after selected compute")

            cached = ArtifactCache(task_dir).compute(
                "parent",
                {"value": value, "child_version": child_version},
                forbidden,
                version=parent_version,
            )
            assert cached == result
            _prune_and_verify(task_dir, active.selection())


hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st


@given(actions=st.lists(st.sampled_from(["value", "child_version", "parent_version", "compute_parent", "compute_child"]), max_size=8))
@settings(max_examples=20, deadline=None, derandomize=True)
def test_hypothesis_artifact_cache_sequence(actions):
    with tempfile.TemporaryDirectory() as temp:
        task_dir = Path(temp)
        value, child_version, parent_version = 0, 1, 1
        for action in actions:
            if action == "value":
                value = (value + 1) % 4
            elif action == "child_version":
                child_version = 1 + (child_version % 2)
            elif action == "parent_version":
                parent_version = 1 + (parent_version % 2)
            elif action == "compute_child":
                active = ArtifactCache(task_dir)
                assert active.compute("leaf", {"value": value, "version": child_version},
                                      lambda: {"value": value, "version": child_version}, version=child_version) == {
                    "value": value, "version": child_version}
                _prune_and_verify(task_dir, active.selection())
            else:
                active = ArtifactCache(task_dir)
                def build(active=active, value=value, child_version=child_version):
                    child = active.compute("leaf", {"value": value, "version": child_version},
                                           lambda: {"value": value, "version": child_version}, version=child_version)
                    return {"leaf": child, "value": value}
                result = active.compute("parent", {"value": value, "child_version": child_version},
                                        build, version=parent_version)
                assert result == _expected(value, child_version)
                _prune_and_verify(task_dir, active.selection())