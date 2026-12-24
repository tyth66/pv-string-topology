"""Normalize a proposed extraction without modifying the saved decisions."""

from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path

from pv_topology.contracts.snapshot import StationSnapshot
from pv_topology.contracts import ARTIFACT_PATHS as ROLES
from pv_topology.extract.region_extraction import source_ref
from pv_topology.extract.semantics import DEFAULT_PROFILE
from pv_topology.topology.artifact_targets import artifact_addresses, artifact_key, bind_artifacts, value_digest
from pv_topology.topology.revisions import apply_revisions, merge_changes, semantic_state
from pv_topology.workflow import review as review_workflow
from pv_topology.workflow.glyph_evidence import validate_glyph_chars
from pv_topology.workflow.units import _safe_region_id, access_spec_error, plan_regions
from pv_topology.workspace import TaskStore
from pv_topology.workspace.io import read_json

from pv_topology.workflow.evidence import _nonoverlay_view_matches, _validate_access_table_sources, _validate_declared_total_source, _validate_evidence


@dataclass
class ExtractionPlan:
    task_id: str
    task: dict
    config: dict
    mode: str
    ledger: dict
    regions: list[dict]
    pending: list[str]
    duplicates: list[str]
    changes: list[dict]
    revisions: list[dict] = field(default_factory=list)
    invalidations: list[dict] = field(default_factory=list)
    cache_root: Path | None = None
    trial_observation_root: Path | None = field(default=None, kw_only=True, repr=False)
    inputs: dict = field(kw_only=True, repr=False)
    station: StationSnapshot | None = field(default=None, repr=False, compare=False)

    @property
    def station_id(self):
        return self.inputs["job_id"]

    def preview_station(self, records):
        from pv_topology.contracts.station import compile_station

        return compile_station(self.station_id, {**records, "scope": self.ledger, "settings": self.config},
                               self.inputs, preview=True)


PDF_PARAMETER_KEYS = ("module", "cable", "label")
CAD_PARAMETER_KEYS = ("module_layer", "wire_layer")
RASTER_PARAMETER_KEYS = ("raster_wiring", "label")


def _validate_parameter_groups(value):
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError(
            "config.parameters must be an object of named parameter groups, for example "
            '{"roof": {"module": {...}, "cable": {...}, "label": {...}}} for PDF or '
            '{"roof": {"module_layer": "A", "wire_layer": "B"}} for CAD. '
            'Pass {"parameters": {}} to reuse automatic measurement.')
    for name, options in value.items():
        if options and not isinstance(options, dict):
            _reject_parameter_group(name, options)
    return value


def _reject_parameter_group(name, options):
    raise ValueError(
        f"config.parameters.{name} must be an object of region options, not {type(options).__name__}. "
        f'Define {{"parameters": {{"{name}": {{...}}}}}} or pass {{"parameters": {{}}}} '
        "to reuse automatic measurement.")


def _validate_parameter_contracts(config, regions, task):
    if config.get("mode") == "manual_pdf":
        return
    presets = config.get("parameters") or {}
    for region in regions:
        if region["role"] != "wiring":
            continue
        name = region.get("parameters")
        if not name:
            continue
        options = presets[name]
        if not options:
            continue
        if not isinstance(options, dict):
            _reject_parameter_group(name, options)
        drawing = Path(task["sources"][region["source_id"]]["drawing"])
        if drawing.suffix.lower() == ".pdf":
            required = RASTER_PARAMETER_KEYS if "raster_wiring" in options else PDF_PARAMETER_KEYS
        else:
            required = CAD_PARAMETER_KEYS
        missing = [key for key in required if key not in options]
        if missing:
            raise ValueError(
                f"config.parameters.{name} cannot measure {region['region_id']} on "
                f"{drawing.suffix.lower()} input: missing {missing}. A matching group needs "
                f"{list(required)}. Pass {{\"parameters\": {{}}}} to reuse automatic measurement.")


