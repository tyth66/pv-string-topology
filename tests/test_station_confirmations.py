from __future__ import annotations

import pytest

from pv_agent.station_confirmations import _digest, validate_document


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
