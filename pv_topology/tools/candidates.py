"""Station candidates stay isolated until an explicit, verified publication."""

from dataclasses import fields as dataclass_fields
from copy import deepcopy
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from uuid import uuid4

from pv_topology.contracts import ARTIFACT_PATHS
from pv_topology.extract.region_extraction import fingerprint
from pv_topology.extract.sources import source_info
from pv_topology.workflow.issues import issue_groups_summary
from pv_topology.workflow.query import paged_strings, string_detail
from pv_topology.workspace import TaskStore
from pv_topology.workspace.artifacts import ArtifactCache
from pv_topology.workspace.io import read_json

from .extraction import publish
from .inspection import record_page
from .planning import ExtractionPlan, prepare_plan, reconcile_revisions
from .station import compile_topology, match_access, merge_wiring
from .trials import (
    checked_directory, evidence_snapshot, require_originals, selected_observations, verify_evidence,
)
from .validation import validate_station


_CANDIDATE_SCHEMA = 2
_PLAN_FIELDS = frozenset(field.name for field in dataclass_fields(ExtractionPlan))
_DOWNSTREAM_STAGES = {
    "merged": ("connected", "compiled", "validated"),
    "connected": ("compiled", "validated"),
    "compiled": ("validated",),
}


def _revision(directory):
    # Additional original crops may be inspected while reviewing a candidate.
    ledger = read_json(directory / "units.json")
    ledger.pop("views", None)
    inputs = ["task.json", "settings.json", "corrections.json", ARTIFACT_PATHS["issues"], ARTIFACT_PATHS["result"]]
    return fingerprint([ledger, *[source_info(directory / name)["sha256"] if (directory / name).exists() else None
                                  for name in inputs]])


def _baseline(task, ledger):
    clean = {key: value for key, value in ledger.items() if key != "views"}
    return {"task": fingerprint(task), "ledger": fingerprint(clean)}


def _plan_snapshot(plan):
    config = deepcopy(plan.config)
    history = getattr(plan, "revision_history", None)
    if history is None:
        history = config.get("revision_history")
    if history is not None and "revision_history" not in config:
        config["revision_history"] = deepcopy(history)
    snapshot = {
        "config": config,
        "mode": plan.mode,
        "decisions": deepcopy(plan.ledger.get("decisions", {})),
        "regions": deepcopy(plan.regions),
        "pending": list(plan.pending),
        "duplicates": list(plan.duplicates),
        "changes": deepcopy(plan.changes),
        "revisions": deepcopy(getattr(plan, "revisions", [])),
        "invalidations": deepcopy(getattr(plan, "invalidations", [])),
    }
    if history is not None:
        snapshot["revision_history"] = deepcopy(history)
    return snapshot


def _plan_from_snapshot(directory, task_id, task, ledger, snapshot):
    plan_ledger = deepcopy(ledger)
    if "decisions" in snapshot:
        plan_ledger["decisions"] = deepcopy(snapshot["decisions"])
    plan_ledger["regions"] = deepcopy(snapshot["regions"])
    config = deepcopy(snapshot["config"])
    if "revision_history" in snapshot and "revision_history" not in config:
        config["revision_history"] = deepcopy(snapshot["revision_history"])
    values = {
        "task_id": task_id,
        "task": task,
        "config": config,
        "mode": snapshot["mode"],
        "ledger": plan_ledger,
        "regions": deepcopy(snapshot["regions"]),
        "pending": list(snapshot["pending"]),
        "duplicates": list(snapshot["duplicates"]),
        "changes": deepcopy(snapshot["changes"]),
        "cache_root": directory,
    }
    for name in ("revisions", "invalidations"):
        if name in _PLAN_FIELDS:
            values[name] = deepcopy(snapshot.get(name, []))
    if "revision_history" in _PLAN_FIELDS:
        values["revision_history"] = deepcopy(config.get("revision_history", []))
    return ExtractionPlan(**values)


def _invalidations(plan, inputs=None):
    values = getattr(plan, "invalidations", None)
    if values is None and isinstance(inputs, dict):
        values = (inputs.get("snapshot") or {}).get("invalidations")
    return deepcopy(values) if values else []


def _with_invalidations(payload, plan, inputs=None):
    invalidations = _invalidations(plan, inputs)
    if invalidations:
        payload["invalidations"] = invalidations
    return payload


def _origin(directory):
    names = ("settings.json", "corrections.json", ARTIFACT_PATHS["issues"])
    return {name: source_info(directory / name)["sha256"] if (directory / name).is_file() else None
            for name in names}


