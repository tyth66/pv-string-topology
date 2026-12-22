"""Executable state-machine checks for job, input, lease and cleanup invariants."""

import pytest
pytest.importorskip("pv_service.lab")
from collections import deque
import logging
import random
from uuid import uuid4

from pv_service import lab, worker
from pv_service.database import Repository


logger = logging.getLogger(__name__)


TERMINAL = {"completed", "incomplete", "failed", "cancelled"}


def _violations(state: dict) -> list[str]:
    problems = []
    status = state["status"]
    if status == "running" and not (state["inputs"] and state["objects"] and not state["cleanup_pending"]):
        problems.append("running job must retain inputs and have no cleanup marker")
    if state["objects"] and not state["inputs"]:
        problems.append("objects cannot exist after the input registration is removed")
    if status in {"queued", "running"} and not (state["inputs"] and state["objects"] and not state["cleanup_pending"]):
        problems.append("active job must retain inputs and have no cleanup marker")
    if status in TERMINAL and not state["cleanup_pending"] and (state["inputs"] or state["objects"]):
        problems.append("terminal job without cleanup marker must not retain inputs or objects")
    return problems


def _next_states(state: dict):
    status = state["status"]
    if status == "new":
        yield {**state, "status": "queued", "inputs": True, "objects": True}
        return
    if status == "queued":
        yield {**state, "status": "running", "attempt": True}
        yield {**state, "status": "failed", "cleanup_pending": True}
        yield {**state, "status": "cancelled", "cleanup_pending": True}
        return
    if status == "running":
        for final in ("completed", "incomplete", "failed"):
            yield {**state, "status": final, "cleanup_pending": True}
        yield {**state, "status": "cancelled", "cleanup_pending": True, "attempt": False}
        return
    # terminal cleanup: failure leaves everything marked; successful sweep clears registration/objects.
    if state["cleanup_pending"]:
        yield state
        if state["objects"] and state["inputs"]:
            yield {**state, "objects": False}  # partial object deletion still keeps the durable marker
        yield {**state, "cleanup_pending": False, "inputs": False, "objects": False}


def test_abstract_lifecycle_exhaustively_preserves_invariants_and_catches_mutant():
    initial = {"status": "new", "attempt": False, "cleanup_pending": False, "inputs": False, "objects": False}
    queue = deque([initial])
    seen = {tuple(sorted(initial.items()))}
    while queue:
        state = queue.popleft()
        assert _violations(state) == [], state
        for following in _next_states(state):
            key = tuple(sorted(following.items()))
            if key not in seen:
                seen.add(key)
                queue.append(following)
    mutant = {**initial, "status": "running", "attempt": True, "inputs": False, "objects": False}
    assert _violations(mutant)


def test_real_repository_worker_and_storage_preserve_invariants_under_random_faults(tmp_path):
    for seed in range(6):
        rng = random.Random(seed)
        workspace = tmp_path / f"seed-{seed}"
        workspace.mkdir()
        settings = lab.LabSettings(database_url=f"sqlite:///{workspace / 'lab.db'}", work_root=workspace / "work")
        settings.work_root.mkdir()
        repository = Repository(settings)
        events: list[str] = []
        storage = lab.LabStorage(events)
        job_id = uuid4().hex
        created = False
        for step in range(12):
            storage.fail_delete = rng.random() < 0.35
            storage.fail_cleanup_unpublished = rng.random() < 0.2
            job = repository.get(job_id) if created else None
            status = job["status"] if job else None
            action = rng.choice(["sweep", "fail_toggle"]) if not created else rng.choice(
                ["claim", "cancel", "sweep", "fail_toggle"]
                if status in {"queued", "running"} else ["sweep", "fail_toggle"]
            )
            if not created:
                repository.create("lab", "lab", job_id, {"main.pdf": "a" * 64}, None)
                storage.put_inputs(job_id, {"main.pdf": b"drawing"}, contract={})
                created = True
                continue
            if action == "claim" and status == "queued":
                repository.claim(job_id, f"attempt-{step}")
            elif action == "cancel" and status in {"queued", "running"}:
                changed, was_claimed = repository.cancel_with_claim_state(job_id, "lab")
                if changed and not was_claimed:
                    try:
                        storage.delete_inputs(job_id)
                    except RuntimeError as error:
                        logger.warning("simulated queued cancel cleanup failed: %s", type(error).__name__)
            elif action == "sweep":
                worker.sweep_pending_cleanups(
                    dependencies=lab._dependencies(settings, repository, storage, lab.LabRedis()), limit=5
                )
            else:
                storage.fail_delete = not storage.fail_delete
                storage.fail_cleanup_unpublished = not storage.fail_cleanup_unpublished
            if not created:
                continue
            current = repository.get(job_id)
            assert current is not None
            snapshot = storage.snapshot()
            registered = any(item["job_id"] == job_id for item in snapshot["inputs"])
            objects = any(key.startswith(f"jobs/{job_id}/") for key in snapshot["objects"])
            progress = current.get("progress") or {}
            state = {
                "status": current["status"],
                "attempt": current.get("attempt") is not None,
                "cleanup_pending": bool(progress.get("cleanup_pending")),
                "inputs": registered,
                "objects": objects,
            }
            assert _violations(state) == [], (seed, step, action, state)
        repository.close()
