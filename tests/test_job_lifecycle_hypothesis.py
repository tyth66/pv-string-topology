"""Hypothesis-generated sequences for the concrete job cleanup lifecycle."""

from contextlib import suppress
from pathlib import Path
import tempfile
from uuid import uuid4

import pytest
pytest.importorskip("pv_service.lab")

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import example, given, settings, strategies as st

from pv_service import lab, worker
from pv_service.database import Repository
from test_job_lifecycle_state_machine import _violations


ACTIONS = st.sampled_from([
    "claim", "cancel", "abort_enqueue", "abort_unclaimed", "finish_failed", "sweep", "fail_toggle",
])


@given(actions=st.lists(ACTIONS, max_size=12))
@settings(max_examples=20, deadline=None, derandomize=True)
@example(actions=["claim", "finish_failed", "fail_toggle", "sweep", "sweep"])
@example(actions=["abort_enqueue", "fail_toggle", "sweep"])
@example(actions=["claim", "cancel", "fail_toggle", "sweep", "sweep"])
def test_hypothesis_generated_lifecycle_sequences_preserve_invariants(actions):
    with tempfile.TemporaryDirectory() as temp:
        workspace = Path(temp)
        settings = lab.LabSettings(
            database_url=f"sqlite:///{workspace / 'lab.db'}", work_root=workspace / "work"
        )
        settings.work_root.mkdir()
        repository = Repository(settings)
        storage = lab.LabStorage([])
        job_id = uuid4().hex
        repository.create("lab", "lab", job_id, {"main.pdf": "a" * 64}, None)
        storage.put_inputs(job_id, {"main.pdf": b"drawing"}, contract={})
        try:
            for index, action in enumerate(actions):
                setting = storage
                current = repository.get(job_id)
                assert current is not None
                status = current["status"]
                if action == "claim" and status == "queued":
                    repository.claim(job_id, f"attempt-{index}")
                elif action == "cancel" and status in {"queued", "running"}:
                    changed, was_claimed = repository.cancel_with_claim_state(job_id, "lab")
                    if changed and not was_claimed:
                        with suppress(RuntimeError):
                            setting.delete_inputs(job_id)
                elif action == "abort_enqueue" and status == "queued":
                    if repository.abort_enqueue(job_id, "lab"):
                        with suppress(RuntimeError):
                            setting.delete_inputs(job_id)
                elif action == "abort_unclaimed" and status == "queued":
                    repository.abort_unclaimed(job_id)
                elif action == "finish_failed" and status == "running":
                    attempt = current.get("attempt")
                    assert isinstance(attempt, str)
                    repository.finish(job_id, attempt, "failed", {"error": "lab", "cleanup_pending": True})
                elif action == "sweep":
                    worker.sweep_pending_cleanups(
                        dependencies=lab._dependencies(settings, repository, setting, lab.LabRedis()),
                        limit=5,
                    )
                elif action == "fail_toggle":
                    storage.fail_delete = not storage.fail_delete
                    storage.fail_cleanup_unpublished = not storage.fail_cleanup_unpublished
                current = repository.get(job_id)
                assert current is not None
                snapshot = storage.snapshot()
                registered = any(item["job_id"] == job_id for item in snapshot["inputs"])
                objects = any(key.startswith(f"jobs/{job_id}/") for key in snapshot["objects"])
                state = {
                    "status": current["status"],
                    "attempt": current.get("attempt") is not None,
                    "cleanup_pending": bool((current.get("progress") or {}).get("cleanup_pending")),
                    "inputs": registered,
                    "objects": objects,
                }
                assert _violations(state) == [], (index, action, state)
        finally:
            repository.close()
