"""One cancellable interpreter per active station attempt, never shared with a sandbox."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager, suppress
from contextvars import ContextVar
from multiprocessing import Pipe
from multiprocessing.connection import Connection
import os
import signal
import subprocess
import sys
from time import time
from typing import Any
from functools import lru_cache

from pv_topology.contracts.boundary import boundary_adapter
from pv_topology.workflow.source_cache import SourceCache, stats_delta


_timings: ContextVar[dict[str, float] | None] = ContextVar("calculation_timings", default=None)


@contextmanager
def measure_stage(name: str):
    from time import perf_counter

    timings = _timings.get()
    start = perf_counter()
    try:
        yield
    finally:
        if timings is not None:
            timings[name] = round(timings.get(name, 0) + perf_counter() - start, 6)


@boundary_adapter
def _serve(fd: int) -> None:
    # This private socket is inherited by the trusted worker only. No listening endpoint.
    os.set_inheritable(fd, False)
    cache = SourceCache()
    with Connection(fd) as channel:
        while True:
            try:
                fn, args, kwargs, cached = channel.recv()
            except EOFError:
                return
            if cached:
                kwargs["cache"] = cache
            before = cache.stats()
            stages: dict[str, float] = {}
            _timings.set(stages)
            try:
                value = fn(*args, **kwargs)
            except Exception as exc:
                channel.send((False, exc, time(), stats_delta(before, cache.stats()), stages))
            else:
                channel.send((True, value, time(), stats_delta(before, cache.stats()), stages))
                del value
            del fn, args, kwargs


class _Interpreter:
    def __init__(self, audit):
        self.audit = audit
        self.lock = asyncio.Lock()
        self.process: subprocess.Popen | None = None
        self.channel: Connection

    def start(self):
        self.channel, peer = Pipe()
        with peer:
            fd = peer.fileno()
            try:
                self.process = subprocess.Popen(
                    [sys.executable, "-c", f"from pv_topology.interfaces.compute import _serve; _serve({fd})"],
                    pass_fds=(fd,), stdin=subprocess.DEVNULL, start_new_session=True,
                )
            except OSError:
                self.channel.close()
                raise

    async def close(self):
        process = self.process
        if process is None:
            return
        self.process = None
        try:
            # All computational children belong to this attempt's own process group.
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            await asyncio.to_thread(process.wait)
        finally:
            self.channel.close()

    def exchange(self, request):
        self.channel.send(request)
        return self.channel.recv()

    async def run(self, phase, request):
        async with self.lock:
            if self.process is None:
                self.start()
            record = {"phase": phase, "started": time()}
            self.audit.record("runtime", "compute_start", **record)
            try:
                ok, result, stopped, cache, stages = await asyncio.to_thread(self.exchange, request)
            except asyncio.CancelledError:
                record["cancelled"] = time()
                await self.close()
                record.update(stopped=time(), released=time(), status="cancelled")
                raise
            except (EOFError, BrokenPipeError, ConnectionResetError) as exc:
                await self.close()
                record.update(stopped=time(), released=time(), status="lost")
                raise RuntimeError(f"Calculation process stopped during {phase}") from exc
            else:
                record.update(stopped=stopped, returned=time(), cache=cache, stages=stages, status="ok" if ok else "error")
                if not ok:
                    record["error_type"] = type(result).__name__
                    raise result
                return result
            finally:
                self.audit.record("runtime", "compute_end", **record)


_current: ContextVar[_Interpreter | None] = ContextVar("station_calculation", default=None)


@asynccontextmanager
async def calculation_session(audit):
    worker = _Interpreter(audit)
    token = _current.set(worker)
    try:
        yield
    finally:
        _current.reset(token)
        await worker.close()
        audit.record("runtime", "compute_released", released=time())


async def calculate(phase: str, fn, *args, cached: bool = False, local_run=asyncio.to_thread, **kwargs) -> Any:
    """Only service-owned functions and validated worker objects enter the private pipe."""
    worker = _current.get()
    if worker is None:
        if cached and "context" in kwargs:
            kwargs["cache"] = kwargs["context"].source_cache
        return await local_run(fn, *args, **kwargs)
    return await worker.run(phase, (fn, args, kwargs, cached))


@lru_cache(maxsize=1)
def _store(root, runs):
    from pv_topology.workspace.store import TaskStore

    return TaskStore(root, runs=runs)


def _with_store(fn, root, runs, *args, **kwargs):
    return fn(_store(root, runs), *args, **kwargs)


async def calculate_with_store(phase, fn, store, *args, **kwargs):
    if _current.get() is None:
        return await calculate(phase, fn, store, *args, **kwargs)
    return await calculate(phase, _with_store, fn, store.root, store.runs, *args, **kwargs)