def _read_inputs(root):
    path = root / "inputs.json"
    if not path.is_file():
        raise ValueError("Candidate has no inputs data.")
    inputs = read_json(path)
    if not isinstance(inputs, dict) or not isinstance(inputs.get("selections"), dict):
        raise ValueError("Candidate inputs are invalid.")
    return inputs


def _stage(root, name):
    path = root / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"Candidate has no {name} data yet.")
    data = read_json(path)
    inputs_path = root / "inputs.json"
    if inputs_path.is_file():
        inputs = read_json(inputs_path)
        if inputs.get("schema_version", 1) >= _CANDIDATE_SCHEMA:
            expected = (inputs.get("artifacts") or {}).get(name)
            if expected is None or expected != fingerprint(data):
                raise ValueError(f"Candidate {name} data changed after it was built.")
    return data


def _cache_selection(cache):
    selection = getattr(cache, "selection", None)
    if not callable(selection):
        return None
    value = selection()
    return deepcopy(value) if value is not None else None


def _save_stage(store, root, inputs, name, data, *, cache=None):
    cache_selections = dict(inputs.get("cache") or {})
    if cache is not None:
        selection = _cache_selection(cache)
        if selection is not None:
            cache_selections[name] = selection
        else:
            cache_selections.pop(name, None)
    else:
        cache_selections.pop(name, None)
    for removed in _DOWNSTREAM_STAGES.get(name, ()):
        cache_selections.pop(removed, None)
    inputs = {**inputs, "cache": cache_selections} if cache_selections else {
        key: value for key, value in inputs.items() if key != "cache"}
    artifacts = dict(inputs.get("artifacts") or {})
    for removed in (name, *_DOWNSTREAM_STAGES.get(name, ())):
        artifacts.pop(removed, None)
    inputs = {**inputs, "artifacts": artifacts}
    store.write_json(root / "inputs.json", inputs)
    for removed in _DOWNSTREAM_STAGES.get(name, ()):
        (root / f"{removed}.json").unlink(missing_ok=True)
    store.write_json(root / f"{name}.json", data)
    artifacts[name] = fingerprint(data)
    inputs = {**inputs, "artifacts": artifacts}
    store.write_json(root / "inputs.json", inputs)
    return inputs


def _candidate_state(store, task_id, candidate_id):
    directory = store.task_directory(task_id)
    root = checked_directory(directory, "candidates", candidate_id)
    inputs = _read_inputs(root)
    if inputs.get("schema_version", 1) >= _CANDIDATE_SCHEMA:
        task = store.read_task(task_id)
        ledger = read_json(directory / "units.json")
        baseline = inputs.get("baseline")
        if (not isinstance(baseline, dict)
                or inputs.get("revision") != fingerprint(baseline)
                or baseline.get("task") != fingerprint(task)):
            raise ValueError("Stale candidate. Merge the selected trials against the current task.")
        snapshot = inputs.get("snapshot")
        if not isinstance(snapshot, dict) or inputs.get("snapshot_digest") != fingerprint(snapshot):
            raise ValueError("Candidate snapshot changed after it was built.")
        current_clean = {key: value for key, value in ledger.items() if key != "views"}
        if "baseline_ledger" in inputs:
            baseline_ledger = inputs["baseline_ledger"]
            if (not isinstance(baseline_ledger, dict)
                    or baseline.get("ledger") != fingerprint(baseline_ledger)):
                raise ValueError("Candidate baseline changed after it was built.")
            if current_clean != baseline_ledger:
                base_other = {key: value for key, value in baseline_ledger.items()
                              if key not in ("decisions", "regions")}
                current_other = {key: value for key, value in current_clean.items()
                                 if key not in ("decisions", "regions")}
                if not (current_other == base_other
                        and current_clean.get("decisions", {}) == snapshot.get("decisions", {})
                        and current_clean.get("regions", []) == snapshot.get("regions", [])):
                    raise ValueError("Stale candidate. Merge the selected trials against the current task.")
        elif baseline.get("ledger") != fingerprint(current_clean):
            raise ValueError("Stale candidate. Merge the selected trials against the current task.")
        verify_evidence(directory, inputs["selections"], inputs.get("evidence"))
        require_originals(task)
        if "config_digest" in inputs and inputs["config_digest"] != fingerprint(inputs.get("config")):
            plan = prepare_plan(store, task_id, inputs.get("config"))
            return root, plan, {**inputs, "_config_changed": True}
        plan = _plan_from_snapshot(directory, task_id, task, ledger, snapshot)
        return root, plan, inputs
    plan = prepare_plan(store, task_id, inputs["config"])
    require_originals(plan.task)
    if inputs["revision"] != _revision(directory) and not _legacy_published(directory, root, plan):
        raise ValueError("Stale candidate. Merge the selected trials against the current task.")
    return root, plan, inputs


