"""High-level extraction and publication shared by both entry points."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from pv_topology.contracts import ARTIFACT_PATHS, stamp_artifact
from pv_topology.extract.access.region import apply_region_access
from pv_topology.workspace import TaskStore

from .planning import ExtractionPlan, prepare_plan
from .regions import run_regions, task_cache_roots
from .station import compile_topology, match_access, merge_wiring
from .validation import validate_station


def publish(store: TaskStore, plan: ExtractionPlan, artifacts: dict, staging: Path) -> dict:
    """Install a complete station under the task lock, rolling back failed replacements."""
    directory = store.task_directory(plan.task_id)
    config = dict(plan.config)
    config.pop("scope", None)
    config.pop("unit_bounds", None)
    if "calibration" in config:
        config["calibration"] = {k: v for k, v in config["calibration"].items() if k != "access_tables"}
    files = {"settings.json": config, "units.json": plan.ledger,
             "corrections.json": stamp_artifact("corrections", {"corrections": plan.changes})}
    for role, data in artifacts.items():
        files[ARTIFACT_PATHS[role]] = stamp_artifact(role, data)
    for relative, data in files.items():
        store.write_json(staging / relative, data)

    # Keep unrelated task files (including runner reports). Install result.json last.
    staged_regions = list((staging / "regions").glob("*"))
    with ExitStack() as rollback:
        for path in [*staged_regions, *(staging / name for name in files)]:
            relative = path.relative_to(staging)
            target = directory / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.exists():
                backup = staging / "previous" / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                target.replace(backup)
                rollback.callback(backup.replace, target)
            path.replace(target)
            rollback.callback(target.replace, path)
        rollback.pop_all()
    return files[ARTIFACT_PATHS["result"]]


def extract(store: TaskStore, task_id: str, config: dict | None = None, *,
            join=apply_region_access, use_cache=True) -> dict:
    """Measure every planned region and publish the station in a single call."""
    with store.lock(task_id):
        plan = prepare_plan(store, task_id, config)
        directory = store.task_directory(task_id)
        with TemporaryDirectory(dir=directory) as work:
            staging = Path(work)
            roots = task_cache_roots(directory) if use_cache else ()
            observations = run_regions(staging, plan.task, plan.ledger, plan.regions, plan.config,
                                       cache_root=directory if use_cache else None,
                                       cache_roots=roots[1:], use_cache=use_cache)
            merged = merge_wiring(plan, observations)
            connected = match_access(plan, merged, join=join)
            topology = compile_topology(connected["manifest"])
            artifacts = validate_station(plan, connected, topology)
            return publish(store, plan, artifacts, staging)
