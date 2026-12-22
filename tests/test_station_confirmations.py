from __future__ import annotations

import json

import pytest

from pv_agent.station_confirmations import _digest, reset_for_topology, validate_document


def _batch(confirmation_id, registration_id):
    return {
        "confirmation_id": confirmation_id,
        "unit_ids": ["unit-1"],
        "source_refs": [{"unit_id": "unit-1"}],
        "observation": "原图已查看。",
        "decisions": [{
            "registration_id": registration_id,
            "judgment": "matched",
            "status": "confirmed",
            "evidence_class": "direct",
            "basis": ["title"],
            "reason": "标题和编号一致。",
        }],
        "model": "test-model",
    }


def test_station_confirmation_rejects_registration_repeated_across_batches():
    batches = [_batch("confirmation-1", "registration-1"), _batch("confirmation-2", "registration-1")]
    document = {"schema_version": 1, "batches": batches, "digest": _digest(batches)}

    with pytest.raises(ValueError, match="repeated registrations"):
        validate_document(document, expected_ids={"registration-1"})


def test_station_confirmation_cannot_be_reused_for_a_new_topology():
    batches = [_batch("confirmation-1", "registration-1")]
    document = {
        "schema_version": 1,
        "batches": batches,
        "digest": _digest(batches),
        "topology_digest": "topology-old",
    }

    with pytest.raises(ValueError, match="topology digest"):
        validate_document(
            document,
            expected_ids={"registration-1"},
            topology_digest="topology-new",
        )


def test_station_confirmation_reset_preserves_stale_attempt_and_starts_empty(tmp_path):
    batches = [_batch("confirmation-1", "registration-1")]
    path = tmp_path / "station_confirmations.json"
    path.write_text(json.dumps({
        "schema_version": 1,
        "batches": batches,
        "digest": _digest(batches),
        "topology_digest": "topology-old",
    }), encoding="utf-8")

    current = reset_for_topology(tmp_path, "topology-new")

    assert current == {
        "schema_version": 1,
        "batches": [],
        "digest": _digest([]),
        "topology_digest": "topology-new",
    }
    history = list((tmp_path / "station_confirmations.history").glob("*.json"))
    assert len(history) == 1
