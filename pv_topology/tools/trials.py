"""Task-scoped, independently selectable regional trials."""

import re
from pathlib import Path
from uuid import uuid4

from pv_topology.contracts.artifacts import fingerprint
from pv_topology.extract.region_extraction import (
    _drawing_sha256, _load_prepared_artifact, _load_prepared_file, _pdf_prepare_config,
    _pdf_preprocess_input, region_settings, source_ref, wiring_observation,
)
from pv_topology.extract.sources import source_info
from pv_topology.workflow.glyph_evidence import (
    glyph_review_summary, region_glyph_evidence, region_glyph_review, resolve_glyph_map,
)
from pv_topology.workflow.units import _safe_region_id
from pv_topology.workspace import TaskStore
from pv_topology.workspace.freeze import require_unfrozen
from pv_topology.workspace.io import read_json

from .inspection import record_page
from .planning import prepare_plan
from .regions import collect_regions, measured_region, run_regions, source_errors, task_cache_roots


EVIDENCE_FILES = ("extraction.json", "prepared.json", "calibration.json")


def checked_directory(directory: Path, kind: str, key: str) -> Path:
    if not isinstance(key, str) or not re.fullmatch("[a-f0-9]{32}", key):
        raise ValueError(f"Invalid {kind} id.")
    path = directory / kind / key
    if path.is_symlink() or path.parent.is_symlink() or not path.is_dir():
        raise ValueError(f"Unknown {kind} id for this task.")
    return path


def require_originals(task):
    if errors := source_errors(task):
        raise ValueError(f"Source changed or unavailable. Rediscover the booklet. {errors}")


def plan_regions(store: TaskStore, task_id: str, config: dict | None = None) -> dict:
    """Preview extraction scope with all pending and duplicate units, without saving decisions."""
    with store.lock(task_id):
        plan = prepare_plan(store, task_id, config)
        return {"task_id": task_id, "mode": plan.mode, "pending_units": plan.pending,
                "duplicates": plan.duplicates,
                "regions": [{**source_ref(region), "role": region["role"], "parameters": region.get("parameters")}
                            for region in plan.regions]}


def trial_regions(store: TaskStore, task_id: str, region_ids: list[str], config: dict | None = None, *,
                  use_cache=True) -> dict:
    """Measure any nonempty subset of planned wiring and access regions in an isolated directory."""
    if not isinstance(region_ids, list) or not region_ids or not all(map(_safe_region_id, region_ids)):
        raise ValueError("Give a nonempty list of planned region ids.")
    with store.lock(task_id):
        require_unfrozen(store.task_directory(task_id))
        plan = prepare_plan(store, task_id, config, region_ids=set(region_ids))
        require_originals(plan.task)
        if len(plan.regions) != len(region_ids):
            raise ValueError("Use distinct region ids from plan_regions with the same config.")
        return measure_trial(store, plan, use_cache=use_cache)


def measure_trial(store, plan, *, use_cache=True):
    """Measure the chosen regions of a verified plan while holding the task lock."""
    trial_id = uuid4().hex
    task_directory = store.task_directory(plan.task_id)
    root = task_directory / "trials" / trial_id
    root.mkdir(parents=True)
    roots = task_cache_roots(task_directory) if use_cache else ()
    _, _, results, problems, refs = run_regions(root, plan.task, plan.ledger, plan.regions, plan.config,
                                                cache_roots=roots, use_cache=use_cache)
    digests = {}
    for region_id, result in results.items():
        path = root / "regions" / region_id / "extraction.json"
        if path.is_file():
            digests[region_id] = source_info(path)["sha256"]
            if wiring_observation(plan.config, region_id) is not None:
                routes = read_json(path)["manifest"]["routes"]
                result["route_ids"] = [row["route_id"] for row in routes]
        result["source_ref"] = refs[region_id]
    store.write_json(root / "digests.json", digests)
    reviews = {region_id: result["glyph_review"] for region_id, result in results.items()
               if result.get("glyph_review")}
    public_results = {region_id: {key: value for key, value in result.items() if key != "glyph_review"}
                      for region_id, result in results.items()}
    payload = {"trial_id": trial_id, "region_results": public_results, "problems": problems}
    review = glyph_review_summary(reviews, trial_id=trial_id)
    if review:
        payload["glyph_review"] = review
    return payload


def bind_trial_electrical(trial, changes):
    for change in changes:
        region = trial["region_results"].get(change["region_id"])
        index = change.get("row_index")
        if (change["type"] != "electrical" or not region or type(index) is not int
                or not 0 <= index < len(region.get("route_ids", []))):
            raise ValueError("An inline electrical observation must identify a measured wiring row.")
        change["route_id"] = region["route_ids"][change.pop("row_index")]