def validate_observations(ledger, regions, observations):
    wiring = {r["region_id"]: r for r in regions if r["role"] == "wiring"}
    if not isinstance(observations, dict) or not observations or observations.keys() != wiring.keys():
        raise ValueError("wiring_observations must cover every planned wiring region exactly once")
    for key, item in observations.items():
        if item == "automatic":
            continue
        if not isinstance(item, dict) or set(item) != {"source_ref", "basis", "strings"}:
            raise ValueError(f"{key}: expected source_ref, basis and strings")
        if not isinstance(item["basis"], str) or not item["basis"].strip():
            raise ValueError(f"{key}: missing wiring basis")
        if not isinstance(item["strings"], list) or not item["strings"]:
            raise ValueError(f"{key}: expected nonempty strings")
        ref = item["source_ref"]
        if (not isinstance(ref, dict) or ref.get("unit_id") != wiring[key]["unit_id"]
                or ref.get("source_id") != wiring[key]["source_id"] or not _nonoverlay_view_matches(ledger, ref)):
            raise ValueError(f"{key}: expected a viewed non-overlay source_ref for this unit")


def _review_outlines(directory, regions, reviews):
    active = {region["region_id"]: region for region in regions if region["role"] == "wiring"}
    resolved = {}
    for region_id, exclusions in reviews.items():
        region = active.get(region_id)
        if not region or region.get("parameters"):
            raise ValueError(f"{region_id}: select an automatically measured wiring region.")
        path = directory / "regions" / region_id / "extraction.json"
        record = read_json(path) if path.exists() else {}
        if not record.get("outline_review") or source_ref(record["region"]) != source_ref(region):
            raise ValueError(f"{region_id}: no pending outline review for this region.")
        candidates = [item["source_ref"]["seqnos"] for item in record["outline_review"]]
        if not isinstance(exclusions, list) or any(
                not isinstance(item, dict) or item.get("seqnos") not in candidates or not item.get("reason")
                for item in exclusions):
            raise ValueError(f"{region_id}: give each reviewed outline's seqnos and reason.")
        options = record["parameters"]
        options["module"]["exclude_outlines"] = exclusions
        resolved[region_id] = {"source_ref": source_ref(region), "parameters": options}
    return resolved


def saved_settings(config):
    # Scope and explicit access tables have been resolved into the ledger.
    settings = {k: v for k, v in config.items() if k not in ("scope", "unit_bounds")}
    if "calibration" in settings:
        settings["calibration"] = {k: v for k, v in settings["calibration"].items() if k != "access_tables"}
    return settings


def revision_state(directory, records, ledger, settings, artifacts, *, region_records=None):
    state = semantic_state(artifacts.get("manifest"), artifacts.get("topology"), artifacts.get("issues"))
    addresses = list(artifact_addresses(records))
    if not addresses:
        return state
    fields = {"mode", "parameters", "glyph_chars", "glyph_map", "reviewed_outlines", "calibration",
              "manifest", "declared_totals", "device_inventory", "registration_controls", "by_role"}
    documents = {**artifacts, "units": ledger,
                 "settings": {k: v for k, v in settings.items() if k in fields}}
    active = {region["region_id"] for region in ledger.get("regions", [])}
    regions = {}
    for address in addresses:
        role = address["role"]
        if role == "region":
            region_id = address["path"][0]
            if not _safe_region_id(region_id):
                raise ValueError("A region artifact path must start with a valid region_id.")
            if region_id in regions or region_id not in active:
                continue
            if region_records is None:
                path = directory / "regions" / region_id / "extraction.json"
                if not path.is_file() or path.resolve() != directory.resolve() / path.relative_to(directory):
                    continue
                record = read_json(path)
            else:
                record = region_records.get(region_id)
            if record is not None:
                regions[region_id] = {k: v for k, v in record.items() if k not in {"reused", "cache_schema", "key"}}
        elif role not in documents:
            path = directory / ROLES[role]
            if path.is_file():
                documents[role] = read_json(path)
    documents["region"] = regions
    result = documents.get("result")
    if result and "region_results" in result:
        documents["result"] = {**result, "region_results": {
            key: {k: v for k, v in row.items() if k != "reused"}
            for key, row in result["region_results"].items()}}
    return bind_artifacts(state, addresses, documents)


