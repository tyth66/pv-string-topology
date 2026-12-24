"""Station candidates stay isolated until an explicit, verified publication."""

from copy import deepcopy
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from uuid import uuid4

from pv_topology.contracts import ARTIFACT_PATHS
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.extract.sources import source_info
from pv_topology.topology.revisions import merge_changes
from pv_topology.workflow.evidence import _validate_evidence
from pv_topology.workflow.issues import expand_group_decisions, issue_groups_summary
from pv_topology.workflow.query import paged_strings, string_detail
from pv_topology.workspace import TaskStore
from pv_topology.workspace.freeze import require_unfrozen
from pv_topology.workspace.artifacts import ArtifactCache
from pv_topology.workspace.io import read_json

from .extraction import publish
from .inspection import record_page
from .planning import ExtractionPlan, prepare_plan, reconcile_revisions, validate_observations
from .review import candidate_investigation
from .station import compile_topology, match_access, merge_wiring
from .trials import (
    bind_trial_electrical, checked_directory, evidence_snapshot, measure_trial, require_originals,
    selected_observations, verify_evidence,
)
from .validation import validate_station


_CANDIDATE_SCHEMA = 2
_DOWNSTREAM_STAGES = {
    "merged": ("connected", "compiled", "validated"),
    "connected": ("compiled", "validated"),
    "compiled": ("validated",),
}


def _plan_snapshot(plan):
    return deepcopy({
        "config": plan.config,
        "mode": plan.mode,
        "decisions": plan.ledger["decisions"],
        "regions": plan.regions,
        "pending": plan.pending,
        "duplicates": plan.duplicates,
        "changes": plan.changes,
        "invalidations": plan.invalidations,
    })


def _plan_from_snapshot(directory, task_id, task, ledger, snapshot, station_inputs):
    saved = deepcopy(snapshot)
    config = saved["config"]
    return ExtractionPlan(
        task_id, task, config, saved["mode"],
        {**ledger, "decisions": saved["decisions"], "regions": saved["regions"]},
        saved["regions"], saved["pending"], saved["duplicates"], saved["changes"],
        revisions=config.get("revision_history", []), invalidations=saved["invalidations"],
        cache_root=directory, inputs=station_inputs,
    )


def _with_invalidations(payload, plan):
    if plan.invalidations:
        payload["invalidations"] = deepcopy(plan.invalidations)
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
    if inputs.get("schema_version") != _CANDIDATE_SCHEMA:
        raise ValueError("Unsupported candidate schema. Merge the selected trials again.")
    return inputs


def _stage(root, name):
    path = root / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"Candidate has no {name} data yet.")
    raw = path.read_bytes()
    inputs = _read_inputs(root)
    file_digest = (inputs.get("files") or {}).get(name)
    data = json.loads(raw)
    if file_digest is not None:
        if hashlib.sha256(raw).hexdigest() != file_digest:
            raise ValueError(f"Candidate {name} data changed after it was built.")
        return data
    expected = inputs["artifacts"].get(name)
    if expected != fingerprint(data):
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
    files = dict(inputs.get("files") or {})
    for removed in (name, *_DOWNSTREAM_STAGES.get(name, ())):
        artifacts.pop(removed, None)
        files.pop(removed, None)
    inputs = {key: value for key, value in inputs.items() if key != "files"}
    inputs = {**inputs, "artifacts": artifacts}
    if files:
        inputs["files"] = files
    store.write_json(root / "inputs.json", inputs)
    for removed in _DOWNSTREAM_STAGES.get(name, ()):
        (root / f"{removed}.json").unlink(missing_ok=True)
    store.write_json(root / f"{name}.json", data)
    artifacts[name] = fingerprint(data)
    files[name] = hashlib.sha256((root / f"{name}.json").read_bytes()).hexdigest()
    inputs = {**inputs, "artifacts": artifacts, "files": files}
    store.write_json(root / "inputs.json", inputs)
    return inputs


