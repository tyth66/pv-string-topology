"""Task-bound Python dispatch for the professional operations."""
from typing import Any

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass
from functools import partial
from inspect import getdoc
from pathlib import Path
from tempfile import TemporaryDirectory
import shutil

from types import SimpleNamespace

from pydantic import TypeAdapter

from pv_topology.tools.regions import source_errors
from pv_topology.tools.survey import measure_batch, trial_plan, trial_summary, compare_scope
from pv_topology.workspace.io import read_json, write_json_atomic
from pv_topology.workspace import TaskStore
from . import operations
from .compute import calculate, calculate_with_store
from .professional import register_tools


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict


async def _wait_until_done(awaitable):
    """Keep waiting through caller cancellation until an executor task has stopped."""
    future = asyncio.ensure_future(awaitable)
    interrupted = False
    while True:
        try:
            await asyncio.shield(future)
            return interrupted
        except asyncio.CancelledError:
            if future.done() and future.cancelled():
                raise
            interrupted = True


def _operation(store, name, params):
    token = operations.bound_store.set(store)
    try:
        if name == "extract":
            return operations.extract(**params)
        if name == "view_unit":
            return operations.view_unit(**params)
        raise ValueError("Unexpected isolated professional operation")
    finally:
        operations.bound_store.reset(token)


class LocalTools:
    def __init__(self, root):
        self.store = TaskStore(root)
        self.executor = ThreadPoolExecutor(max_workers=1)
        self.trial: Any = None
        self.functions = {}
        for function in (operations.discover, operations.view_unit, operations.classify_units,
                         operations.extract, operations.read_artifact):
            self.tool()(function)
        register_tools(self, self.store, lambda fn: fn, operations._glyph_reply)

    def tool(self):
        def register(function):
            self.functions[function.__name__] = function
            return function
        return register

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        interrupted = False
        if self.trial is not None:
            self.trial.cancel()
            interrupted |= await _wait_until_done(asyncio.gather(self.trial, return_exceptions=True))
        interrupted |= await _wait_until_done(
            asyncio.to_thread(self.executor.shutdown, wait=True, cancel_futures=True))
        if self.trial is not None:
            self.temp.cleanup()
        if interrupted:
            raise asyncio.CancelledError

    async def run(self, fn, *args, **kwargs):
        call = partial(fn, *args, **kwargs)
        return await asyncio.get_running_loop().run_in_executor(self.executor, copy_context().run, call)

    def start_survey(self, task_id, *, measure=True):
        self.directory = self.store.task_directory(task_id)
        self.scope = self.directory / "initial_scope.json"
        self.report = self.directory / "first_trial.json"
        task = self.store.read_task(task_id)
        self.digests = {k: [v["sha256"], v.get("drawing_sha256")] for k, v in task["sources"].items()}
        if self.scope.exists():
            saved = read_json(self.scope)
            if saved["task_id"] != task_id or saved["digests"] != self.digests or saved["observation_version"] != 1:
                raise ValueError("Initial scope belongs to another input version")
        if measure and self.trial is None and not self.report.exists():
            units = self.store.read_artifact(task_id, "units")["units"]
            plan = trial_plan(task_id, task, units, inputs=self.store.station_inputs(task_id, task))
            plan.trial_observation_root = self.directory
            self.temp = TemporaryDirectory()
            self.trial = asyncio.create_task(self._measure(plan))

    async def _measure(self, plan):
        batches = []
        # Bound time on the single worker so drawing views can run between batches.
        batch_size = 4
        for start in range(0, len(plan.regions), batch_size):
            regions = plan.regions[start:start + batch_size]
            batches.append(await calculate("trial_batch", measure_batch, plan, Path(self.temp.name), regions, local_run=self.run))
        if len(plan.regions) > 1 and (errors := await self.run(source_errors, plan.task)):
            raise ValueError(next(iter(errors.values())))
        return await calculate("trial_summary", trial_summary, plan, batches, Path(self.temp.name), local_run=self.run)

    def freeze_scope(self, task_id, count):
        if not self.scope.exists():
            ledger = self.store.read_artifact(task_id, "units")
            write_json_atomic(self.scope, dict(task_id=task_id, decisions=ledger["decisions"], views=ledger.get("views", []),
                                               digests=self.digests, count=count, observation_version=1))

    async def compare(self, *, wait=False):
        if not self.report.exists():
            if not wait and not self.trial.done():
                return {"status": "running", "next": "Continue original investigation or read_artifact(role='first_trial')"}
            try:
                trial = await self.trial
            except (ValueError, OSError) as error:
                trial = {"regions": [], "topology": None, "problems": [
                    {"type": "first_trial_failed", "reason": str(error)[:300]}]}
            if trial["regions"]:
                cache = self.directory / "first_measurement"
                await self.run(shutil.copytree, self.temp.name, cache, dirs_exist_ok=True)
            write_json_atomic(self.report, trial)
        else:
            trial = read_json(self.report)
        return compare_scope(trial, read_json(self.scope))

    async def list_tools(self):
        return [ToolSpec(name, getdoc(fn) or "", TypeAdapter(fn).json_schema()) for name, fn in self.functions.items()]

    async def call_tool(self, name, params):
        if name in {"view_unit", "extract"}:
            result = await calculate_with_store(name, _operation, self.store, name, params)
        else:
            token = operations.bound_store.set(self.store)
            try:
                result = await self.run(self.functions[name], **params)
            finally:
                operations.bound_store.reset(token)
        if isinstance(result, dict):
            return SimpleNamespace(structured_content=result, content=[])
        return SimpleNamespace(structured_content=None, content=[
            SimpleNamespace(type="image", mime_type="image/png", data=base64.b64encode(item.data).decode("ascii"))
            if isinstance(item, operations.Image) else item for item in result
        ])
