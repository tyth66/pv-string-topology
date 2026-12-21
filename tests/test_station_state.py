from __future__ import annotations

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