def _candidate_state(store, task_id, candidate_id):
    directory = store.task_directory(task_id)
    root = checked_directory(directory, "candidates", candidate_id)
    inputs = _read_inputs(root)
    task = store.read_task(task_id)
    ledger = read_json(directory / "units.json")
    baseline = inputs.get("baseline")
    station_inputs = store.station_inputs(task_id, task)
    if (not isinstance(baseline, dict)
            or inputs.get("revision") != fingerprint(baseline)
            or baseline.get("task") != fingerprint(store.read_artifact(task_id, "task"))
            or baseline.get("station") != fingerprint(station_inputs)):
        raise ValueError("Stale candidate. Merge the selected trials against the current task.")
    snapshot = inputs.get("snapshot")
    if not isinstance(snapshot, dict) or inputs.get("snapshot_digest") != fingerprint(snapshot):
        raise ValueError("Candidate snapshot changed after it was built.")
    current_clean = {key: value for key, value in ledger.items() if key != "views"}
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
    verify_evidence(directory, inputs["selections"], inputs.get("evidence"))
    require_originals(task)
    if inputs.get("config_digest") != fingerprint(inputs["config"]):
        plan = prepare_plan(store, task_id, inputs.get("config"))
        return root, plan, {**inputs, "_config_changed": True}
    plan = _plan_from_snapshot(directory, task_id, task, ledger, snapshot, station_inputs)
    return root, plan, inputs


def _candidate(store, task_id, candidate_id):
    root, plan, inputs = _candidate_state(store, task_id, candidate_id)
    return root, plan, inputs["selections"]


def _require_stable_config(inputs):
    if inputs.get("_config_changed"):
        raise ValueError("Candidate config changed after it was built.")


def _revised_plan(store, task_id, candidate_id, config):
    root, plan, inputs = _candidate_state(store, task_id, candidate_id)
    _require_stable_config(inputs)
    directory = store.task_directory(task_id)
    if inputs["origin"] != _origin(directory):
        raise ValueError("Stale candidate. The working station changed since this candidate was created.")
    issues = _stage(root, "validated")["issues"]["issues"]
    if config and "wiring_observations" in config:
        updates = config["wiring_observations"]
        if (set(config) - {"wiring_observations", "corrections"}
                or not isinstance(updates, dict) or not updates):
            raise ValueError("Replace one or more wiring regions using wiring_observations.")
        wiring = {r["region_id"]: "automatic" for r in plan.regions if r["role"] == "wiring"}
        wiring.update(plan.config.get("wiring_observations", {}))
        wiring.update(updates)
        validate_observations(plan.ledger, plan.regions, wiring)
        plan.config["wiring_observations"] = wiring
        regions = [r for r in plan.regions if r["region_id"] in updates]
        trial = measure_trial(store, replace(plan, regions=regions))
        if trial["problems"]:
            raise ValueError(str(trial["problems"][:3]))
        inputs["selections"].update(dict.fromkeys(updates, trial["trial_id"]))
        # Replaced regions must not retain label, geometry or connection overrides from the old wiring.
        plan.changes = [c for c in plan.changes if c.get("region_id") not in updates]
        changes = deepcopy(config.get("corrections", []))
        bind_trial_electrical(trial, changes)
    else:
        if (not config or set(config) != {"corrections"}
                or not isinstance(config["corrections"], list) or not config["corrections"]):
            raise ValueError("A candidate revision requires only a nonempty corrections array.")
        changes = expand_group_decisions(config["corrections"], lambda: issues)
    plan.changes = merge_changes(plan.changes, changes, issues,
                                 lambda item, issue: _validate_evidence(plan.ledger, item, issue))
    return plan, inputs["selections"]