def read_trial(store: TaskStore, task_id: str, trial_id: str, region_id: str, section: str,
               offset=0, limit=50, fragment=0) -> dict:
    """Read individual routes, rows, labels, modules, issues or calibration trials."""
    with store.lock(task_id):
        root = checked_directory(store.task_directory(task_id), "trials", trial_id)
        if not _safe_region_id(region_id) or region_id not in read_json(root / "digests.json"):
            raise ValueError("Unknown or failed region in this trial.")
        directory = root / "regions" / region_id
        record = read_json(directory / "extraction.json")
        data = record.get("manifest") or record.get("table") or {}
        if section == "calibration" and (directory / "calibration.json").is_file():
            calibration = read_json(directory / "calibration.json")
            records = calibration["trials"]
        elif section == "modules" and "inventory" in data:
            records = data["inventory"]["modules"]
        elif section in ("routes", "labels", "rows", "unresolved") and section in data:
            records = data[section]
        else:
            raise ValueError(f"Section {section!r} unavailable in this region.")
        return {"trial_id": trial_id, "region_id": region_id, "section": section, "total": len(records),
                **record_page(records, offset, limit, fragment)}


def trial_glyphs(store: TaskStore, task_id: str, trial_id: str, region_id: str, page: int | None = None):
    """Read the glyph index or one PNG atlas directly from an isolated wiring trial."""
    with store.lock(task_id):
        root = checked_directory(store.task_directory(task_id), "trials", trial_id)
        if not _safe_region_id(region_id):
            raise ValueError("Invalid region id.")
        if _load_prepared_file(root / "regions" / region_id, region_id) is None:
            raise ValueError(f"{region_id}: glyph evidence is missing or changed. Repeat the trial.")
        return region_glyph_evidence(root, region_id, page, store=store)


def selected_observations(directory, plan, selections):
    """Check each selection against the current source, region and measurement settings."""
    if set(selections) != {region["region_id"] for region in plan.regions}:
        raise ValueError("Select exactly one trial for every planned region.")
    signals = {unit["unit_id"]: unit["signals"] for unit in plan.ledger["units"]}
    records = []
    for region in plan.regions:
        region_id = region["region_id"]
        trial = checked_directory(directory, "trials", selections[region_id])
        path = trial / "regions" / region_id / "extraction.json"
        digest = read_json(trial / "digests.json").get(region_id)
        if not digest or not path.is_file() or source_info(path)["sha256"] != digest:
            raise ValueError(f"{region_id}: missing or changed trial evidence.")
        record = read_json(path)
        info = plan.task["sources"][region["source_id"]]
        drawing = Path(info["drawing"])
        measured = measured_region(region, drawing, plan.config, signals)
        drawing_digest = _drawing_sha256(drawing, info["sha256"], info.get("drawing_sha256"))
        key, settings = region_settings(drawing, measured, plan.config, info["sha256"],
                                        drawing_digest=drawing_digest)
        if key != record["key"] or record["status"] == "failed":
            raise ValueError(f"{region_id}: failed or incompatible trial. Repeat with the selected settings.")
        # Registration affects merging, but is intentionally excluded from the measurement cache key.
        if "manifest" in record:
            for field in ("physical_id", "transform"):
                if record["region"].get(field) != measured.get(field):
                    raise ValueError(f"{region_id}: registration changed. Repeat the trial.")
        if region["role"] == "wiring":
            if "observation" in settings:
                if record.get("observation_digest") != fingerprint(settings["observation"]):
                    raise ValueError(f"{region_id}: mismatched wiring observation")
            elif drawing.suffix.lower() != ".pdf":
                if "glyph_review" not in record:
                    record = {**record, "glyph_review": None}
            else:
                parameters = record.get("parameters")
                if not isinstance(parameters, dict):
                    raise ValueError(f"{region_id}: cached glyph evidence is invalid. Repeat the trial.")
                cached_region = record.get("region") if isinstance(record.get("region"), dict) else measured
                input_key = _pdf_preprocess_input(
                    drawing_digest, _pdf_prepare_config(cached_region, parameters, settings))
                prepared = _load_prepared_artifact(path.parent, region_id, input_key)
                if prepared is None:
                    raise ValueError(
                        f"{region_id}: cached glyph evidence is missing or changed. Repeat the trial.")
                glyph_map = resolve_glyph_map(prepared, region_id, plan.config)
                record = {**record, "glyph_review": region_glyph_review(prepared, region_id, glyph_map)}
        records.append((measured, record))
    return collect_regions(records, [])


