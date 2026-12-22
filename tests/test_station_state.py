from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest

from pv_agent.station_state import StationReviewStateStore, StationStateConflict
from pv_topology.contracts.station_review_state import advance_station_review_state


def test_station_review_state_is_revisioned_and_namespaced(tmp_path):
    store = StationReviewStateStore(tmp_path, ["dc", "ac"])

    initial = store.load()
    processing = store.transition(phase="booklet_processing")
    running = store.transition(phase="running", booklet_id="dc", detail={"attempt": "a1"})

    assert initial["revision"] == 0
    assert processing["revision"] == 1
    assert running["revision"] == 2
    assert running["booklets"]["dc"] == {"phase": "running", "revision": 2, "attempt": "a1"}
    assert running["booklets"]["ac"]["phase"] == "pending"


def test_station_review_state_rejects_stale_revision(tmp_path):
    store = StationReviewStateStore(tmp_path, ["dc"])
    store.load()
    current = store.transition(phase="booklet_processing")
    stale = advance_station_review_state(current, phase="booklet_barrier")
    store.transition(phase="candidate_generation")

    with pytest.raises(StationStateConflict, match="revision changed"):
        store.save(stale, expected_revision=current["revision"])


def test_station_review_state_serializes_independent_store_instances(tmp_path, monkeypatch):
    first = StationReviewStateStore(tmp_path, ["dc"])
    second = StationReviewStateStore(tmp_path, ["dc"])
    first.load()
    barrier = threading.Barrier(2)

    from pv_agent import station_state

    original_write = station_state.write_json_atomic

    def delayed_write(path, data):
        if str(path).endswith("station_review_state.json"):
            time.sleep(0.05)
        return original_write(path, data)

    monkeypatch.setattr(station_state, "write_json_atomic", delayed_write)

    def transition(store, phase):
        barrier.wait()
        return store.transition(phase=phase)

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(transition, first, "booklet_processing"),
            executor.submit(transition, second, "candidate_generation"),
        ]
        [future.result() for future in futures]

    assert first.load()["revision"] == 2


def test_station_review_ready_state_requires_publish_proof(tmp_path):
    store = StationReviewStateStore(tmp_path, ["dc"])
    store.load()

    with pytest.raises(ValueError, match="publish proof"):
        store.transition(phase="ready_to_publish")

    ready = store.transition(
        phase="ready_to_publish",
        detail={
            "topology_digest": "topology-1",
            "confirmation_topology_digest": "topology-0",
            "confirmation_digest": "confirmation-1",
            "version": "version-1",
        },
    )
    assert ready["station_review"]["version"] == "version-1"

    published = store.transition(
        phase="published",
        detail={
            "topology_digest": "topology-1",
            "confirmation_topology_digest": "topology-0",
            "confirmation_digest": "confirmation-1",
            "version": "version-1",
        },
    )
    assert published["phase"] == "published"
    with pytest.raises(ValueError, match="cannot be overwritten"):
        store.transition(phase="ready_to_publish", detail={
            "topology_digest": "topology-2",
            "confirmation_topology_digest": "topology-1",
            "confirmation_digest": "confirmation-2",
            "version": "version-2",
        })
