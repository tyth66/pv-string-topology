"""Normalize a proposed extraction without modifying the saved decisions."""

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from pv_topology.contracts import ARTIFACT_PATHS as ROLES
from pv_topology.extract.region_extraction import source_ref
from pv_topology.topology.corrections import update_changes
from pv_topology.workflow.glyph_evidence import validate_glyph_chars
from pv_topology.workflow.units import access_spec_error, plan_regions
from pv_topology.workspace import TaskStore
from pv_topology.workspace.io import read_json

from .evidence import _validate_access_table_sources, _validate_declared_total_source, _validate_evidence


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
    cache_root: Path | None = None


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


def prepare_plan(store: TaskStore, task_id: str, config: dict | None = None, *,
                 region_ids: set[str] | None = None) -> ExtractionPlan:
    """Resolve effective settings and validate the requested regions without writing to the task."""
    with store.lock(task_id):
        return _prepare_plan(store, task_id, config, region_ids)


def _prepare_plan(store, task_id, config, region_ids):
    directory = store.task_directory(task_id)
    task = store.read_task(task_id)
    settings_path = directory / "settings.json"
    previous = read_json(settings_path) if settings_path.exists() else {}
    requested = config or {}
    config = {**previous, **deepcopy(requested)}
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
    _validate_declared_total_source(config, ledger)
    issues_path = directory / ROLES["issues"]
    corrections_path = directory / ROLES["corrections"]
    changes = update_changes(read_json(corrections_path)["corrections"], config.pop("corrections", []),
                             read_json(issues_path)["issues"] if issues_path.exists() else [],
                             lambda item, issue: _validate_evidence(ledger, item, issue))
    regions, pending, duplicates = plan_regions(ledger, config)
    if "glyph_chars" in requested:
        validate_glyph_chars({"glyph_chars": requested["glyph_chars"]}, regions=regions)
    elif "glyph_chars" in config:
        validate_glyph_chars({"glyph_chars": config["glyph_chars"]})
    if mode == "manual_pdf":
        regions = [region for region in regions if region["role"] == "access"]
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
                          cache_root=directory)