def evidence_snapshot(directory: Path, plan, selections: dict[str, str]) -> dict:
    """Freeze the trial files selected for one candidate."""
    if set(selections) != {region["region_id"] for region in plan.regions}:
        raise ValueError("Select exactly one trial for every planned region.")
    evidence = {}
    for region in plan.regions:
        region_id = region["region_id"]
        trial_id = selections[region_id]
        trial = checked_directory(directory, "trials", trial_id)
        region_dir = trial / "regions" / region_id
        extraction = region_dir / "extraction.json"
        digest = read_json(trial / "digests.json").get(region_id)
        if not digest or not extraction.is_file() or source_info(extraction)["sha256"] != digest:
            raise ValueError(f"{region_id}: missing or changed trial evidence.")
        files = {}
        for name in EVIDENCE_FILES:
            path = region_dir / name
            files[name] = source_info(path)["sha256"] if path.is_file() else None
        snapshot = {"trial_id": trial_id, "files": files}
        drawing = Path(plan.task["sources"][region["source_id"]]["drawing"])
        if (observation := wiring_observation(plan.config, region_id)) is not None:
            snapshot["observation_digest"] = fingerprint(observation)
        elif region["role"] == "wiring" and drawing.suffix.lower() == ".pdf":
            loaded = _load_prepared_file(region_dir, region_id)
            if loaded is None:
                raise ValueError(
                    f"{region_id}: cached glyph evidence is missing or changed. Repeat the trial.")
            prepared, _ = loaded
            snapshot["products"] = dict(sorted(prepared["preprocessing"]["products"].items()))
        evidence[region_id] = snapshot
    return evidence


def _pdf_wiring_record(record: dict) -> bool:
    region = record.get("region")
    if not isinstance(region, dict) or region.get("role") != "wiring":
        return False
    if region.get("mode") == "pdf" or record.get("prepared_version") is not None:
        return True
    manifest = record.get("manifest")
    source = manifest.get("source") if isinstance(manifest, dict) else None
    return isinstance(source, dict) and (
        source.get("mode") == "pdf"
        or source.get("units") == "PDF display pt"
        or source.get("coordinate_frame") == "pdf_display_pt"
    )


def verify_evidence(directory: Path, selections: dict[str, str], evidence: dict) -> None:
    """Verify the frozen trial files still match the selected trials."""
    if not isinstance(evidence, dict) or set(evidence) != set(selections):
        raise ValueError("Stale candidate. Trial evidence list no longer matches the selection.")
    for region_id, record_evidence in evidence.items():
        trial_id = selections[region_id]
        if not isinstance(record_evidence, dict) or record_evidence.get("trial_id") != trial_id:
            raise ValueError(f"{region_id}: stale candidate trial selection.")
        files = record_evidence.get("files")
        if not isinstance(files, dict) or set(files) != set(EVIDENCE_FILES):
            raise ValueError(f"{region_id}: candidate evidence snapshot is incomplete.")
        trial = checked_directory(directory, "trials", trial_id)
        digests = read_json(trial / "digests.json")
        if not isinstance(digests, dict) or digests.get(region_id) != files["extraction.json"]:
            raise ValueError(f"{region_id}: stale candidate. Trial evidence index changed.")
        region_dir = trial / "regions" / region_id
        for name, expected in files.items():
            path = region_dir / name
            actual = source_info(path)["sha256"] if path.is_file() else None
            if actual != expected:
                raise ValueError(f"{region_id}: stale candidate. Trial evidence changed since the candidate was built.")
        extraction = read_json(region_dir / "extraction.json")
        if "observation_digest" in record_evidence:
            if extraction.get("observation_digest") != record_evidence["observation_digest"]:
                raise ValueError(f"{region_id}: changed wiring observation")
            continue
        if not _pdf_wiring_record(extraction):
            continue
        products = record_evidence.get("products")
        if not isinstance(products, dict) or not products:
            raise ValueError(f"{region_id}: candidate evidence snapshot is incomplete.")
        loaded = _load_prepared_file(region_dir, region_id)
        if loaded is None:
            raise ValueError(
                f"{region_id}: stale candidate. Trial evidence changed since the candidate was built.")
        prepared, _ = loaded
        if products != prepared["preprocessing"]["products"]:
            raise ValueError(f"{region_id}: stale candidate. Trial evidence changed since the candidate was built.")