def _legacy_published(directory, root, plan):
    """Keep a committed legacy candidate verifiable after publish changes formal files."""
    path = root / "validated.json"
    if not path.is_file():
        return False
    try:
        validated = read_json(path)
    except (OSError, TypeError, ValueError):
        return False
    result = validated.get("result") if isinstance(validated, dict) else None
    if not isinstance(result, dict):
        return False
    region_results = result.get("region_results")
    if (result.get("task_id") != plan.task_id
            or result.get("source") != plan.task["source"]
            or result.get("mode") != plan.mode
            or result.get("pending_units") != plan.pending
            or result.get("duplicates") != plan.duplicates
            or not isinstance(region_results, dict)
            or set(region_results) != {region["region_id"] for region in plan.regions}):
        return False
    for region in plan.regions:
        record = region_results.get(region["region_id"])
        if (not isinstance(record, dict) or record.get("unit_id") != region["unit_id"]
                or record.get("role") != region["role"]):
            return False
    from .candidate_versions import _normalized_published

    for role in ("result", "topology", "manifest", "issues", "labels"):
        artifact = directory / ARTIFACT_PATHS[role]
        if not artifact.is_file():
            return False
        try:
            published = read_json(artifact)
        except (OSError, TypeError, ValueError):
            return False
        if (fingerprint(_normalized_published(role, published))
                != fingerprint(_normalized_published(role, validated.get(role)))):
            return False
    try:
        corrections = read_json(directory / ARTIFACT_PATHS["corrections"])
    except (OSError, TypeError, ValueError):
        return False
    return isinstance(corrections, dict) and corrections.get("corrections") == plan.changes


def _candidate(store, task_id, candidate_id):
    root, plan, inputs = _candidate_state(store, task_id, candidate_id)
    return root, plan, inputs["selections"]


def _require_stable_config(inputs):
    if inputs.get("_config_changed"):
        raise ValueError("Candidate config changed after it was built.")


def _require_unfrozen(directory):
    from .candidate_versions import require_unfrozen

    require_unfrozen(directory)


