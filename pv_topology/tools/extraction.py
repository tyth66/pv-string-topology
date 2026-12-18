"""High-level extraction and publication shared by both entry points."""

from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory

from pv_topology.contracts import ARTIFACT_PATHS, stamp_artifact
from pv_topology.extract.access.region import apply_region_access
from pv_topology.workspace import TaskStore
from pv_topology.workspace.artifacts import ArtifactCache

from .planning import ExtractionPlan, prepare_plan, reconcile_revisions, saved_settings
from .regions import run_regions, task_cache_roots
from .station import compile_topology, match_access, merge_wiring
from .validation import validate_station


def publish(store: TaskStore, plan: ExtractionPlan, artifacts: dict, staging: Path, *,
            selection: dict | None = None, clear_selection: bool = False) -> dict:
    """Install a complete station under the task lock, rolling back failed replacements."""
    directory = store.task_directory(plan.task_id)
    from .candidate_versions import require_unfrozen

    require_unfrozen(directory)
    if selection is not None and clear_selection:
        raise ValueError("A publication cannot both install and clear candidate selection.")
    config = saved_settings(plan.config)
    files = {"settings.json": config, "units.json": plan.ledger,
             "corrections.json": stamp_artifact("corrections", {"corrections": plan.changes})}
    if selection is not None:
        files["candidates/selection.json"] = selection
    for role, data in artifacts.items():
        files[ARTIFACT_PATHS[role]] = stamp_artifact(role, data)
    for relative, data in files.items():
        store.write_json(staging / relative, data)

    # Keep unrelated task files (including runner reports). Install result.json last.
    staged_regions = list((staging / "regions").glob("*"))
    staged_artifacts = list((staging / ".artifacts").glob("*"))
    with ExitStack() as rollback:
        for path in [*staged_regions, *staged_artifacts, *(staging / name for name in files)]:
            relative = path.relative_to(staging)
            target = directory / relative
            missing = []
            parent = target.parent
            while parent != directory and not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for path_parent in reversed(missing):
                path_parent.mkdir()
                rollback.callback(path_parent.rmdir)
            if target.exists():
                backup = staging / "previous" / relative
                backup.parent.mkdir(parents=True, exist_ok=True)
                target.replace(backup)
                rollback.callback(backup.replace, target)
            path.replace(target)
            rollback.callback(target.replace, path)
        if clear_selection:
            target = directory / "candidates" / "selection.json"
            if target.exists() or target.is_symlink():
                backup = staging / "previous" / "candidates" / "selection.json"
                backup.parent.mkdir(parents=True, exist_ok=True)
                target.replace(backup)
                rollback.callback(backup.replace, target)
        rollback.pop_all()
    store.stations.pop(plan.task_id, None)
    if plan.station is not None:
        store.stations[plan.task_id] = store.station_revision(plan.task_id), plan.station
    return files[ARTIFACT_PATHS["result"]]


def extract(store: TaskStore, task_id: str, config: dict | None = None, *,
            join=apply_region_access, use_cache=True) -> dict:
    """Measure every planned region and publish the station in a single call."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        from .candidate_versions import require_unfrozen

        require_unfrozen(directory)
        plan = prepare_plan(store, task_id, config)
        with TemporaryDirectory(dir=directory) as work:
            staging = Path(work)
            cache = ArtifactCache(directory, staging=staging) if use_cache else None
            roots = task_cache_roots(directory) if use_cache else ()
            records = {} if plan.revisions else None
            observations = run_regions(staging, plan.task, plan.ledger, plan.regions, plan.config,
                                       cache_root=directory if use_cache else None,
                                       cache_roots=roots[1:], use_cache=use_cache, collected_records=records)
            # Each new invalidation removes an active judgment. Reuse the same measurements.
            while True:
                merged = merge_wiring(plan, observations, cache=cache)
                connected = match_access(plan, merged, join=join, cache=cache)
                topology = compile_topology(connected["manifest"], cache=cache)
                artifacts = validate_station(plan, connected, topology, cache=cache)
                if not reconcile_revisions(plan, artifacts, records):
                    break
            result = publish(store, plan, artifacts, staging, clear_selection=True)
            invalidations = getattr(plan, "invalidations", None)
            return {**result, "invalidations": invalidations} if invalidations else result
