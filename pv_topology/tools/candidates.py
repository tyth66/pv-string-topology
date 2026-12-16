"""Station candidates stay isolated until an explicit, verified publication."""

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
from pv_topology.workspace.io import read_json

from .extraction import publish
from .inspection import record_page
from .planning import prepare_plan
from .station import compile_topology, match_access, merge_wiring
from .trials import checked_directory, require_originals, selected_observations
from .validation import validate_station


def _revision(directory):
    # Additional original crops may be inspected while reviewing a candidate.
    ledger = read_json(directory / "units.json")
    ledger.pop("views", None)
    inputs = ["task.json", "settings.json", "corrections.json", ARTIFACT_PATHS["issues"], ARTIFACT_PATHS["result"]]
    return fingerprint([ledger, *[source_info(directory / name)["sha256"] if (directory / name).exists() else None
                                  for name in inputs]])


def _stage(root, name):
    path = root / f"{name}.json"
    if not path.is_file():
        raise ValueError(f"Candidate has no {name} data yet.")
    return read_json(path)


def _candidate(store, task_id, candidate_id):
    directory = store.task_directory(task_id)
    root = checked_directory(directory, "candidates", candidate_id)
    inputs = _stage(root, "inputs")
    if inputs["revision"] != _revision(directory):
        raise ValueError("Stale candidate. Merge the selected trials against the current task.")
    plan = prepare_plan(store, task_id, inputs["config"])
    require_originals(plan.task)
    return root, plan, inputs["selections"]


def merge_regions(store: TaskStore, task_id: str, selections: dict[str, str], config: dict | None = None) -> dict:
    """Combine a region_id to trial_id selection in booklet order, preserving unjoined tables."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        plan = prepare_plan(store, task_id, config)
        require_originals(plan.task)
        observations = selected_observations(directory, plan, selections)
        merged = merge_wiring(plan, observations)
        candidate_id = uuid4().hex
        root = directory / "candidates" / candidate_id
        store.write_json(root / "merged.json", merged)
        store.write_json(root / "inputs.json", {"revision": _revision(directory), "config": config,
                                                "selections": selections})
        manifest = merged["manifest"]
        return {"candidate_id": candidate_id, "merge": merged["merge"], "tables": len(merged["tables"]),
                "modules": len(manifest["inventory"]["modules"]), "routes": len(manifest["routes"]),
                "pending_units": plan.pending}


def match_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Join access evidence and apply electrical corrections to the merged station."""
    with store.lock(task_id):
        root, plan, _ = _candidate(store, task_id, candidate_id)
        connected = match_access(plan, _stage(root, "merged"))
        store.write_json(root / "connected.json", connected)
        manifest = connected["manifest"]
        return {"candidate_id": candidate_id, "labels": len(manifest["labels"]),
                "access_rows": len(manifest.get("access_rows", [])), "issues": len(manifest["unresolved"])}


def compile_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Compile the matched station to ordered strings, edges and electrical connections."""
    with store.lock(task_id):
        root, _, _ = _candidate(store, task_id, candidate_id)
        topology = compile_topology(_stage(root, "connected")["manifest"])
        store.write_json(root / "compiled.json", topology)
        return {"candidate_id": candidate_id, "topology_summary": topology["summary"]}


def validate_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Evaluate whole-book coverage, conflicts, counts and connection status before publication."""
    with store.lock(task_id):
        root, plan, _ = _candidate(store, task_id, candidate_id)
        artifacts = validate_station(plan, _stage(root, "connected"), _stage(root, "compiled"))
        store.write_json(root / "validated.json", artifacts)
        return {**artifacts["result"], "candidate_id": candidate_id,
                "issue_groups": issue_groups_summary(artifacts["issues"])}


def read_candidate(store: TaskStore, task_id: str, candidate_id: str, section: str = "strings",
                   string_id: str | None = None, page: int | None = None, offset=0, limit=50, fragment=0) -> dict:
    """Query a draft at each stage without exposing the official result."""
    with store.lock(task_id):
        root, _, _ = _candidate(store, task_id, candidate_id)
        if section in ("strings", "topology"):
            topology = (_stage(root, "validated")["topology"] if (root / "validated.json").exists()
                        else _stage(root, "compiled"))
            if string_id is not None:
                return string_detail(topology, "topology", string_id, page)
            return paged_strings(topology, 1 if page is None else page)
        if section == "issues":
            records = _stage(root, "validated")["issues"]["issues"]
        else:
            name = "connected" if (root / "connected.json").exists() else "merged"
            manifest = _stage(root, name)["manifest"]
            if section == "manifest" and string_id:
                return string_detail(manifest, "manifest", string_id, page)
            if section not in ("routes", "labels", "access_rows", "unresolved"):
                raise ValueError("Use a supported section. Manifest detail requires string_id.")
            records = manifest.get(section, [])
        return {"section": section, "total": len(records), **record_page(records, offset, limit, fragment)}


def commit_candidate(store: TaskStore, task_id: str, candidate_id: str) -> dict:
    """Rebuild from verified trial evidence, compare with the reviewed station and publish."""
    with store.lock(task_id):
        directory = store.task_directory(task_id)
        root, plan, selections = _candidate(store, task_id, candidate_id)
        reviewed = _stage(root, "validated")
        if plan.pending or reviewed["result"]["status"] == "failed":
            raise ValueError("Resolve pending classification or failed extraction before publication.")
        observations = selected_observations(directory, plan, selections)
        connected = match_access(plan, merge_wiring(plan, observations))
        artifacts = validate_station(plan, connected, compile_topology(connected["manifest"]))
        if fingerprint(artifacts) != fingerprint(reviewed):
            raise ValueError("Candidate changed after validation. Rebuild and review before committing.")
        with TemporaryDirectory(dir=directory) as work:
            staging = Path(work)
            for region_id, trial_id in selections.items():
                trial = checked_directory(directory, "trials", trial_id)
                copytree(trial / "regions" / region_id, staging / "regions" / region_id)
            require_originals(plan.task)
            return publish(store, plan, artifacts, staging)
