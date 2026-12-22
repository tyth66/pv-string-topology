from concurrent.futures import ThreadPoolExecutor
import shutil
import threading
import time

import pytest

from pv_agent import station_state
from pv_topology.contracts.snapshot import StationSnapshot
from pv_topology.tools import planning, station_page
from pv_topology.workspace import TaskStore, store as workspace_store
from pv_topology.workspace.cache import BoundedCache, estimate_memory


def _wait_for_users(table, guard, key, expected, *, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with guard:
            if table.get(key) == expected:
                return
        time.sleep(0.005)
    pytest.fail(f"lock user count for {key!r} did not reach {expected}")


def _station_snapshot(task_id, payload=""):
    return StationSnapshot(
        topology={"relations": {"series": [], "string_connections": []}, "modules": [], "strings": []},
        evidence={"evidence": []},
        issues={"issues": []},
        report={"task_id": task_id, "payload": payload},
    )


def _prepare_task(store, task_id):
    directory = store.task_directory(task_id, create=True)
    store.write_json(directory / "settings.json", {})
    for role in ("topology", "manifest", "issues", "result", "units"):
        store.write_artifact(task_id, role, {})
    return directory


def test_bounded_cache_limits_entries_bytes_and_prunes_invalid_keys():
    valid = {"a", "b", "c", "huge"}
    cache = BoundedCache(
        max_entries=2,
        max_bytes=6,
        size_of=len,
        is_valid=lambda key: key in valid,
    )

    cache["a"] = "12"
    cache["b"] = "34"
    assert list(cache) == ["a", "b"]
    assert cache["a"] == "12"
    cache["c"] = "56"
    assert list(cache) == ["a", "c"]
    assert cache.current_bytes == 4

    cache["huge"] = "1234567"
    assert list(cache) == ["a", "c"]
    valid.remove("a")
    assert list(cache) == ["c"]
    assert cache.current_bytes == 2


def test_station_cache_accounts_for_lazy_indexes_before_insert(tmp_path):
    task_id = "a" * 32
    (tmp_path / "runs" / task_id).mkdir(parents=True)
    store = TaskStore(tmp_path)
    snapshot = _station_snapshot(task_id, "payload" * 100)
    before = estimate_memory(((), snapshot))

    store.cache_station(task_id, (), snapshot)

    after = estimate_memory(((), snapshot))
    assert after > before
    assert store.stations.current_bytes == after
    assert snapshot._index["strings"] == {}
    assert snapshot._issues_by_ref == {}


def test_task_store_station_cache_evicts_by_memory_and_rebuilds(tmp_path, monkeypatch):
    payload = "x" * 100_000
    budget = estimate_memory(((), _station_snapshot("a" * 32, payload))) + 4096
    monkeypatch.setattr(workspace_store, "_STATION_CACHE_ENTRIES", 8)
    monkeypatch.setattr(workspace_store, "_STATION_CACHE_BYTES", budget)
    store = TaskStore(tmp_path)
    first, second = "a" * 32, "b" * 32
    _prepare_task(store, first)
    _prepare_task(store, second)
    builds = {first: 0, second: 0}

    class Plan:
        def __init__(self, task_id):
            self.task_id = task_id

        def preview_station(self, records):
            assert set(records) == {"topology", "manifest", "issues", "result"}
            builds[self.task_id] += 1
            return _station_snapshot(self.task_id, payload)

    monkeypatch.setattr(planning, "prepare_plan", lambda store, task_id: Plan(task_id))

    assert station_page(store, first)["report"]["task_id"] == first
    assert station_page(store, second)["report"]["task_id"] == second
    assert list(store.stations) == [second]
    assert station_page(store, first)["report"]["task_id"] == first
    assert builds == {first: 2, second: 1}


def test_task_store_station_cache_drops_deleted_task_directories(tmp_path, monkeypatch):
    monkeypatch.setattr(workspace_store, "_STATION_CACHE_ENTRIES", 2)
    monkeypatch.setattr(workspace_store, "_STATION_CACHE_BYTES", 1024 * 1024)
    store = TaskStore(tmp_path)
    first, second = "c" * 32, "d" * 32
    first_directory = _prepare_task(store, first)
    _prepare_task(store, second)

    class Plan:
        def __init__(self, task_id):
            self.task_id = task_id

        def preview_station(self, records):
            return _station_snapshot(self.task_id)

    monkeypatch.setattr(planning, "prepare_plan", lambda store, task_id: Plan(task_id))

    station_page(store, first)
    station_page(store, second)
    assert set(store.stations) == {first, second}
    shutil.rmtree(first_directory)
    assert list(store.stations) == [second]
    with pytest.raises(ValueError, match="Unknown task_id"):
        station_page(store, first)


def test_task_lock_table_retains_waiters_and_reclaims_nested_use(tmp_path):
    directory = tmp_path / "task"
    directory.mkdir()
    key = str(directory.resolve())
    entered = threading.Event()
    waiter_entered = threading.Event()
    release = threading.Event()

    def holder():
        with workspace_store._task_lock(directory):
            with workspace_store._task_lock(directory):
                entered.set()
                assert release.wait(2)

    def waiter():
        with workspace_store._task_lock(directory):
            waiter_entered.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(holder)
            assert entered.wait(2)
            second = pool.submit(waiter)
            _wait_for_users(
                workspace_store._LOCK_USERS,
                workspace_store._LOCKS_GUARD,
                key,
                3,
            )
            assert key in workspace_store._LOCKS
            assert not waiter_entered.wait(0.05)
            release.set()
            first.result(2)
            second.result(2)
            assert waiter_entered.is_set()
        finally:
            release.set()

    assert key not in workspace_store._LOCKS
    assert key not in workspace_store._LOCK_USERS


def test_station_state_lock_table_retains_waiters_and_reclaims_nested_use(tmp_path):
    path = tmp_path / "station_review_state.json"
    key = path.resolve()
    entered = threading.Event()
    waiter_entered = threading.Event()
    release = threading.Event()

    def holder():
        with station_state._lock_for(path):
            with station_state._lock_for(path):
                entered.set()
                assert release.wait(2)

    def waiter():
        with station_state._lock_for(path):
            waiter_entered.set()

    with ThreadPoolExecutor(max_workers=2) as pool:
        try:
            first = pool.submit(holder)
            assert entered.wait(2)
            second = pool.submit(waiter)
            _wait_for_users(
                station_state._LOCK_USERS,
                station_state._LOCKS_GUARD,
                key,
                3,
            )
            assert key in station_state._LOCKS
            assert not waiter_entered.wait(0.05)
            release.set()
            first.result(2)
            second.result(2)
            assert waiter_entered.is_set()
        finally:
            release.set()

    assert key not in station_state._LOCKS
    assert key not in station_state._LOCK_USERS


def test_snapshot_pagination_reuses_issue_index_and_preserves_order():
    class CountingIssues(list):
        iterations = 0

        def __iter__(self):
            self.iterations += 1
            return super().__iter__()

    strings = [
        {"uid": "s-2", "string_id": "S2", "evidence_uids": ["ev-string-2"]},
        {"uid": "s-1", "string_id": "S1", "evidence_uids": []},
    ]
    series = [
        {
            "string_uid": uid,
            "uid": f"path-{suffix}",
            "ordered_module_uids": [f"module-{suffix}"],
            "module_uids": [f"module-{suffix}"],
            "order": {"evidence_uids": []},
            "membership": {"evidence_uids": []},
            "edge_observations": [],
            "unresolved_edges": [],
        }
        for uid, suffix in (("s-2", "2"), ("s-1", "1"))
    ]
    issues = CountingIssues([
        {"target_uid": "path-2", "related_uids": [], "evidence_uids": ["ev-issue-1"]},
        {"target_uid": "other", "related_uids": ["module-2"], "evidence_uids": []},
        {"target_uid": None, "related_uids": [], "evidence_uids": []},
        {"target_uid": "path-1", "related_uids": [], "evidence_uids": []},
    ])
    snapshot = StationSnapshot(
        topology={
            "modules": [
                {"uid": "module-1", "evidence_uids": []},
                {"uid": "module-2", "evidence_uids": ["ev-module-2"]},
            ],
            "strings": strings,
            "relations": {
                "series": series,
                "string_connections": [{
                    "string_uid": "s-2",
                    "uid": "link-2",
                    "inverter": {"status": "unresolved", "target_uid": None, "evidence_uids": []},
                    "mppt": {"status": "unresolved", "target_uid": None, "evidence_uids": []},
                    "terminal": {"status": "unresolved", "target_uid": None, "evidence_uids": []},
                }],
            },
        },
        evidence={"evidence": [
            {"uid": "ev-issue-1"},
            {"uid": "ev-module-2"},
            {"uid": "ev-string-2"},
        ]},
        issues={"issues": issues},
        report={},
    )

    first = snapshot.strings(1, 1)["items"][0]
    second = snapshot.strings(2, 1)["items"][0]
    detail = snapshot.strings(1, 10, string_uid="s-2")["item"]
    order = snapshot._index["string_order"]
    snapshot.strings(1, 10)

    assert (first["string"]["uid"], second["string"]["uid"]) == ("s-1", "s-2")
    assert [issue["target_uid"] for issue in detail["issues"]] == ["path-2", "other", None]
    assert issues.iterations == 1
    assert snapshot._index["string_order"] is order
