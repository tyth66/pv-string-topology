"""Behavioral tests for dependency-driven multi-version artifact caching."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from pv_topology.topology.checks import _unassigned_issues
from pv_topology.workspace.artifacts import ArtifactCache
from pv_topology.workspace.store import TaskStore


def _ordered_sha(value) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _cache_key(name: str, dependencies: dict, *, version: int = 1) -> str:
    digests = {key: _ordered_sha(dependencies[key]) for key in sorted(dependencies)}
    dependencies_sha256 = _ordered_sha(digests)
    return _ordered_sha({
        "name": name,
        "version": version,
        "dependencies_sha256": dependencies_sha256,
    })


def _node_path(root: Path, name: str, dependencies: dict, *, version: int = 1) -> Path:
    return root / ".artifacts" / f"{name}.{_cache_key(name, dependencies, version=version)[:40]}.json"


def _read_node(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_node(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _cache_files(root: Path) -> list[Path]:
    artifacts = root / ".artifacts"
    return sorted(path for path in artifacts.glob("*.json") if path.is_file())


def _topology(module_ids: list[str]) -> dict:
    return {
        "summary": {"module_count": len(module_ids)},
        "modules": {
            module_id: {"string_id": None, "source_ref": {"page": 1, "bbox": [0, 0, 1, 1]}}
            for module_id in module_ids
        },
        "strings": [],
        "unresolved": [],
    }


def _selection_for(entries: list[dict], task_dir: Path) -> dict:
    return {
        "schema_version": 1,
        "task_identity": hashlib.sha256(str(task_dir.resolve()).encode("utf-8")).hexdigest(),
        "entries": entries,
    }


def test_cold_compute_caches_versioned_json_and_exposes_dependency_digests(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    builds = 0

    def build():
        nonlocal builds
        builds += 1
        return {"value": [1, {"b": 2, "a": 3}], "unicode": "光伏"}

    dependencies = {"right": {"b": 2, "a": 1}, "left": [1, 2]}
    first = cache.compute("leaf", dependencies, build, version=3)
    second = cache.compute(
        "leaf",
        {"left": [1, 2], "right": {"b": 2, "a": 1}},
        build,
        version=3,
    )

    assert builds == 1
    assert second == first
    assert list(first) == ["value", "unicode"]
    assert list(first["value"][1]) == ["b", "a"]
    assert len(_cache_files(task_dir)) == 1

    path = _node_path(task_dir, "leaf", dependencies, version=3)
    payload = _read_node(path)
    assert payload["schema_version"] == 4
    assert payload["name"] == "leaf"
    assert payload["version"] == 3
    assert payload["task_identity"] == hashlib.sha256(
        str(task_dir.resolve()).encode("utf-8")
    ).hexdigest()
    assert list(payload["dependencies"]) == ["left", "right"]
    assert payload["dependencies"] == {
        "left": _ordered_sha([1, 2]),
        "right": _ordered_sha({"b": 2, "a": 1}),
    }
    assert payload["dependencies_sha256"] == _ordered_sha(payload["dependencies"])
    assert payload["result_sha256"] == _ordered_sha(first)
    assert list(payload["result"]) == ["value", "unicode"]
    assert list(payload["result"]["value"][1]) == ["b", "a"]

    selection = cache.selection()
    assert selection["entries"] == [{
        "name": "leaf",
        "cache_key": _cache_key("leaf", dependencies, version=3),
        "version": 3,
        "dependencies_sha256": payload["dependencies_sha256"],
        "result_sha256": payload["result_sha256"],
    }]
    assert json.loads(json.dumps(selection)) == selection
    assert cache.selection() == selection

    first["value"].append("mutated")
    third = cache.compute("leaf", dependencies, build, version=3)
    assert third == {"value": [1, {"b": 2, "a": 3}], "unicode": "光伏"}
    assert list(third) == ["value", "unicode"]
    assert builds == 1


def test_dependency_value_order_and_nested_values_invalidate_cache(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        return {"call": calls}

    payload = {"a": [1, {"flag": True, "tag": "x"}], "b": {"n": 1}}
    assert cache.compute("node", {"payload": payload, "other": "stable"}, build) == {"call": 1}
    assert cache.compute("node", {"other": "stable", "payload": payload}, build) == {"call": 1}
    assert cache.compute(
        "node",
        {"other": "stable", "payload": {"b": {"n": 1}, "a": [1, {"flag": True, "tag": "x"}]}},
        build,
    ) == {"call": 2}
    assert cache.compute(
        "node",
        {"other": "stable", "payload": {"a": [1, {"tag": "x", "flag": True}], "b": {"n": 1}}},
        build,
    ) == {"call": 3}
    assert cache.compute(
        "node",
        {"other": "stable", "payload": {"a": [1, {"flag": False, "tag": "x"}], "b": {"n": 1}}},
        build,
    ) == {"call": 4}
    assert cache.compute(
        "node",
        {"other": "stable", "payload": {"a": [{"flag": False, "tag": "x"}, 1], "b": {"n": 1}}},
        build,
    ) == {"call": 5}
    assert cache.compute(
        "node",
        {"other": "stable", "payload": {"a": [{"flag": 1, "tag": "x"}, 1], "b": {"n": 1}}},
        build,
    ) == {"call": 6}
    assert calls == 6
    assert len(_cache_files(task_dir)) == 6


def test_parent_hits_after_child_recompute_returns_same_json_content(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    child_calls = 0
    parent_calls = 0

    def build_child(seed):
        nonlocal child_calls
        child_calls += 1
        return {"z": seed, "nested": {"b": 2, "a": [1, 2]}}

    def build_parent(leaf):
        nonlocal parent_calls
        parent_calls += 1
        return {"leaf": leaf, "summary": "stable"}

    leaf = cache.compute("leaf", {"seed": 1}, lambda: build_child(1))
    parent = cache.compute("parent", {"leaf": leaf, "meta": {"k": 1}}, lambda: build_parent(leaf))
    assert (child_calls, parent_calls) == (1, 1)

    leaf_rebuilt = cache.compute("leaf", {"seed": 2}, lambda: build_child(1), version=2)
    assert child_calls == 2
    assert leaf_rebuilt == leaf
    parent_again = cache.compute(
        "parent",
        {"meta": {"k": 1}, "leaf": leaf_rebuilt},
        lambda: build_parent(leaf_rebuilt),
    )

    assert parent_calls == 1
    assert parent_again == parent
    assert list(parent_again) == ["leaf", "summary"]


def test_parent_misses_when_dependency_nested_order_changes_even_if_result_is_identical(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    parent_calls = 0

    def build_parent():
        nonlocal parent_calls
        parent_calls += 1
        return {"summary": "stable"}

    leaf = {"z": 1, "nested": {"b": 2, "a": 1}}
    first = cache.compute("parent", {"leaf": leaf}, build_parent)
    second = cache.compute(
        "parent",
        {"leaf": {"nested": {"b": 2, "a": 1}, "z": 1}},
        build_parent,
    )

    assert parent_calls == 2
    assert first == second == {"summary": "stable"}


def test_ordered_topology_modules_survive_cache_roundtrip(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    module_ids = [f"Q{i}" for i in range(2, 12)]
    manifest = {"inventory": {"modules": []}, "routes": [], "labels": [], "unresolved": []}
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        return _topology(module_ids)

    dependencies = {"manifest": manifest}
    first = cache.compute("station.compile", dependencies, build)
    second = cache.compute("station.compile", dependencies, build)

    assert calls == 1
    assert list(first["modules"]) == module_ids
    assert list(second["modules"]) == module_ids
    path = _node_path(task_dir, "station.compile", dependencies)
    assert list(_read_node(path)["result"]["modules"]) == module_ids
    assert _unassigned_issues(first, manifest)[0]["module_ids"] == module_ids
    assert _unassigned_issues(second, manifest)[0]["module_ids"] == module_ids

    payload = _read_node(path)
    modules = payload["result"]["modules"]
    payload["result"]["modules"] = {key: modules[key] for key in sorted(modules)}
    _write_node(path, payload)

    rebuilt = cache.compute("station.compile", dependencies, build)
    assert calls == 2
    assert list(rebuilt["modules"]) == module_ids
    assert list(_read_node(path)["result"]["modules"]) == module_ids


def test_old_schema_corrupt_and_foreign_version_files_cold_compute_and_repair(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        return {"value": calls}

    dependencies = {"x": 1}
    path = _node_path(task_dir, "node", dependencies)
    _write_node(task_dir / ".artifacts" / "node.json", {
        "schema_version": 2,
        "name": "node",
        "version": 1,
        "cache_key": _cache_key("node", dependencies),
        "dependencies": {"x": _ordered_sha(1)},
        "dependencies_sha256": _ordered_sha({"x": _ordered_sha(1)}),
        "result": {"value": "old"},
        "result_sha256": _ordered_sha({"value": "old"}),
    })
    assert cache.compute("node", dependencies, build) == {"value": 1}
    assert calls == 1
    assert _read_node(path)["schema_version"] == 4

    path.write_text("{broken", encoding="utf-8")
    assert cache.compute("node", dependencies, build) == {"value": 2}
    assert _read_node(path)["result"] == {"value": 2}

    payload = _read_node(path)
    payload["result"] = {"value": 999}
    _write_node(path, payload)
    assert cache.compute("node", dependencies, build) == {"value": 3}

    payload = _read_node(path)
    payload["dependencies"]["x"] = "0" * 64
    _write_node(path, payload)
    assert cache.compute("node", dependencies, build) == {"value": 4}

    payload = _read_node(path)
    payload["dependencies_sha256"] = "0" * 64
    _write_node(path, payload)
    assert cache.compute("node", dependencies, build) == {"value": 5}

    payload = _read_node(path)
    payload["result_sha256"] = "0" * 64
    _write_node(path, payload)
    assert cache.compute("node", dependencies, build) == {"value": 6}

    other_dir = tmp_path / "other-task"
    other_dir.mkdir()
    ArtifactCache(other_dir).compute("node", dependencies, lambda: {"value": "foreign"})
    _write_node(path, _read_node(_node_path(other_dir, "node", dependencies)))
    assert cache.compute("node", dependencies, build) == {"value": 7}
    assert _read_node(path)["task_identity"] == hashlib.sha256(
        str(task_dir.resolve()).encode("utf-8")
    ).hexdigest()

    path.unlink()
    assert cache.compute("node", dependencies, build) == {"value": 8}
    assert calls == 8


def test_a_b_a_reuses_multiple_versions_and_keeps_both_files(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    calls = 0

    def build(value):
        nonlocal calls
        calls += 1
        return {"value": value}

    dependencies = {"x": 1}
    a_path = _node_path(task_dir, "node", dependencies, version=1)
    b_path = _node_path(task_dir, "node", dependencies, version=2)
    assert ArtifactCache(task_dir).compute(
        "node", dependencies, lambda: build("A"), version=1
    ) == {"value": "A"}
    assert ArtifactCache(task_dir).compute(
        "node", dependencies, lambda: build("B"), version=2
    ) == {"value": "B"}
    assert ArtifactCache(task_dir).compute(
        "node", dependencies, lambda: build("again"), version=1
    ) == {"value": "A"}
    assert calls == 2
    assert a_path.is_file() and b_path.is_file()
    assert _read_node(a_path)["result"] == {"value": "A"}
    assert _read_node(b_path)["result"] == {"value": "B"}

    corrupted = _read_node(b_path)
    corrupted["result"] = {"value": "tampered"}
    _write_node(b_path, corrupted)
    assert ArtifactCache(task_dir).compute(
        "node", dependencies, lambda: build("A"), version=1
    ) == {"value": "A"}
    assert calls == 2
    assert ArtifactCache(task_dir).compute(
        "node", dependencies, lambda: build("B"), version=2
    ) == {"value": "B"}
    assert calls == 3


def test_disabled_cache_never_reads_writes_or_creates_paths(tmp_path):
    task_dir = tmp_path / "task"
    staging = tmp_path / "staging"
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        return {"calls": calls}

    cache = ArtifactCache(task_dir, enabled=False, staging=staging)
    assert cache.compute("node", {"x": 1}, build) == {"calls": 1}
    assert cache.compute("node", {"x": 1}, build) == {"calls": 2}
    assert calls == 2
    assert cache.selection()["entries"] == []
    assert not task_dir.exists()
    assert not staging.exists()
    with pytest.raises(ValueError, match="disabled"):
        cache.prune(cache.selection())

    task_dir.mkdir()
    ArtifactCache(task_dir).compute("node", {"x": 1}, lambda: {"cached": True})
    assert ArtifactCache(task_dir, enabled=False).compute(
        "node", {"x": 1}, lambda: {"fresh": True}
    ) == {"fresh": True}


def test_build_exceptions_propagate_without_overwriting_cache(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    cache.compute("node", {"x": 1}, lambda: {"ok": True})
    path = _node_path(task_dir, "node", {"x": 1})
    before = path.read_text(encoding="utf-8")

    class BuildFailure(RuntimeError):
        pass

    def fail():
        raise BuildFailure("production failure")

    with pytest.raises(BuildFailure, match="production failure"):
        cache.compute("node", {"x": 2}, fail)
    assert not _node_path(task_dir, "node", {"x": 2}).exists()
    assert path.read_text(encoding="utf-8") == before

    path.write_text("{corrupt", encoding="utf-8")
    with pytest.raises(BuildFailure, match="production failure"):
        cache.compute("node", {"x": 1}, fail)
    assert path.read_text(encoding="utf-8") == "{corrupt"


def test_json_roundtrip_preserves_json_types_and_rejects_non_finite(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    value = {
        "int": 1,
        "float": 1.0,
        "bool": True,
        "null": None,
        "nested": [1, {"a": "x"}],
    }
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        return value

    first = cache.compute("typed", {"same": 1}, build)
    second = cache.compute("typed", {"same": 1}, build)
    assert calls == 1
    assert first == second == value
    assert json.dumps(first, ensure_ascii=False) == json.dumps(second, ensure_ascii=False)
    assert type(first["int"]) is int
    assert type(first["float"]) is float
    assert type(first["bool"]) is bool
    assert first["null"] is None

    with pytest.raises(ValueError):
        cache.compute("bad", {}, lambda: {"nan": float("nan")})
    assert not _cache_files(task_dir) or all(
        _read_node(path)["name"] != "bad" for path in _cache_files(task_dir)
    )


def test_staging_skips_hit_writes_and_publishes_only_new_version_files(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    source = ArtifactCache(task_dir)
    source.compute("hit", {"x": 1}, lambda: {"kind": "hit"}, version=2)
    source.compute("stale", {"x": 1}, lambda: {"kind": "old"}, version=1)
    source.compute("unrelated", {"x": 1}, lambda: {"kind": "unrelated"})
    hit_path = _node_path(task_dir, "hit", {"x": 1}, version=2)
    stale_old_path = _node_path(task_dir, "stale", {"x": 1}, version=1)
    hit_before = hit_path.read_bytes()
    stale_before = stale_old_path.read_bytes()

    staging = tmp_path / "staging"
    staging.mkdir()
    cache = ArtifactCache(task_dir, staging=staging)
    builds = []

    assert cache.compute(
        "hit",
        {"x": 1},
        lambda: builds.append("hit") or {"kind": "wrong"},
        version=2,
    ) == {"kind": "hit"}
    assert not (staging / ".artifacts").exists()
    assert cache.compute(
        "stale",
        {"x": 1},
        lambda: builds.append("stale") or {"kind": "new"},
        version=2,
    ) == {"kind": "new"}
    assert cache.compute(
        "new",
        {"x": 1},
        lambda: builds.append("new") or {"kind": "new-node"},
        version=1,
    ) == {"kind": "new-node"}

    assert builds == ["stale", "new"]
    staged_files = {path.name for path in (staging / ".artifacts").iterdir()}
    assert staged_files == {
        _node_path(staging, "stale", {"x": 1}, version=2).name,
        _node_path(staging, "new", {"x": 1}).name,
    }
    assert not _node_path(staging, "hit", {"x": 1}, version=2).exists()
    assert _read_node(_node_path(staging, "stale", {"x": 1}, version=2))["result"] == {"kind": "new"}
    assert _read_node(_node_path(staging, "new", {"x": 1}))["result"] == {"kind": "new-node"}
    assert hit_path.read_bytes() == hit_before
    assert stale_old_path.read_bytes() == stale_before
    assert not _node_path(task_dir, "new", {"x": 1}).exists()
    assert not _node_path(staging, "unrelated", {"x": 1}).exists()

    hit_entry = _read_node(hit_path)
    hit_cache_key = hit_entry["cache_key"]
    corrupt_staging = staging / ".artifacts" / f"hit.{hit_cache_key[:40]}.json"
    corrupt_staging.write_text("{corrupt", encoding="utf-8")
    assert cache.compute("hit", {"x": 1}, lambda: {"kind": "wrong"}, version=2) == {"kind": "hit"}
    assert not corrupt_staging.exists()


def test_staging_validates_hit_digests_before_returning(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    ArtifactCache(task_dir).compute("node", {"x": 1}, lambda: {"value": 1})
    path = _node_path(task_dir, "node", {"x": 1})
    payload = _read_node(path)
    payload["result"] = {"value": 999}
    _write_node(path, payload)

    staging = tmp_path / "staging"
    staging.mkdir()
    calls = 0

    def build():
        nonlocal calls
        calls += 1
        return {"value": 2}

    result = ArtifactCache(task_dir, staging=staging).compute("node", {"x": 1}, build)
    assert calls == 1
    assert result == {"value": 2}
    assert _read_node(_node_path(staging, "node", {"x": 1}))["result"] == {"value": 2}
    assert _read_node(path)["result"] == {"value": 999}


def test_parent_hit_expands_nested_child_selection_and_prune_keeps_children(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    parent_deps = {"manifest": {"inventory": {"modules": ["Q1"]}}}
    child_deps = {"string_id": "Q1"}
    cache = ArtifactCache(task_dir)

    def build_parent():
        child = cache.compute(
            "station.string",
            child_deps,
            lambda: {"string_id": "Q1", "modules": ["M1", "M2"]},
        )
        return {"summary": {"string_count": 1}, "strings": [child]}

    parent = cache.compute("station.compile", parent_deps, build_parent)
    assert parent["summary"]["string_count"] == 1
    assert {entry["name"] for entry in cache.selection()["entries"]} == {
        "station.compile",
        "station.string",
    }

    fresh = ArtifactCache(task_dir)
    assert fresh.compute("station.compile", parent_deps, lambda: pytest.fail("parent should hit")) == parent
    fresh_selection = fresh.selection()
    assert {entry["name"] for entry in fresh_selection["entries"]} == {
        "station.compile",
        "station.string",
    }
    parent_entry = next(
        entry for entry in fresh_selection["entries"] if entry["name"] == "station.compile"
    )
    parent_only = _selection_for([parent_entry], task_dir)
    result = ArtifactCache(task_dir).prune(parent_only)
    assert result["kept_entries"] == 2
    assert result["removed_entries"] == 0
    assert result["missing_selected"] == []
    assert _node_path(task_dir, "station.string", child_deps).is_file()
    assert ArtifactCache(task_dir).compute(
        "station.string", child_deps, lambda: pytest.fail("child should hit")
    ) == {"string_id": "Q1", "modules": ["M1", "M2"]}


def test_prune_keeps_selected_versions_only_and_reports_missing(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    deps_a = {"x": 1}
    deps_b = {"x": 2}
    cache_a = ArtifactCache(task_dir)
    cache_a.compute("node", deps_a, lambda: {"v": "A"})
    cache_b = ArtifactCache(task_dir)
    cache_b.compute("node", deps_b, lambda: {"v": "B"})
    cache_a.compute("other", deps_a, lambda: {"v": "O"})
    path_a = _node_path(task_dir, "node", deps_a)
    path_b = _node_path(task_dir, "node", deps_b)
    path_other = _node_path(task_dir, "other", deps_a)
    notes = task_dir / ".artifacts" / "notes.txt"
    notes.write_text("keep", encoding="utf-8")

    node_selection = _selection_for([
        entry for entry in cache_a.selection()["entries"] if entry["name"] == "node"
    ], task_dir)
    result = ArtifactCache(task_dir).prune(node_selection)
    assert result["kept_nodes"] == 1
    assert result["kept_entries"] == 1
    assert result["removed_nodes"] == 1
    assert result["removed_entries"] == 2
    assert path_a.is_file()
    assert not path_b.exists()
    assert not path_other.exists()
    assert notes.read_text(encoding="utf-8") == "keep"

    missing_deps = {"x": 99}
    missing_key = _cache_key("missing", missing_deps)
    missing = _selection_for([{
        "name": "missing",
        "cache_key": missing_key,
        "version": 1,
        "dependencies_sha256": _ordered_sha({"x": _ordered_sha(99)}),
        "result_sha256": _ordered_sha({"v": "missing"}),
    }], task_dir)
    result = ArtifactCache(task_dir).prune(node_selection, missing)
    assert result["missing_selected"] == [{"name": "missing", "cache_key": missing_key}]
    assert path_a.is_file()


def test_prune_rejects_invalid_foreign_and_conflicting_selections_without_deleting(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    deps = {"x": 1}
    cache = ArtifactCache(task_dir)
    cache.compute("node", deps, lambda: {"v": 1})
    selection = cache.selection()
    entry = selection["entries"][0]
    path = _node_path(task_dir, "node", deps)
    before = path.read_bytes()

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = ArtifactCache(other_dir)
    other.compute("node", deps, lambda: {"v": 1})

    with pytest.raises(ValueError, match="different task"):
        ArtifactCache(task_dir).prune(other.selection())
    with pytest.raises(ValueError, match="Conflicting"):
        ArtifactCache(task_dir).prune(_selection_for([
            entry,
            {**entry, "result_sha256": "0" * 64},
        ], task_dir))
    with pytest.raises(ValueError, match="Unsupported"):
        ArtifactCache(task_dir).prune({**selection, "schema_version": 99})
    with pytest.raises(ValueError, match="At least one"):
        ArtifactCache(task_dir).prune()
    with pytest.raises(ValueError, match="staging"):
        ArtifactCache(task_dir, staging=tmp_path / "staging").prune(selection)
    assert path.read_bytes() == before


def test_prune_skips_symlinks_and_preserves_unrelated_files(tmp_path):
    task_dir = tmp_path / "task"
    task_dir.mkdir()
    cache = ArtifactCache(task_dir)
    cache.compute("node", {"x": 1}, lambda: {"v": 1})
    external = tmp_path / "external.json"
    external.write_text("external", encoding="utf-8")
    link = task_dir / ".artifacts" / "link.json"
    link.symlink_to(external)
    notes = task_dir / ".artifacts" / "keep.txt"
    notes.write_text("keep", encoding="utf-8")

    result = ArtifactCache(task_dir).prune(cache.selection())
    assert result["kept_entries"] == 1
    assert link.is_symlink()
    assert external.read_text(encoding="utf-8") == "external"
    assert notes.read_text(encoding="utf-8") == "keep"


def test_compute_uses_task_lock_and_rejects_unsafe_nodes(tmp_path):
    store = TaskStore(tmp_path)
    task_id = store.new_task_id()
    task_dir = store.task_directory(task_id, create=True)
    cache = ArtifactCache(task_dir)

    with store.lock(task_id):
        assert cache.compute("locked", {"x": 1}, lambda: {"ok": True}) == {"ok": True}

    for name in ("../escape", "a/b", "a\\b", ".hidden", "", "a" * 201):
        with pytest.raises(ValueError):
            cache.compute(name, {}, lambda: {})
    with pytest.raises(ValueError):
        cache.compute("node", {}, lambda: {}, version=True)
    with pytest.raises(ValueError):
        cache.compute("node", {}, lambda: {}, version=-1)
    with pytest.raises(TypeError):
        cache.compute("node", {1: "x"}, lambda: {})