def merge_regions(store: TaskStore, task_id: str, selections: dict[str, str], config: dict | None = None) -> dict:
    """Combine a region_id to trial_id selection in booklet order, preserving unjoined tables."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        _require_unfrozen(directory)
        plan = prepare_plan(store, task_id, config)
        require_originals(plan.task)
        observations = selected_observations(directory, plan, selections)
        evidence = evidence_snapshot(directory, plan, selections)
        cache = ArtifactCache(directory)
        merged = merge_wiring(plan, observations, cache=cache)
        candidate_id = uuid4().hex
        root = directory / "candidates" / candidate_id
        snapshot = _plan_snapshot(plan)
        raw_ledger = read_json(directory / "units.json")
        baseline = _baseline(plan.task, raw_ledger)
        inputs = {
            "schema_version": _CANDIDATE_SCHEMA,
            "revision": fingerprint(baseline),
            "baseline": baseline,
            "baseline_ledger": {key: value for key, value in raw_ledger.items() if key != "views"},
            "snapshot": snapshot,
            "snapshot_digest": fingerprint(snapshot),
            "config": config,
            "config_digest": fingerprint(config),
            "selections": selections,
            "evidence": evidence,
            "origin": _origin(directory),
        }
        _save_stage(store, root, inputs, "merged", merged, cache=cache)
        manifest = merged["manifest"]
        return _with_invalidations({"candidate_id": candidate_id, "merge": merged["merge"],
                                    "tables": len(merged["tables"]),
                                    "modules": len(manifest["inventory"]["modules"]),
                                    "routes": len(manifest["routes"]), "pending_units": plan.pending},
                                   plan, inputs)


def match_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Join access evidence and apply electrical corrections to the merged station."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        _require_unfrozen(directory)
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        _require_stable_config(inputs)
        cache = ArtifactCache(directory)
        connected = match_access(plan, _stage(root, "merged"), cache=cache)
        _save_stage(store, root, inputs, "connected", connected, cache=cache)
        manifest = connected["manifest"]
        return _with_invalidations({"candidate_id": candidate_id, "labels": len(manifest["labels"]),
                                    "access_rows": len(manifest.get("access_rows", [])),
                                    "issues": len(manifest["unresolved"])}, plan, inputs)


def compile_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Compile the matched station to ordered strings, edges and electrical connections."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        _require_unfrozen(directory)
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        _require_stable_config(inputs)
        cache = ArtifactCache(directory)
        topology = compile_topology(_stage(root, "connected")["manifest"], cache=cache)
        _save_stage(store, root, inputs, "compiled", topology, cache=cache)
        return _with_invalidations({"candidate_id": candidate_id, "topology_summary": topology["summary"]},
                                   plan, inputs)


def _review_revisions(directory, plan, inputs, artifacts):
    if not plan.revisions:
        return
    records = {region_id: read_json(checked_directory(directory, "trials", trial_id)
                                   / "regions" / region_id / "extraction.json")
               for region_id, trial_id in inputs["selections"].items()}
    reconcile_revisions(plan, artifacts, records)


def validate_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Evaluate whole-book coverage, conflicts, counts and connection status before publication."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        _require_unfrozen(directory)
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        _require_stable_config(inputs)
        cache = ArtifactCache(directory)
        artifacts = validate_station(plan, _stage(root, "connected"), _stage(root, "compiled"), cache=cache)
        _review_revisions(directory, plan, inputs, artifacts)
        if plan.invalidations:
            # A rejected draft retains the inputs that produced its review evidence.
            snapshot = {**inputs.get("snapshot", {}), "invalidations": plan.invalidations}
            inputs = {**inputs, "snapshot": snapshot, "snapshot_digest": fingerprint(snapshot)}
        _save_stage(store, root, inputs, "validated", artifacts, cache=cache)
        return _with_invalidations({**artifacts["result"], "candidate_id": candidate_id,
                                    "issue_groups": issue_groups_summary(artifacts["issues"])}, plan, inputs)


def read_candidate(store: TaskStore, task_id: str, candidate_id: str, section: str = "strings",
                   string_id: str | None = None, page: int | None = None, offset=0, limit=50, fragment=0) -> dict:
    """Query a draft at each stage without exposing the official result."""
    with store.lock(task_id):
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        _require_stable_config(inputs)
        if section in ("strings", "topology"):
            topology = (_stage(root, "validated")["topology"] if (root / "validated.json").exists()
                        else _stage(root, "compiled"))
            if string_id is not None:
                payload = string_detail(topology, "topology", string_id, page)
            else:
                payload = paged_strings(topology, 1 if page is None else page)
        elif section == "issues":
            records = _stage(root, "validated")["issues"]["issues"]
            payload = {"section": section, "total": len(records),
                       **record_page(records, offset, limit, fragment)}
        else:
            name = "connected" if (root / "connected.json").exists() else "merged"
            manifest = _stage(root, name)["manifest"]
            if section == "manifest" and string_id:
                payload = string_detail(manifest, "manifest", string_id, page)
            elif section not in ("routes", "labels", "access_rows", "unresolved"):
                raise ValueError("Use a supported section. Manifest detail requires string_id.")
            else:
                records = manifest.get(section, [])
                payload = {"section": section, "total": len(records),
                           **record_page(records, offset, limit, fragment)}
        return _with_invalidations(payload, plan, inputs)


def commit_candidate(store: TaskStore, task_id: str, candidate_id: str, *, rationale: str | None = None,
                     evidence_refs: list[dict] | None = None) -> dict:
    """Rebuild from verified trial evidence, compare with the reviewed station and publish."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        _require_unfrozen(directory)
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        config_changed = bool(inputs.get("_config_changed"))
        if not config_changed:
            _require_stable_config(inputs)
        if _invalidations(plan, inputs):
            raise ValueError("Candidate has unresolved revision invalidations. Return to the agent for reanalysis.")
        if (rationale is None) != (evidence_refs is None):
            raise ValueError("Provide both rationale and evidence_refs, or neither.")
        reviewed = _stage(root, "validated")
        if plan.pending or reviewed["result"]["status"] == "failed":
            raise ValueError("Resolve pending classification or failed extraction before publication.")
        selections = inputs["selections"]
        observations = selected_observations(directory, plan, selections)
        merged = merge_wiring(plan, observations)
        _require_stable_config(inputs)
        connected = match_access(plan, merged)
        artifacts = validate_station(plan, connected, compile_topology(connected["manifest"]))
        _review_revisions(directory, plan, inputs, artifacts)
        if plan.invalidations:
            raise ValueError("Candidate has unresolved revision invalidations. Rebuild it after reanalysis.")
        if fingerprint(artifacts) != fingerprint(reviewed):
            raise ValueError("Candidate changed after validation. Rebuild and review before committing.")
        from .candidate_versions import _publish_selection
        selection, clear_selection = _publish_selection(
            store, task_id, candidate_id, rationale=rationale, evidence_refs=evidence_refs)
        with TemporaryDirectory(dir=directory) as work:
            staging = Path(work)
            for region_id, trial_id in selections.items():
                trial = checked_directory(directory, "trials", trial_id)
                copytree(trial / "regions" / region_id, staging / "regions" / region_id)
            require_originals(plan.task)
            return _with_invalidations(
                publish(store, plan, artifacts, staging, selection=selection, clear_selection=clear_selection),
                plan, inputs)