def reconcile_revisions(plan, artifacts, region_records):
    """Recheck judgments against this computation before exposing its result."""
    if not plan.revisions:
        return False
    state = revision_state(plan.cache_root, plan.revisions, plan.ledger, saved_settings(plan.config),
                           {**artifacts, "corrections": {"corrections": plan.changes}},
                           region_records=region_records)
    replay = apply_revisions(plan.revisions, plan.changes, [], artifacts["issues"]["issues"], state=state)
    changed = plan.changes != replay["changes"]
    plan.changes = replay["changes"]
    plan.revisions = plan.config["revision_history"] = replay["history"]
    plan.invalidations = replay["invalidations"]
    return changed


def prepare_plan(store: TaskStore, task_id: str, config: dict | None = None, *,
                 region_ids: set[str] | None = None, excluded_repair_ids=None) -> ExtractionPlan:
    """Resolve effective settings and validate the requested regions without writing to the task."""
    with store.lock(task_id):
        return _prepare_plan(store, task_id, config, region_ids, excluded_repair_ids)


def _prepare_plan(store, task_id, config, region_ids, excluded_repair_ids=None):
    directory = store.task_directory(task_id)
    task = store.read_task(task_id)
    settings_path = directory / "settings.json"
    previous = read_json(settings_path) if settings_path.exists() else {}
    requested = config or {}
    if "revision_history" in requested:
        raise ValueError("revision_history is maintained by prepare_plan and cannot be supplied in config.")
    incoming_revisions = requested.get("revisions", [])
    config = {**previous, **deepcopy(requested)}
    config.pop("revisions", None)
    if "semantic_profile" not in config and task.get("semantic_profile"):
        if task["semantic_profile"] != DEFAULT_PROFILE.as_dict():
            config["semantic_profile"] = deepcopy(task["semantic_profile"])
    inputs = store.station_inputs(task_id, task)
    if "delivery_schema" in config:
        raise ValueError("The station contract is fixed. Remove delivery_schema from extraction settings.")
    if "external_expected" in requested:
        raise ValueError("External expected is supplied by the job, not extraction parameters.")
    config.pop("external_expected", None)
    if inputs["expected"] is not None:
        config["external_expected"] = inputs["expected"]
    if "glyph_chars" in requested:
        if not isinstance(config["glyph_chars"], dict):
            raise ValueError("config.glyph_chars must be an object keyed by region_id.")
        prior = previous.get("glyph_chars")
        if config["glyph_chars"] and isinstance(prior, dict):
            config["glyph_chars"] = {**deepcopy(prior), **config["glyph_chars"]}
    parameters = _validate_parameter_groups(config.get("parameters"))
    if config.get("parameters"):
        prior = previous.get("parameters")
        config["parameters"] = {**prior, **parameters} if isinstance(prior, dict) else parameters
    mode = config.get("mode", "pdf" if Path(task["drawing"]).suffix.lower() == ".pdf" else "cad_auto")
    if mode not in ("manual_pdf", "pdf", "cad_auto", "cad_polyline", "cad_segmented"):
        raise ValueError(f"Unsupported mode: {mode}")
    if mode == "manual_pdf" and not isinstance(config.get("manifest"), dict):
        raise ValueError("manual_pdf needs manifest as an object.")
    ledger = read_json(directory / "units.json")
    joint_sources = [Path(name).stem for name, item in inputs["files"].items() if item.get("source_role") == "main"]
    if joint_sources:
        ledger["joint_sources"] = joint_sources
    _validate_declared_total_source(config, ledger)
    for item in config.get("registration_controls", []):
        if not item.get("basis") or not all(_nonoverlay_view_matches(ledger, item[field])
                                            for field in ("source_ref", "target_ref")):
            raise ValueError("Registration needs a basis and two viewed originals.")
    for item in config.get("device_inventory", []):
        if not _nonoverlay_view_matches(ledger, item["source_ref"]):
            raise ValueError("device_inventory needs a viewed original source_ref.")
    issues_path = directory / ROLES["issues"]
    corrections_path = directory / ROLES["corrections"]
    issues_doc = read_json(issues_path) if issues_path.exists() else None
    issues = issues_doc["issues"] if issues_doc is not None else []
    incoming_corrections = review_workflow.expand_review_group_corrections(
        directory, ledger, config.pop("corrections", []), issues_doc or {"issues": []}, task_id=task_id)
    stored_corrections = read_json(corrections_path)["corrections"]
    if excluded_repair_ids:
        excluded = set(excluded_repair_ids)
        stored_corrections = [
            item for item in stored_corrections
            if not (isinstance(item, dict) and isinstance(item.get("auto_repair"), dict)
                    and (item["auto_repair"].get("repair_id") in excluded
                         or item["auto_repair"].get("combined_repair_id") in excluded))
        ]
    changes = merge_changes(stored_corrections, incoming_corrections,
                            issues, lambda item, issue: _validate_evidence(ledger, item, issue))
    history = previous.get("revision_history", [])
    if not isinstance(incoming_revisions, list) or not isinstance(history, list):
        raise ValueError("revisions and stored revision_history must be lists.")
    state = None
    if history or incoming_revisions:
        artifacts = {"issues": issues_doc}
        for role in ("manifest", "topology"):
            path = directory / ROLES[role]
            artifacts[role] = read_json(path) if path.is_file() else None
        state = revision_state(directory, history + incoming_revisions, ledger, saved_settings(config), artifacts)
        # A proposal compares its base to the previous version, but depends on the new inputs.
        state["prior_settings"] = {
            artifact_key(address): value_digest(previous, address["path"])
            for address in artifact_addresses(incoming_revisions) if address["role"] == "settings"}
    revision_result = apply_revisions(
        history, changes, incoming_revisions, issues,
        evidence=lambda item, issue: _validate_evidence(ledger, item, issue),
        state=state,
    )
    changes = revision_result["changes"]
    revisions = revision_result["history"]
    invalidations = revision_result["invalidations"]
    if revisions:
        config["revision_history"] = revisions
    regions, pending, duplicates = plan_regions(ledger, config)
    if "glyph_chars" in requested:
        validate_glyph_chars({"glyph_chars": requested["glyph_chars"]}, regions=regions)
    elif "glyph_chars" in config:
        validate_glyph_chars({"glyph_chars": config["glyph_chars"]})
    if mode == "manual_pdf":
        regions = [region for region in regions if region["role"] == "access"]
    if "wiring_observations" in config:
        validate_observations(ledger, regions, config["wiring_observations"])
    if region_ids is not None:
        regions = [region for region in regions if region["region_id"] in region_ids]
        if {region["region_id"] for region in regions} != region_ids:
            raise ValueError("Use region ids from plan_regions with the same config.")
    for region in regions:
        if region["role"] == "access" and (error := access_spec_error(region)):
            raise ValueError(f"{region['region_id']}: {error}")
    _validate_access_table_sources(ledger, regions)
    _validate_parameter_contracts(config, regions, task)
    reviews = config.pop("outline_reviews", {})
    if reviews:
        config["reviewed_outlines"] = {**previous.get("reviewed_outlines", {}),
                                       **_review_outlines(directory, regions, reviews)}
    return ExtractionPlan(task_id, task, config, mode, ledger, regions, pending, duplicates, changes,
                          revisions=revisions, invalidations=invalidations, cache_root=directory, inputs=inputs)
