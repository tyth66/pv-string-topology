"""High-level extraction and publication shared by both entry points."""

from contextlib import ExitStack
from pathlib import Path
from typing import Any
from tempfile import TemporaryDirectory

from pv_topology.contracts import ARTIFACT_PATHS, stamp_artifact
from pv_topology.extract.access.region import apply_region_access
from pv_topology.workspace import TaskStore
from pv_topology.workspace.freeze import require_unfrozen
from pv_topology.workspace.artifacts import ArtifactCache
from pv_topology.workflow import review as review_workflow

from .planning import ExtractionPlan, prepare_plan, reconcile_revisions, saved_settings
from .regions import run_regions, task_cache_roots
from .repairs import empty_summary, prepare_rejections, run_auto_repairs
from .review import review_focus
from .station import compile_topology, match_access, merge_wiring
from .validation import validate_station


def publish(store: TaskStore, plan: ExtractionPlan, artifacts: dict, staging: Path, *,
            selection: dict | None = None, clear_selection: bool = False,
            extra_files: dict[str, object] | None = None) -> dict:
    """Install a complete station under the task lock, rolling back failed replacements."""
    directory = store.task_directory(plan.task_id)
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
    if extra_files:
        files.update(extra_files)
    for relative, data in files.items():
        store.write_json(staging / relative, data)

    # Keep unrelated task files (including runner reports). Install result.json last.
    staged_regions = list((staging / "regions").glob("*"))
    staged_artifacts = list((staging / ".artifacts").glob("*"))
    with ExitStack() as rollback:
        for path in [*staged_regions, *staged_artifacts, *(staging / name for name in files)]:
            relative_path = path.relative_to(staging)
            target = directory / relative_path
            missing = []
            parent = target.parent
            while parent != directory and not parent.exists():
                missing.append(parent)
                parent = parent.parent
            for path_parent in reversed(missing):
                path_parent.mkdir()
                rollback.callback(path_parent.rmdir)
            if target.exists():
                backup = staging / "previous" / relative_path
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
    if not extra_files or "result/review_groups.json" not in extra_files:
        (directory / "result" / "review_groups.json").unlink(missing_ok=True)
    store.stations.pop(plan.task_id, None)
    if plan.station is not None:
        store.cache_station(plan.task_id, store.station_revision(plan.task_id), plan.station)
    return files[ARTIFACT_PATHS["result"]]


def extract(store: TaskStore, task_id: str, config: dict | None = None, *,
            join=apply_region_access, use_cache=True) -> dict:
    """Measure every planned region, run deterministic repairs, and publish the station."""
    repair_control = {}
    if isinstance(config, dict) and "auto_repair" in config:
        repair_control = config["auto_repair"]
        config = {key: value for key, value in config.items() if key != "auto_repair"}
    if repair_control is None:
        repair_control = {}
    if not isinstance(repair_control, dict):
        raise ValueError("auto_repair must be an object")
    unknown = sorted(set(repair_control) - {"reject", "disable", "enabled"})
    if unknown:
        raise ValueError(f"Unsupported auto_repair fields: {unknown}")
    if "disable" in repair_control and not isinstance(repair_control["disable"], bool):
        raise ValueError("auto_repair.disable must be a boolean")
    if "enabled" in repair_control and not isinstance(repair_control["enabled"], bool):
        raise ValueError("auto_repair.enabled must be a boolean")
    disabled = repair_control.get("disable") is True or repair_control.get("enabled") is False
    rejections = repair_control.get("reject", [])
    if not isinstance(rejections, list):
        raise ValueError("auto_repair.reject must be a list")
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        require_unfrozen(directory)
        excluded_repairs, repair_state = set(), None
        if rejections:
            excluded_repairs, repair_state = prepare_rejections(directory, task_id, rejections)
        plan = prepare_plan(store, task_id, config, excluded_repair_ids=excluded_repairs)
        with TemporaryDirectory(dir=directory) as work:
            staging = Path(work)
            cache = ArtifactCache(directory, staging=staging) if use_cache else None
            if not use_cache and not disabled:
                # Cold replay reads the originals afresh. Corrections within this
                # extraction can share these measurements, never a prior task's.
                plan.trial_observation_root = staging / "measurements"
            roots = task_cache_roots(directory) if use_cache else ()
            records: dict[Any, Any] | None = {} if plan.revisions else None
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
            repair_summary = empty_summary("auto repair disabled" if disabled else None)
            if not disabled:
                plan, artifacts, repair_summary, repair_state = run_auto_repairs(
                    store, task_id, directory, plan, observations, artifacts,
                    state=repair_state, cache=cache)
            review_doc = review_workflow.build_review_groups(artifacts["issues"])
            review_doc["task_id"] = task_id
            review = review_workflow.review_summary(review_doc)
            if review["open_issues"]:
                review["focus"] = review_focus(review_doc, artifacts["issues"], plan.ledger,
                                               artifacts["result"]["region_results"])
            extra_files = {"result/review_groups.json": review_doc}
            if repair_state is not None and (repair_state.get("repairs") or repair_state.get("attempts")):
                extra_files["repairs/state.json"] = repair_state
            result = publish(store, plan, artifacts, staging, clear_selection=True, extra_files=extra_files)
            payload = {**result, "review": review,
                       "automatic_repairs": repair_summary}
            invalidations = getattr(plan, "invalidations", None)
            if invalidations:
                payload["invalidations"] = invalidations
            return payload
