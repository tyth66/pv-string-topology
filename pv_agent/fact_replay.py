"""Reproduce an adopted computation using only the original drawings and the Python archive."""
import asyncio
from dataclasses import asdict
from gzip import GzipFile
from hashlib import sha256
from io import BytesIO
from shlex import join
import tarfile
from time import perf_counter

from pv_topology.contracts.facts import parse_facts, parse_replay_output
from pv_topology.workflow.fact_replay import ReplayRecord
from pv_topology.workflow.fact_validation import validate
from pv_topology.interfaces.compute import calculate
from pv_topology.workspace.engine_proofs import load_engine_proofs
from pv_topology.workspace.fact_replay import load_replay, save_replay

from .pi_sandbox import MAX_FACT_FILE, MAX_WORKSPACE, drawing_sandbox, sandbox_references


_PACKAGES = ("python -I -c 'import platform; print(platform.python_version(), platform.machine())' "
             "&& python -I -m pip list --disable-pip-version-check --format=freeze")


def _script_archive(files):
    # The same sources must yield the same receipt across workers and workspace restores.
    buffer = BytesIO()
    with GzipFile(fileobj=buffer, mode="wb", mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode="w|") as tar:
            for path, data in sorted(files.items()):
                info = tarfile.TarInfo(path)
                info.size = len(data)
                tar.addfile(info, BytesIO(data))
    return buffer.getvalue()


async def replay_facts(settings, workspace, context, raw, *, task_id, output, budget):
    engine_proofs = load_engine_proofs(output, raw)
    report = await calculate("replay_check", validate, raw, cached=True, context=context, task_id=task_id, engine_proofs=engine_proofs)
    if "REPLAY_REQUIRED" not in report.blocking:
        return asdict(report)
    if len(report.blocking) > 1:
        # A program may locate a route the default observer could not disambiguate.
        # Recheck the complete report after running it. Conflicts cannot be deferred.
        targets = {path for job in parse_facts(raw)["computations"] if job.get("source") != "engine"
                   for path in job["fact_paths"]}
        for issue in report.issues:
            if issue["severity"] != "blocking" or issue["code"] == "REPLAY_REQUIRED":
                continue
            if issue["code"] != "SERIES_OWNER_UNRESOLVED" or targets.isdisjoint(issue["fields"]):
                return asdict(report)

    if paths := parse_facts(raw).get("scripts"):
        files = {}
        size = 0
        for path in paths:
            try:
                files[path] = await workspace.read(path)
            except ValueError as exc:
                return _failure(report, path, "REPLAY_SCRIPT_UNAVAILABLE", str(exc))
            size += len(files[path])
            if size > MAX_WORKSPACE:
                return _failure(report, path, "REPLAY_SCRIPTS_TOO_LARGE", "Selected sources exceed 64 MiB")
        scripts = await asyncio.to_thread(_script_archive, files)
        if len(scripts) > MAX_WORKSPACE:
            return _failure(report, path, "REPLAY_SCRIPTS_TOO_LARGE", "Archive exceeds 64 MiB")
    else:
        scripts = await workspace.snapshot(scripts_only=True)
    await workspace.suspend()
    return await _execute(settings, context, raw, report, scripts, task_id, budget, output=output,
                          engine_proofs=engine_proofs)


async def replay_archive(settings, context, raw, *, task_id, folder, budget):
    """Recheck the trusted archive after workspace cleanup, including its original runtime."""
    replay, scripts = await asyncio.to_thread(load_replay, folder)
    engine_proofs = load_engine_proofs(folder, raw)
    report = await calculate("replay_check", validate, raw, cached=True, context=context, task_id=task_id, replay=replay,
                                     engine_proofs=engine_proofs)
    if report.blocking:
        return asdict(report)
    budget.reserve_tool_call("lead")
    return await _execute(settings, context, raw, report, scripts, task_id, budget, archived=replay,
                          engine_proofs=engine_proofs)


async def _execute(settings, context, raw, report, scripts, task_id, budget, *, output=None, archived=None,
                   engine_proofs=None):
    results = {}
    environment = archived.environment if archived else {}
    doc = parse_facts(raw)
    jobs = [job for job in doc["computations"] if (job.get("source") or "program") == "program"]
    timings = []
    for index, job in enumerate(jobs):
        if index:
            budget.reserve_tool_call("lead")
        record: dict = {}
        started = perf_counter()
        async with drawing_sandbox(settings, context.source, "/inputs/" + context.filenames["main"],
                                   record, references=sandbox_references(context)) as clean:
            ready = perf_counter()
            code, packages = await clean.command(_PACKAGES)
            if code or not packages.strip() or len(packages) >= 32768:
                raise RuntimeError(f"Cannot capture the replay environment (exit {code}): {packages[:500]}")
            actual = dict(image=settings.sandbox_image, engine_sha256=record["engine_sha256"], packages=packages)
            if environment and environment != actual:
                raise RuntimeError("Replay environment changed")
            environment = actual
            await clean.restore(scripts)
            running = perf_counter()
            code, log = await clean.command(join(job["argv"]))
            timings.append(dict(startup_ms=round((ready-started)*1000, 3),
                                execution_ms=round((perf_counter()-running)*1000, 3)))
            report.diagnostics["replays"] = timings
            if code:
                return _failure(report, job["id"], "REPLAY_FAILED", log)
            try:
                results[job["id"]] = parse_replay_output(await clean.read(job["outputs"][0], limit=MAX_FACT_FILE))
            except ValueError as exc:
                return _failure(report, job["id"], "REPLAY_OUTPUT_INVALID", str(exc))

    replay = ReplayRecord(task_id, context.inventory_id, report.facts_digest, report.rules,
                          sha256(scripts).hexdigest(), environment, results)
    checked = await calculate("replay_check", validate, raw, cached=True, context=context, task_id=task_id, replay=replay,
                                      engine_proofs=engine_proofs)
    checked.diagnostics["replays"] = timings
    if checked.blocking:
        return asdict(checked)
    if archived is not None and replay.replay_id != archived.replay_id:
        return _failure(checked, task_id, "REPLAY_ARCHIVE_MISMATCH", "Reproduced outputs differ from the archive")
    if archived is None:
        await asyncio.to_thread(save_replay, output, replay, scripts)
    return dict(asdict(checked), replay_id=archived.replay_id if archived else replay.replay_id)


def _failure(report, job_id, code, reason):
    report.issues = [issue for issue in report.issues if issue["code"] != "REPLAY_REQUIRED"]
    report.issue(code, job_id, reason=reason[:1500])
    return asdict(report)