def merge_regions(store: TaskStore, task_id: str, selections: dict[str, str] | None = None,
                  config: dict | None = None, *, base_candidate_id: str | None = None) -> dict:
    """Combine selected trials or revise a validated candidate using its unaffected trials."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        require_unfrozen(directory)
        if base_candidate_id is None:
            if selections is None:
                raise ValueError("Supply selections or base_candidate_id.")
            plan = prepare_plan(store, task_id, config)
            require_originals(plan.task)
        else:
            if selections is not None:
                raise ValueError("A revision reuses the base candidate's trials. Omit selections.")
            plan, selections = _revised_plan(store, task_id, base_candidate_id, config)
        observations = selected_observations(directory, plan, selections)
        evidence = evidence_snapshot(directory, plan, selections)
        cache = ArtifactCache(directory)
        merged = merge_wiring(plan, observations, cache=cache)
        candidate_id = uuid4().hex
        root = directory / "candidates" / candidate_id
        snapshot = _plan_snapshot(plan)
        raw_ledger = read_json(directory / "units.json")
        baseline_ledger = {key: value for key, value in raw_ledger.items() if key != "views"}
        baseline = {"task": fingerprint(store.read_artifact(task_id, "task")), "ledger": fingerprint(baseline_ledger)}
        baseline["station"] = fingerprint(plan.inputs)
        inputs = {
            "schema_version": _CANDIDATE_SCHEMA,
            "revision": fingerprint(baseline),
            "baseline": baseline,
            "baseline_ledger": baseline_ledger,
            "snapshot": snapshot,
            "snapshot_digest": fingerprint(snapshot),
            "config": config,
            "config_digest": fingerprint(config),
            "selections": selections,
            "evidence": evidence,
            "origin": _origin(directory),
        }
        if base_candidate_id is not None:
            inputs["base_candidate_id"] = base_candidate_id
        _save_stage(store, root, inputs, "merged", merged, cache=cache)
        manifest = merged["manifest"]
        return _with_invalidations({"candidate_id": candidate_id, "merge": merged["merge"],
                                    "tables": len(merged["tables"]),
                                    "modules": len(manifest["inventory"]["modules"]),
                                    "routes": len(manifest["routes"]), "pending_units": plan.pending},
                                   plan)


def match_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Join access evidence and apply electrical corrections to the merged station."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        require_unfrozen(directory)
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        _require_stable_config(inputs)
        cache = ArtifactCache(directory)
        connected = match_access(plan, _stage(root, "merged"), cache=cache)
        _save_stage(store, root, inputs, "connected", connected, cache=cache)
        manifest = connected["manifest"]
        return _with_invalidations({"candidate_id": candidate_id, "labels": len(manifest["labels"]),
                                    "access_rows": len(manifest.get("access_rows", [])),
                                    "issues": len(manifest["unresolved"])}, plan)


def compile_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Compile the matched station to ordered strings, edges and electrical connections."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        require_unfrozen(directory)
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        _require_stable_config(inputs)
        cache = ArtifactCache(directory)
        topology = compile_topology(_stage(root, "connected")["manifest"], cache=cache)
        _save_stage(store, root, inputs, "compiled", topology, cache=cache)
        return _with_invalidations({"candidate_id": candidate_id, "topology_summary": topology["summary"]},
                                   plan)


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
        require_unfrozen(directory)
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
        result = {**artifacts["result"], "candidate_id": candidate_id,
                  "issue_groups": issue_groups_summary(artifacts["issues"], candidate_id=candidate_id)}
        if "base_candidate_id" in inputs:
            result["base_candidate_id"] = inputs["base_candidate_id"]
        return _with_invalidations(result, plan)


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
        elif section in ("issues", "investigation"):
            validated = _stage(root, "validated")
            records = (candidate_investigation(validated, plan.ledger) if section == "investigation"
                       else validated["issues"]["issues"])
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
        return _with_invalidations(payload, plan)


def commit_candidate(store: TaskStore, task_id: str, candidate_id: str, *, rationale: str | None = None,
                     evidence_refs: list[dict] | None = None) -> dict:
    """Rebuild from verified trial evidence, compare with the reviewed station and publish."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        require_unfrozen(directory)
        root, plan, inputs = _candidate_state(store, task_id, candidate_id)
        config_changed = bool(inputs.get("_config_changed"))
        if not config_changed:
            _require_stable_config(inputs)
        if plan.invalidations:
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
                plan)


def candidate_artifacts(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Return verified validated artifacts and the candidate's unit decisions."""
    with store.lock(task_id):
        root, plan, _ = _candidate_state(store, task_id, candidate_id)
        if not (root / "validated.json").exists():
            raise ValueError("Candidate must be validated before exporting facts")
        return {
            "artifacts": _stage(root, "validated"),
            "decisions": deepcopy(plan.ledger.get("decisions") or {}),
            "pending": deepcopy(plan.pending),
        }
