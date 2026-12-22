"""Mandatory cleanup capability contracts must fail loudly when missing."""

import asyncio
from types import SimpleNamespace

import pytest
pytest.importorskip("pv_service.lab")

from pv_service import api, worker
from pv_service.protocols import CleanupRepository, CleanupStorage
from test_service_worker import FakeRedis, FakeRepository, FakeStorage, make_job


def test_fake_and_real_capability_sets_satisfy_protocols():
    repository = FakeRepository(make_job("job-protocols"))
    storage = FakeStorage(FakeRedis(), repository)
    assert isinstance(repository, CleanupRepository)
    assert isinstance(storage, CleanupStorage)


def test_missing_cleanup_capabilities_fail_loudly():
    with pytest.raises(AttributeError):
        asyncio.run(api._abort_enqueue(SimpleNamespace(), "job-protocols", "lab"))
    with pytest.raises(AttributeError):
        worker._cleanup_pending_inputs(SimpleNamespace())
    with pytest.raises(AttributeError):
        worker._abort_unclaimed(SimpleNamespace(), "job-protocols", SimpleNamespace())
    with pytest.raises(AttributeError):
        worker._cleanup_pending_jobs(
            SimpleNamespace(), SimpleNamespace(), None, SimpleNamespace(), limit=1
        )
