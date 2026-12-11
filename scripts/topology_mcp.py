#!/usr/bin/env python3
"""Project-local MCP adapter for the whole-drawing topology workflow."""

from base64 import b64encode
from io import BytesIO
import json
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from typing import Annotated, Any, Literal
from uuid import uuid4

from mcp.server.fastmcp import FastMCP
from mcp.types import CallToolResult, ImageContent, TextContent
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from compile_topology import write_json
from drawing_regions import ordered_box
from evidence_refs import evidence_record, is_locator
from extract_pdf_strings import read_access_tables
from inspect_source import cad_entity, inspect_dxf, pdf_page, source_info
from mcp_book_review import (NO_PROGRESS_LIMIT, POLICY_VERSION, area_key, merge_checks,
                             next_review_work, observation_first_enabled, page_key, pending_observations,
                             pipeline_stage)
from pdf_access_tables import pdf_access_specs
from pdf_review_grid import grid_candidates, locate_grid_rows
from review_source import (cad_proposal, path_passages, pdf_access, pdf_crops, pdf_rect,
                           review_calibration)
from review_workflow import pdf_geometry_signatures
from run_topology import (RECEIPTS, TASK_VERSION, digest, error_code, execute, locked_directory, outcome,
                           publication_receipt, read, record_error)
from task_submission import commit_submission, locked_task, task_submission
from topology_contract import Evidence, TaskError, fields
from whole_book_review import BOOK_FIELDS

SKILL = Path(__file__).resolve().parents[1]
WORKSPACE = Path.cwd().resolve()
RUNS = WORKSPACE / "runs" / "mcp"
GUIDES = {
    "skill": "SKILL.md",
    "workflow": "references/mcp-workflow.md",
    "fields": "references/task-contract.md",
    "review_rules": "references/agent-review.md",
    "calibration": "references/vector-workflow.md",
    "manifest_rules": "references/manifest-format.md",
    "io_schema": "references/io-schema.json",
}
DRAWINGS = {".pdf", ".dwg", ".dxf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
TASK_SECTIONS = ("scope", "holdouts", "extraction", "review")
DEFAULT_BOOK = {"guided": True, "source_first": True, "observation_first": True,
                "policy_version": POLICY_VERSION, "pages": [], "page_checks": [], "string_checks": []}
MAX_IMAGES = 4
IMAGE_SIDE = 2400
JSON_BYTES = 18000
CAD_PARAMETERS = {
    "cad_polyline": {"module_layer", "wire_layer", "label_layer", "terminal_blocks", "label_distance",
                     "label_margin"},
    "cad_segmented": {"module_layer", "module_block", "module_size", "size_tolerance", "wire_layer",
                      "wire_color", "label_layer", "label_pattern", "label_unmatched", "join_tolerance",
                      "min_intersection", "max_center_offset", "min_members", "match_distance", "match_margin"},
}

mcp = FastMCP("pv_topology", instructions=(
    "Extract one drawing booklet into inverter/MPPT/string/module topology. "
    "Routine path: discover -> advance -> view_evidence_batch -> read_artifact; extract and finalize stay as "
    "compatibility and debugging entries. New tasks run the source-first quality level (whole_book with guided "
    "and source_first true): page re-reads plus per-string original order. Declare source_first false (guided "
    "level) or both guided false and source_first false (compatibility level) in the first config call; "
    "the level can only be strengthened once work has started. "
    "Workflow: (1) discover binds the original and returns task_id; (2) advance runs deterministic work and "
    "returns next_action plus review_work; (3) submit every field named by next_action.fields, using "
    "view_evidence to judge the original drawing; (4) work the review_work item in order - kind=pages "
    "registers review.whole_book.pages, then page_checks, then string_checks, and each record needs the "
    "revision from read_artifact(role='whole_book_review'); (5) advance publishes and returns the "
    "publication_id. Publishing always requires the whole-drawing review, so a finalize without registered "
    "pages is blocked with whole_book_required or whole_book_scope. Keep calling the same task_id. "
    "Diagnostics and next_action are the authority for the next step. When a judgment needs more than the "
    "returned numbers, read the matching guide: calibration (linework encodings and how to calibrate a region), "
    "review_rules (conflict handling, holdouts, evidence), manifest_rules (manifest semantics), fields and "
    "workflow (field contract and examples). The guide role named by a diagnostic is the one that unblocks it."
), log_level="WARNING")


class HoldoutSample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    string_id: str
    label_ref: dict[str, Any]
    route_ref: dict[str, Any]
    inverter_id: str | None = Field(description="Original inverter ID, or null when unknown.")
    mppt: str | None = Field(description="Original per-string MPPT, or null when unknown.")
    ordered_module_refs: list[dict[str, Any]] | None = Field(
        default=None, description="Original component refs in independently read series order.")
    ordered_module_points: list[list[float]] | None = Field(
        default=None, description="PDF original component interior points in series order, instead of refs.")
    ordered_module_ids: list[str] | None = Field(default=None, description="IDs for a follow-up check after extraction.")
    access_ref: dict[str, Any] | None = None
    access_refs: list[dict[str, Any]] | None = None
    terminal: str | None = None
    direction_basis: str | None = None
    reason: str | None = Field(default=None, description="Why a post-freeze follow-up changes the expectation.")


class Holdouts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calibration_string_ids: list[str] = Field(default_factory=list)
    samples: list[HoldoutSample] = Field(default_factory=list)
    access_blocks: list[dict[str, Any]] = Field(default_factory=list)
    followups: list[HoldoutSample] = Field(default_factory=list)


class EvidenceLocator(BaseModel):
    """Where one observation sits in the original: a page or layout plus bbox, seqnos or entity handles."""

    model_config = ConfigDict(extra="allow")

    source_id: str | None = None
    file: str | None = None
    sha256: str | None = None
    page: int | None = None
    layout: str | None = None
    bbox: list[float] | None = None
    coordinate_frame: Literal["pdf_display_pt", "drawing_xy", "image_px"] | None = None
    seqnos: list[int] | None = None
    path_items: list[dict[str, Any]] | None = None
    entity_handles: list[str] | None = None
    layer: str | None = None
    region_id: str | None = None


class PageCheck(BaseModel):
    """Second original read of one page or layout under guided review."""

    model_config = ConfigDict(extra="forbid")

    target: EvidenceLocator
    revision: str = Field(description="guided_pages[].revision for this target.")
    source_ref: EvidenceLocator = Field(description="Full original page or CAD layout that was read.")
    reason: str
    wiring: list[EvidenceLocator] = Field(default_factory=list)
    access: list[EvidenceLocator] = Field(default_factory=list)
    continuations: list[EvidenceLocator] = Field(default_factory=list)


class StringCheck(BaseModel):
    """Independent original read of one string under guided review."""

    model_config = ConfigDict(extra="forbid")

    string_id: str
    revision: str = Field(description="guided_strings[].revision for this string.")
    reason: str
    observed_string_id: str | None = Field(default=None, description="The string identifier read from the original.")
    label_ref: EvidenceLocator | None = None
    route_ref: EvidenceLocator | None = None
    module_ids: list[str] | None = None
    ordered_module_ids: list[str] | None = None
    ordered_module_refs: list[EvidenceLocator] | None = None
    ordered_module_points: list[list[float]] | None = None
    member_refs: list[EvidenceLocator] | None = None
    path_unresolved: dict[str, Any] | None = Field(
        default=None, description="Record field (route or order), reason and original source_refs searched.")
    inverter_id: str | None = None
    inverter_refs: list[EvidenceLocator] = Field(default_factory=list)
    mppt: str | None = None
    mppt_status: str | None = None
    mppt_refs: list[EvidenceLocator] = Field(default_factory=list)

class WholeBookConfig(BaseModel):
    """Whole-drawing review records; the engine reconciliation consumes exactly these keys."""

    model_config = ConfigDict(extra="forbid")

    pages: list[dict[str, Any]] | None = None
    census: list[dict[str, Any]] | None = None
    access_checks: list[dict[str, Any]] | None = None
    verified: dict[str, Any] | None = None
    inferences: list[dict[str, Any]] | None = None
    mppt_unresolved: list[dict[str, Any]] | None = None
    guided: bool | None = None
    source_first: bool | None = None
    observation_first: bool | None = None
    policy_version: int | None = None
    page_checks: list[PageCheck] | None = None
    view_checks: list[dict[str, Any]] | None = None
    string_checks: list[StringCheck] | None = None
    blocker: dict[str, Any] | None = None
    reset_string_checks: bool | None = None


class ReviewConfig(BaseModel):
    """Evidence revisions accepted under review; unknown keys are rejected instead of being dropped."""

    model_config = ConfigDict(extra="forbid")

    labels: list[dict[str, Any]] | None = None
    access: list[dict[str, Any]] | None = None
    source_issues: list[dict[str, Any]] | None = None
    inverter_groups: list[dict[str, Any]] | None = None
    labels_complete: bool | None = None
    access_string_pattern: str | None = None
    glyph_map: dict[str, Any] | None = None
    cable_acceptance: dict[str, Any] | None = None
    whole_book: WholeBookConfig | None = None


class TaskConfig(BaseModel):
    """Config patch submitted with extract, finalize and advance."""

    model_config = ConfigDict(extra="forbid")

    scope: dict[str, Any] | None = None
    holdouts: Holdouts | None = None
    extraction: dict[str, Any] | None = None
    review: ReviewConfig | None = None


class Diagnostic(BaseModel):
    """One actionable finding: a stable code, the offending field and the guide that unblocks it."""

    model_config = ConfigDict(extra="allow")

    code: str
    message: str
    field: str | None = None
    guide: str | None = None


class NextAction(BaseModel):
    """The deterministic next step: which tool to call and which config fields it needs."""

    model_config = ConfigDict(extra="allow")

    action: Literal["discover", "extract", "finalize", "audit", "advance"]
    fields: list[str] = Field(default_factory=list)


class ArtifactIndex(BaseModel):
    """One artifact the current result indexes, with the digest that binds it."""

    model_config = ConfigDict(extra="allow")

    path: str
    media_type: str
    sha256: str


class SourceIdentity(BaseModel):
    """The original this task is bound to."""

    model_config = ConfigDict(extra="allow")

    path: str
    sha256: str
    format: str | None = None


class RequestError(BaseModel):
    """Why a call was rejected or failed, and whether retrying can help."""

    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    field: str | None = None
    retryable: bool


class ReviewWork(BaseModel):
    """The single review item to work on now: its kind, size and the records or requests it needs."""

    model_config = ConfigDict(extra="allow")

    kind: Literal["pages", "page_checks", "string_checks", "continuations", "census", "access_checks", "access",
                  "resolve_route", "resolve_inverter", "resolve_mppt", "resolve_difference", "blocked",
                  "configuration", "review_duplicate_views", "calibrate_width", "resolve_component_ownership"]
    remaining: int | None = None
    section: list[str] | None = None
    items: list[dict[str, Any]] | None = None
    requests: list[dict[str, Any]] | None = None
    fields: list[str] | None = None


class TaskResult(BaseModel):
    """Reply of discover, extract, finalize and advance: the task state plus this call's request state."""

    model_config = ConfigDict(extra="allow")

    document_type: str
    schema_version: str
    action: Literal["discover", "extract", "finalize", "audit"] | None = None
    status: Literal["needs_input", "needs_review", "completed", "completed_with_unresolved", "failed"]
    sources: dict[str, SourceIdentity] = Field(default_factory=dict)
    publication_id: str | None = None
    diagnostics: list[Diagnostic] = Field(default_factory=list)
    next_action: NextAction | None = None
    artifacts: dict[str, ArtifactIndex] = Field(default_factory=dict)
    quality_level: Literal["source_first", "guided", "whole_book", "engine_only"] | None = None
    gates_not_checked: list[str] = Field(default_factory=list)
    review_work: ReviewWork | None = None
    stage: str | None = None
    task_id: str | None = None
    result_path: str | None = None
    request_status: Literal["applied", "observed", "rejected", "failed"] | None = None
    task_status: str | None = None
    config_applied: bool | None = None
    task_revision: int | None = None
    deduplicated: bool | None = None
    error: RequestError | None = None


class ArtifactResult(BaseModel):
    """Reply of read_artifact: the requested document under data, or a paging hint for oversized sections."""

    model_config = ConfigDict(extra="allow")

    data: Any = None
    total: int | None = None
    offset: int | None = None
    next_offset: int | None = None
    sections: list[dict[str, Any]] | None = None
    message: str | None = None
    entry_section: list[str | int] | None = None
    keys: list[str] | None = None


class EvidenceImage(BaseModel):
    """One image block returned beside the structured evidence payload."""

    model_config = ConfigDict(extra="allow")

    index: int
    media_type: str


class EvidenceResult(BaseModel):
    """Structured payload of view_evidence and view_evidence_batch; per-kind keys follow request.kind."""

    model_config = ConfigDict(extra="allow")

    images: list[EvidenceImage] = Field(default_factory=list)


class RequestConfig(BaseModel):
    """Config patch accepted by extract, finalize and advance; unknown sections are rejected."""

    model_config = ConfigDict(extra="forbid")

    scope: dict[str, Any] | None = None
    holdouts: Holdouts | None = None
    extraction: dict[str, Any] | None = None
    review: dict[str, Any] | None = None

def registered_original(path: str) -> dict:
    file = (WORKSPACE / path).resolve()
    if not file.is_relative_to(WORKSPACE) or file.is_relative_to(WORKSPACE / "runs"):
        fault("invalid_config", "Register an original drawing under the current project outside runs/.",
              field="source")
    if file.suffix.lower() not in DRAWINGS or not file.is_file():
        fault("source_invalid", f"Original drawing is missing or has an unsupported format: {file}",
              field="source", retryable=False)
    return {"path": str(file), "sha256": source_info(file)["sha256"]}


def guarded(action, call, *args, **kwargs):
    """Run one tool body; every failure leaves as the structured envelope instead of a bare string."""
    try:
        return call(*args, **kwargs)
    except ToolFault as exc:
        return fault_result(action, exc)
    except Exception as exc:
        return fault_result(action, ToolFault(error_code(exc), str(exc)))

ERROR_CODES = {
    "invalid_config": "The submitted config or request is malformed; error.field names the offending path.",
    "source_invalid": "The original drawing is missing, truncated or not readable in its declared format.",
    "source_changed": "The original no longer matches the digest this task is bound to.",
    "artifact_not_found": "The requested artifact is not part of the current task result yet.",
    "invalid_section": "The requested section path does not exist in that document.",
    "stale_revision": "A submitted recheck carries a revision the draft no longer has.",
    "evidence_missing": "A string still lacks the original evidence its review depends on.",
    "engine_timeout": "The extraction engine exceeded its time budget.",
    "audit_failed": "Recomputing the publication disagreed with the delivered artifacts.",
    "invalid_input_or_io": "Unexpected input or I/O failure; the message names the cause.",
}


class ToolFault(Exception):
    """A tool-level failure that both protocol and business replies report the same way."""

    def __init__(self, code, message, field=None, retryable=True, guide=None):
        self.code = code
        self.message = message
        self.field = field
        self.retryable = retryable
        self.guide = guide
        super().__init__(json.dumps(self.error(), ensure_ascii=False))

    def error(self):
        return {"code": self.code, "message": self.message, "field": self.field, "retryable": self.retryable}


def fault(code, message, field=None, retryable=True, guide=None):
    raise ToolFault(code, message, field, retryable, guide)


def fault_envelope(action, exc, *, task_id=None, stored=None, revision=None):
    """One error shape for both protocol errors and rejected calls: a TaskResult with the failure filled in."""
    diagnostic = {"code": exc.code, "message": exc.message}
    if exc.field is not None:
        diagnostic["field"] = exc.field
    if exc.guide is not None:
        diagnostic["guide"] = exc.guide
    return {"document_type": "pv_topology_result", "schema_version": TASK_VERSION, "action": action,
            "status": "failed", "stage": "failed", "sources": {}, "publication_id": None,
            "diagnostics": [diagnostic],
            "next_action": None, "artifacts": {}, "quality_level": None, "gates_not_checked": [],
            "task_id": task_id, "request_status": "rejected", "task_status": stored, "config_applied": False,
            "task_revision": revision, "error": exc.error()}


def fault_result(action, exc, *, task_id=None, stored=None, revision=None) -> CallToolResult:
    """Protocol-level failure: isError set, with the same structured envelope business errors use."""
    payload = fault_envelope(action, exc, task_id=task_id, stored=stored, revision=revision)
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return CallToolResult(isError=True, content=[TextContent(type="text", text=text)], structuredContent=payload)

def task_directory(task_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise ValueError("Use the task_id returned by discover.")
    directory = (RUNS / task_id).resolve()
    if directory.parent != RUNS or not directory.is_dir():
        raise ValueError("This task_id does not identify a saved MCP task.")
    return directory


def run_action(directory: Path, action: str, publication_id: str | None = None) -> dict:
    return run_task(directory, directory / "task.json", action, publication_id)


def run_task(directory: Path, task_path: Path, action: str, publication_id: str | None = None) -> dict:
    result = outcome(action)
    try:
        execute(action, task_path, result, publication_id)
    except Exception as exc:  # An engine failure is reported, never leaked as a protocol error.
        record_error(result, exc)
    return {"task_id": directory.name,
            "result_path": str((directory / "result" / "result.json").relative_to(WORKSPACE)), **result}


def verify_cad_options(extraction: dict, scope: dict) -> None:
    mode = extraction.get("mode")
    if mode not in CAD_PARAMETERS:
        return
    presets = extraction.get("parameters", {})
    if not isinstance(presets, dict):
        raise ValueError("CAD extraction parameters must be an object.")
    for name, preset in presets.items():
        if not isinstance(preset, dict) or preset.get("mode", mode) not in CAD_PARAMETERS:
            raise ValueError(f"Invalid CAD parameter set {name!r}.")
        options = fields(preset, f"parameters.{name}", CAD_PARAMETERS[preset.get("mode", mode)] | {"mode"})
        verify_cad_values(options.values())
    if "access" in extraction:
        access = fields(extraction["access"], "access",
                        ("table_layer", "text_layer", "line_tolerance", "layout", "source_id", "inverter_groups"))
        verify_cad_values(value for key, value in access.items() if key not in ("inverter_groups", "source_id"))
    verify_cad_values(region["layout"] for region in scope.get("regions", []) if "layout" in region)


def verify_cad_values(values) -> None:
    for value in values:
        for argument in value if isinstance(value, list) else (value,):
            if isinstance(argument, str) and argument.startswith("--"):
                raise ValueError("CAD parameter values cannot be command options.")


def bad_config(message, field):
    raise TaskError("invalid_config", message, field)


def validate_config(config: dict) -> None:
    """Reject a patch whose nested shapes the engine contract cannot accept, before anything is written."""
    if not isinstance(config, dict):
        bad_config("Submit config as an object.", "config")
    for key in config:
        if key not in TASK_SECTIONS:
            bad_config(f"Unknown config section {key!r}. Use {chr(44).join(TASK_SECTIONS)}.", key)
    if "scope" in config:
        scope = config["scope"]
        if not isinstance(scope, dict):
            bad_config("Submit scope as an object.", "scope")
        regions = scope.get("regions")
        if not isinstance(regions, list) or any(not isinstance(region, dict) for region in regions):
            bad_config("Submit scope.regions as an array of objects.", "scope.regions")
        for index, region in enumerate(regions):
            decision = region.get("decision")
            if decision is not None and decision not in ("extract", "reference", "exclude"):
                bad_config("A scope region decision is extract, reference or exclude.",
                           f"scope.regions[{index}].decision")
    if "holdouts" in config:
        holdouts = config["holdouts"]
        if not isinstance(holdouts, dict):
            bad_config("Submit holdouts as an object.", "holdouts")
        for name, kind, label in (("calibration_string_ids", str, "an array of string IDs"),
                                  ("samples", dict, "an array of sample objects"),
                                  ("access_blocks", dict, "an array of locator objects"),
                                  ("followups", dict, "an array of sample objects")):
            if name not in holdouts:
                continue
            value = holdouts[name]
            if not isinstance(value, list) or any(not isinstance(item, kind) for item in value):
                bad_config(f"Submit holdouts.{name} as {label}.", f"holdouts.{name}")
    if "extraction" in config:
        extraction = config["extraction"]
        if not isinstance(extraction, dict):
            bad_config("Submit extraction as an object.", "extraction")
        mode = extraction.get("mode")
        if mode is not None and mode not in ("pdf", "cad_segmented", "cad_polyline", "manual_image", "manual_pdf"):
            bad_config("Select a supported extraction mode.", "extraction.mode")
        for name in ("parameters", "calibration", "access", "expected_counts"):
            if name in extraction and not isinstance(extraction[name], dict):
                bad_config(f"Submit extraction.{name} as an object.", f"extraction.{name}")
    if "review" in config:
        review = config["review"]
        if not isinstance(review, dict):
            bad_config("Submit review as an object.", "review")
        for name in ("labels", "access", "source_issues"):
            if name in review and (not isinstance(review[name], list)
                                   or any(not isinstance(row, dict) for row in review[name])):
                bad_config(f"Submit review.{name} as an array of objects.", f"review.{name}")


def stage_attachment(attachments: dict, name: str, data: dict) -> str:
    filename = attachment_name(name, data)
    attachments[filename] = data
    return filename


def attachment_name(name: str, data: dict) -> str:
    return f"{name}-{digest(data)}.json"


def merge_task(directory: Path, task: dict, config: dict, attachments: dict) -> dict:
    """Validate the candidate and collect attachments before writing anything."""
    validate_config(config)
    fields(config, "config", TASK_SECTIONS)
    task = dict(task)
    saved_holdouts = task.get("holdouts", {})
    if "scope" in config:
        task["scope"] = fields(config["scope"], "scope", ("regions",))
    if "holdouts" in config:
        holdouts = dict(fields(config["holdouts"], "holdouts",
                               ("calibration_string_ids", "samples", "access_blocks", "followups")))
        if holdouts.get("followups"):
            holdouts["followups"] = list({row["string_id"]: row for row in [
                *saved_holdouts.get("followups", []), *holdouts["followups"],
            ]}.values())
        task["holdouts"] = {**saved_holdouts, **holdouts}
    if "extraction" in config:
        extraction = fields(config["extraction"], "extraction",
                            ("mode", "calibration", "parameters", "access", "expected_counts", "manifest"))
        extraction = dict(extraction)
        prior = task.get("extraction", {})
        if "label_pattern" in prior:
            extraction["label_pattern"] = prior["label_pattern"]
        if "manifest" in extraction:
            manifest = extraction["manifest"]
            if not isinstance(manifest, dict):
                raise ValueError("Submit extraction.manifest as a JSON object.")
            extraction["manifest"] = stage_attachment(attachments, "manifest", manifest)
        corrections = config["extraction"].keys()
        task["extraction"] = ({**prior, **extraction}
                              if corrections and corrections <= {"expected_counts", "manifest"} else extraction)
    if "review" in config:
        updates = fields(config["review"], "review",
                         ("labels", "access", "source_issues", "inverter_groups", "labels_complete",
                          "access_string_pattern", "glyph_map", "cable_acceptance", "whole_book"))
        updates = dict(updates)
        if "whole_book" in updates:
            whole_book = dict(fields(updates.pop("whole_book"), "review.whole_book", (*BOOK_FIELDS, "reset_string_checks")))
            saved = task.get("whole_book", {})
            for name in ("observation_first", "policy_version"):
                if name in whole_book and whole_book[name] != saved.get(name, 1 if name == "policy_version" else False):
                    raise TaskError("invalid_config", f"{name} is registered by discover, not by the client.",
                                    f"review.whole_book.{name}")
            work = directory / "result/work"
            # The quality policy is chosen before any work exists; afterwards it may only be strengthened.
            started = any((work / name).exists() for name in ("profile.json", "prepared", "draft.json",
                                                              "coverage.json"))
            guided = whole_book["guided"] if "guided" in whole_book else saved.get("guided", True)
            if type(guided) is not bool or (saved.get("guided") and not guided and started):
                raise ValueError("guided must be a boolean and stays enabled once the task has started.")
            source_first = (whole_book["source_first"] if "source_first" in whole_book
                            else saved.get("source_first", True))
            if type(source_first) is not bool or (source_first and not guided) or (
                    saved.get("source_first") and not source_first and started):
                raise ValueError("source_first requires guided=true and stays enabled once the task has started.")
            if source_first and not saved.get("source_first") and (work / "draft.json").is_file():
                raise ValueError("Enable source_first before the first draft.")
            reset = whole_book.pop("reset_string_checks", False)
            if type(reset) is not bool or (not guided and (
                    reset or {"page_checks", "string_checks", "blocker"} & whole_book.keys())):
                raise ValueError("Guided batch records require guided=true.")
            if "page_checks" in whole_book:
                whole_book["page_checks"] = merge_checks(saved.get("page_checks", []), whole_book["page_checks"],
                                                         lambda row: page_key(row["target"]))
            if reset or "string_checks" in whole_book:
                if source_first and any("module_ids" in row for row in whole_book.get("string_checks", [])):
                    raise TaskError("invalid_book_review", "Submit source-first observations using original ordered module references or points.")
                whole_book["string_checks"] = merge_checks([] if reset else saved.get("string_checks", []),
                                                           whole_book.get("string_checks", []),
                                                           lambda row: row["string_id"])
            task["whole_book"] = {key: value for key, value in (saved | whole_book).items()
                                  if key != "blocker" or value is not None}
        access = updates.get("access")
        if access is not None:
            if not isinstance(access, list) or any(not isinstance(row, dict) for row in access):
                raise TaskError("invalid_review_access", "review.access must contain an array of evidence records.")
            missing = [str(row.get("string_id") or index) for index, row in enumerate(access, 1)
                       if row.get("status") not in ("match_label", "unresolved") and not is_locator(row.get("plan_ref"))]
            if missing:
                raise TaskError("invalid_review_access",
                                f"review.access has {len(missing)} direct records without plan_ref "
                                f"({', '.join(missing[:5])}). Use the original plan label for plan_ref and "
                                "the original inverter or MPPT statement for source_ref.")
        review = {**task.get("review", {}), **updates}
        if updates.get("glyph_map") is not None:
            if not isinstance(updates["glyph_map"], dict):
                raise ValueError("Submit review.glyph_map as a JSON object.")
            review["glyph_map"] = stage_attachment(attachments, "glyph-map", updates["glyph_map"])
        task["review"] = {key: value for key, value in review.items() if value is not None}
    if task.get("whole_book", {}).get("source_first"):
        holdouts = task.get("holdouts", {})
        frozen = (directory / "result/work/engine" / RECEIPTS["holdout_plan"]).is_file()
        if frozen and any(holdouts.get(key) != saved_holdouts.get(key) for key in ("samples", "access_blocks")):
            raise TaskError("frozen_holdouts", "Original samples and access blocks are frozen. Record a located correction in holdouts.followups.")
        if holdouts.get("followups") and (not frozen or any(
                not isinstance(row.get("reason"), str) or not row["reason"].strip() or "ordered_module_ids" in row
                for row in holdouts["followups"])):
            raise TaskError("invalid_holdout_followup", "After freeze, a follow-up needs original component references or points and a reason.")
    elif task.get("holdouts", {}).get("followups"):
        raise TaskError("invalid_holdout_followup", "Use source_first=true for separate follow-up samples.")
    verify_cad_options(task.get("extraction", {}), task.get("scope", {}))
    return task


def as_config(config) -> dict | None:
    if config is None:
        return None
    if isinstance(config, TaskConfig):
        return config.model_dump(exclude_unset=True)
    if isinstance(config, dict):
        try:
            return TaskConfig.model_validate(config).model_dump(exclude_unset=True)
        except ValidationError as exc:
            issue = exc.errors()[0]
            bad_config(issue["msg"], ".".join(str(part) for part in issue["loc"]))
    bad_config("Submit config as an object.", "config")


REQUEST_LOG = "work/requests.json"
REQUEST_LOG_KEEP = 20


def request_log(directory: Path) -> dict:
    path = directory / "result" / REQUEST_LOG
    return read(path) if path.is_file() else {}


def record_request(directory: Path, request_id, request, reply, log) -> None:
    if request_id is None:
        return
    log[request_id] = {"request": request, "reply": reply}
    path = directory / "result" / REQUEST_LOG
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {key: log[key] for key in list(log)[-REQUEST_LOG_KEEP:]})


def submit(task_id: str, action: str, config, *, expected_task_revision=None, request_id: str | None = None) -> dict:
    directory = task_directory(task_id)
    with locked_task(directory):
        return submit_locked(directory, task_id, action, config,
                             expected_task_revision=expected_task_revision, request_id=request_id)


def run_advance(directory: Path, path: Path, previous: dict) -> dict:
    work = directory / "result/work"
    pending = previous["next_action"] or {}
    action = "finalize" if (work / "draft.json").is_file() and pending.get("action") != "extract" else "extract"
    result = run_task(directory, path, action)
    if any(item["code"] == "draft_inputs_changed" for item in result["diagnostics"]):
        result = run_task(directory, path, "extract")
    if result["status"] == "needs_review" and not read(work / "whole-book-review.json")["issues"]:
        result = run_task(directory, path, "finalize")
    return result


def submit_locked(directory: Path, task_id: str, action: str, config, *,
                  expected_task_revision=None, request_id: str | None = None) -> dict:
    """Apply one public request under the task lock, including every engine step it requires."""
    advancing = action == "advance"
    result = outcome("extract" if advancing else action)
    revision = None
    stored = None
    attachments = {}
    task_path = directory / "task.json"
    saved = directory / "result/result.json"
    try:
        task = read(task_path)
        revision = task.get("task_revision", 0)
        previous = saved.read_bytes()
        previous_result = json.loads(previous)
        stored = previous_result["status"]
        patch = as_config(config)
        request = digest({"action": action, "config": patch, "expected_task_revision": expected_task_revision})
        log = request_log(directory)
        if request_id is not None and request_id in log:
            entry = log[request_id]
            if isinstance(entry, dict) and "request" in entry and "reply" in entry:
                if entry["request"] != request:
                    exc = ToolFault("invalid_config",
                                    "This request_id was already used for a different request; use a new id.",
                                    field="request_id")
                    return fault_envelope(result["action"], exc, task_id=task_id, stored=stored, revision=revision)
                return {**entry["reply"], "deduplicated": True}
            return {**entry, "deduplicated": True}
        if expected_task_revision is not None and expected_task_revision != revision:
            exc = ToolFault("stale_revision",
                            f"This call expected task_revision {expected_task_revision} but the task is at {revision}.",
                            field="expected_task_revision")
            answer = fault_envelope(result["action"], exc, task_id=task_id, stored=stored, revision=revision)
            if work := review_work(directory, {**previous_result, "task_revision": revision}):
                answer["review_work"] = work
            return answer
        candidate = dict(task)
        if advancing:
            candidate.setdefault("whole_book", {**DEFAULT_BOOK, "guided": False, "source_first": False})
        if patch is not None:
            candidate = merge_task(directory, candidate, patch, attachments)
    except Exception as exc:  # Validation failures leave the task untouched.
        record_error(result, exc)
        return error_reply(task_id, result, revision, stored)

    if advancing:
        # Keep the attempt ledger inside the submission snapshot so a rollback restores it with the result.
        (directory / "result/work").mkdir(parents=True, exist_ok=True)
        attempts = directory / "result" / WORK_ATTEMPTS
        if not attempts.is_file():
            write_json(attempts, {})
        progress = directory / "result" / WORK_PROGRESS
        if not progress.is_file():
            write_json(progress, {})
    configured = candidate != task
    new_attachments = {directory / name: data for name, data in attachments.items()
                       if not (directory / name).is_file()}
    try:
        with task_submission(directory, new_attachments) as path:
            for filename, data in new_attachments.items():
                write_json(filename, data)
            write_json(path, candidate)
            result = run_advance(directory, path, previous_result) if advancing else run_task(directory, path, action)
            if result["status"] != "failed":
                result_changed = saved.read_bytes() != previous
                new_revision = revision + int(configured or result_changed)
                answer = {**result, "task_id": task_id, "task_revision": new_revision,
                          "task_status": result["status"], "config_applied": configured,
                          "request_status": "applied" if configured else "observed"}
                if advancing and (work := review_work(directory, answer)) is not None:
                    note_work_attempt(directory, work, reset=configured or result_changed)
                    answer["review_work"] = review_work(directory, answer)
                if advancing:
                    apply_answer_progress(directory, answer, changed=configured)
                else:
                    answer["stage"] = pipeline_stage(answer)
                if new_revision != revision:
                    write_json(task_path, {**candidate, "task_revision": new_revision})
                record_request(directory, request_id, request, answer, log)
                commit_submission(directory)
                return answer
    except Exception as exc:
        record_error(result, exc)
    answer = failure_extra({**result, "artifacts": {}, "stage": "failed"}, task_id=task_id,
                           stored=stored, revision=revision)
    record_request(directory, request_id, request, answer, log)
    return answer


CODE_ALIASES = {
    "invalid_task": "invalid_config", "invalid_command": "invalid_config", "invalid_topology": "invalid_config",
    "invalid_manifest_source": "invalid_config", "invalid_holdout_followup": "invalid_config",
    "invalid_review_access": "invalid_config", "invalid_book_review": "invalid_config",
    "invalid_electrical_evidence": "invalid_config", "configuration_changed": "invalid_config",
    "discovery_changed": "invalid_config", "output_in_use": "invalid_config",
    "publication_required": "artifact_not_found", "preparation_failed": "source_invalid",
    "engine_error": "invalid_input_or_io", "publication_inconsistent": "audit_failed",
}


def failure_extra(result, *, task_id=None, stored=None, revision=None) -> dict:
    """Add the request-level envelope to a failed engine result so both layers answer alike."""
    if result.get("status") != "failed":
        return {"task_id": task_id, **result}
    diagnostic = result["diagnostics"][-1] if result["diagnostics"] else {}
    code = CODE_ALIASES.get(diagnostic.get("code", ""), diagnostic.get("code", "invalid_input_or_io"))
    return {"task_id": task_id, "request_status": "failed", "task_status": stored or "unknown",
            "config_applied": False, "task_revision": revision,
            "error": {"code": code, "message": diagnostic.get("message", ""),
                      "field": diagnostic.get("field"),
                      "retryable": code not in ("source_changed", "source_invalid")},
            **result}

def error_reply(task_id: str, result: dict, revision: int | None, stored: str | None) -> dict:
    """Report a rejected call: nothing was written and the task keeps its previous state."""
    diagnostic = result["diagnostics"][-1] if result["diagnostics"] else {}
    code = CODE_ALIASES.get(diagnostic.get("code", ""), diagnostic.get("code", "invalid_input_or_io"))
    return {"task_id": task_id, "request_status": "rejected", "task_status": stored, "config_applied": False,
            "task_revision": revision,
            "error": {"code": code, "message": diagnostic.get("message", ""),
                      "field": diagnostic.get("field"),
                      "retryable": code not in ("source_changed",)},
            **result}


def discover(source: str, reference_sources: dict[str, str] | None = None,
             label_pattern: str | None = None) -> TaskResult:
    return guarded("discover", discover_impl, source, reference_sources, label_pattern)


def discover_impl(source: str, reference_sources: dict[str, str] | None = None,
                  label_pattern: str | None = None) -> TaskResult:
    """Bind one drawing booklet and return its task_id with the page or layout inventory.

    source is a project-relative path (PDF, DXF, DWG or bitmap) outside runs/; reference_sources maps source IDs
    to independent drawings such as an access table. The reply carries task_id, the discovery inventory, page
    previews and a scope_template skeleton to fill in. The task is created with the whole-drawing review policy
    in whole_book at the source-first level (guided and source_first both true, the formal level); declare
    source_first false for guided review or both guided false and source_first false for compatibility review
    in the first config call. The level can only be strengthened afterwards. Call advance with the same task_id.
    """
    result = outcome("discover")
    try:
        original = registered_original(source)
        references = {}
        for name, path in (reference_sources or {}).items():
            if name in ("", "main", "drawing"):
                raise ValueError("Use distinct reference source IDs other than main and drawing.")
            references[name] = registered_original(path)
        if len({item["path"] for item in (original, *references.values())}) != len(references) + 1:
            raise ValueError("Register each original file just once.")
        directory = RUNS / uuid4().hex
        if RUNS.resolve() != RUNS:
            raise ValueError("The MCP runs directory must be inside this project.")
        directory.mkdir(parents=True)
        task = {"schema_version": TASK_VERSION, "source": original, "output_dir": "result", "task_revision": 0,
                "whole_book": {**DEFAULT_BOOK, "observation_first": True}}
        if references:
            task["reference_sources"] = references
        if label_pattern is not None:
            task["extraction"] = {"label_pattern": label_pattern}
        write_json(directory / "task.json", task)
    except (OSError, TypeError, ValueError) as exc:
        record_error(result, exc)
        return {"task_id": None, **result}
    with locked_directory(directory):
        result = run_action(directory, "discover")
        if result["status"] != "failed":
            write_json(directory / "discovery-result.json", result)
    revision = read(directory / "task.json").get("task_revision", 0)
    return {**failure_extra(result, task_id=directory.name, revision=revision),
            "task_revision": revision, "stage": pipeline_stage(result)}


discover.__doc__ = discover_impl.__doc__
mcp.tool()(discover)


@mcp.tool()
def extract(task_id: str, config: TaskConfig | dict[str, Any] | None = None,
            expected_task_revision: Annotated[int | None, Field(ge=0)] = None,
            request_id: Annotated[str | None, Field(max_length=120)] = None) -> TaskResult:
    """Submit scope, holdouts, extraction and review for one task_id and read the returned diagnostics.

    expected_task_revision is an optimistic lock (a mismatch is rejected with stale_revision before the engine
    runs) and request_id deduplicates retries: the same id returns the recorded answer with deduplicated=true.
    The config patch is validated before anything is written: a rejected call answers request_status=rejected with
    error.field naming the offending path and leaves the task untouched. A run that fails answers
    request_status=failed and keeps the previous durable result. task_revision advances once when the
    configuration or durable result changes.
    Fill the fields listed in next_action.fields and call again; repeat until status is needs_review, which means
    the whole-drawing draft, coverage and review queue are readable with read_artifact. Registering review.
    whole_book.pages does not block a draft, but finalize cannot publish without it. Use advance to run the
    deterministic checks automatically instead of driving extract by hand.
    """
    return submit(task_id, "extract", config, expected_task_revision=expected_task_revision,
                  request_id=request_id)


@mcp.tool()
def finalize(task_id: str, config: TaskConfig | dict[str, Any] | None = None,
             expected_task_revision: Annotated[int | None, Field(ge=0)] = None,
             request_id: Annotated[str | None, Field(max_length=120)] = None) -> TaskResult:
    """Apply evidence revisions, audit and publish under the whole-drawing review.

    Publishing requires the registered review: one review.whole_book.pages entry per page and layout, one census
    entry per wiring area, one access_checks entry per access area, and under guided review also page_checks and
    string_checks. Diagnostics name what is still missing; run extract again after changing the scope or drawing
    parameters. A rejected config and a failed run report request_status plus task_status and task_revision, as in
    extract. Prefer advance, which stops at the next judgment instead of publishing early.
    """
    return submit(task_id, "finalize", config, expected_task_revision=expected_task_revision,
                  request_id=request_id)


@mcp.tool()
def advance(task_id: str, config: TaskConfig | dict[str, Any] | None = None,
            expected_task_revision: Annotated[int | None, Field(ge=0)] = None,
            request_id: Annotated[str | None, Field(max_length=120)] = None) -> TaskResult:
    """Run deterministic work until the next source judgment or publication, and report that next step.

    This is the primary driver: it enables the whole-drawing review policy when the task lacks it, retries a
    stale draft, and publishes once the review passes. The reply repeats next_action (the fields to submit) and
    adds review_work, the single item to work on now. review_work.kind names the submission that clears it:
    pages registers review.whole_book.pages (and page_checks, string_checks follow the same pattern, each record
    carrying the revision from read_artifact(role="whole_book_review")); a string round also returns requests,
    the assignment mapping each request to the string_ids it covers and the images that costs; four images cap
    one call, not one string, so a string whose evidence needs more images stays scheduled with status
    evidence_pending and remaining_evidence until its areas are fetched, and every round returns fetchable work;
    census and
    access_checks clear the
    reconciliation gaps; resolve_route, resolve_inverter and resolve_mppt mark strings whose prerequisites are
    missing - guided_strings[].missing_prerequisites names the missing types (route/inverter/mppt) even when
    source-first hides the pending conclusion - their items carry needs and the exact fields to submit, and
    submitting string_checks for them
    cannot succeed; resolve_difference re-reads a string whose submitted check disagreed; blocked reports a
    recorded whole_book.blocker, or no_new_evidence when a string has fetched every referenced area and still
    cannot submit. Reviewable strings come first and prerequisites follow, so a row that already carries a
    recorded decision is settled by its review. Every reply names its pipeline stage and task_revision,
    and each work item answers why (reason_code, why), what to judge (kind, items), where to look (requests), how
    to submit (submission.config_field), when it is done (completion) and how to recover (recovery). work_id names
    the logical work object; revision binds everything a cached decision depends on - the item revisions, the
    requests, the original digests, the draft identity and the task revision - so a changed input always changes
    it. A rejected config reports request_status=rejected with error.field and leaves the task untouched. Keep
    calling advance with the same task_id.
    """
    return submit(task_id, "advance", config, expected_task_revision=expected_task_revision,
                  request_id=request_id)


def task_results(directory: Path) -> tuple[dict, dict]:
    discovery = read(directory / "discovery-result.json")
    return read(directory / "result" / "result.json"), discovery


def indexed_artifact(directory: Path, role: str) -> Path:
    root = directory / "result"
    current = root / "work/current.json"
    if role in ("topology", "report") and current.is_file():
        root, publication = publication_receipt(root, read(current)["publication_id"])
        index = publication["artifacts"]
    else:
        latest, discovery = task_results(directory)
        index = discovery["artifacts"] | latest["artifacts"]
    if role not in index:
        available = ", ".join(sorted(index))
        fault("artifact_not_found", f"Artifact {role!r} is unavailable. Available roles in this task: {available}.",
              field="role", retryable=False)
    path = (root / index[role]["path"]).resolve()
    if not path.is_file():
        fault("artifact_not_found",
              f"Artifact {role!r} is indexed at {path} but the file is gone; the task no longer holds what its "
              f"index promises. Re-run the step that produced it or start a fresh task.",
              field="role", retryable=False)
    if not path.is_relative_to(root) or source_info(path)["sha256"] != index[role]["sha256"]:
        fault("artifact_not_found", f"Artifact {role!r} no longer matches the current task index: {path}",
              field="role", retryable=False)
    return path


WORK_ATTEMPTS = "work/work-attempts.json"
WORK_PROGRESS = "work/progress.json"


def work_attempts(directory: Path) -> dict:
    path = directory / "result" / WORK_ATTEMPTS
    return read(path) if path.is_file() else {}


def apply_answer_progress(directory: Path, answer: dict, *, changed: bool | None = None) -> None:
    """Apply stop signals from the progress ledger. Only advance records a new attempt."""
    path = directory / "result" / WORK_PROGRESS
    saved = read(path) if path.is_file() else {}
    work = answer.get("review_work") or {}
    if work.get("kind") == "blocked":
        answer["next_action"] = None
    signature = {key: work.get(key) for key in ("work_id", "kind", "reason_code", "requests", "items",
                                               "remaining", "evidence_pending", "section", "fields")}
    fingerprint = digest({"status": answer.get("status"), "next_action": answer.get("next_action"),
                          "work": signature})
    count = saved["count"] if saved.get("fingerprint") == fingerprint else 0
    revision = answer.get("task_revision")
    if changed is not None:
        count = 1 if changed else count + 1
        write_json(path, {"fingerprint": fingerprint, "count": count, "task_revision": revision})
    elif saved.get("task_revision", revision) != revision:
        count = 0
    answer["stage"] = pipeline_stage(answer)
    if count >= NO_PROGRESS_LIMIT and (action := answer.get("next_action")) is not None:
        message = ("The same next action was returned twice without a submission. Submit the listed fields "
                   "or record a located blocker; the MCP will not advance by repeating this call.")
        answer["diagnostics"].append({"code": "no_progress", "field": None, "fields": action.get("fields", []),
                                      "guide": "fields", "message": message})
        answer.update(next_action=None, stage="blocked")
        if work:
            answer["review_work"] = {**work, "kind": "blocked", "reason_code": "no_progress",
                                     "why": message, "bounded": True}


def note_work_attempt(directory: Path, work: dict, *, reset: bool) -> None:
    """Count repeated advances that returned the same work item without new evidence or a submission."""
    if work.get("kind") == "blocked":
        return
    attempts = work_attempts(directory)
    key, revision = work["work_id"], work["work_revision"]
    saved = attempts.get(key)
    count = 1 if reset or not saved or saved.get("revision") != revision else saved.get("count", 0) + 1
    write_json(directory / "result" / WORK_ATTEMPTS,
               {key: {"revision": revision, "count": min(count, NO_PROGRESS_LIMIT + 1)}})


def review_work(directory: Path, result: dict):
    report = (read(indexed_artifact(directory, "whole_book_review"))
              if "whole_book_review" in result["artifacts"] else {})
    return next_review_work(result, report, evidence_seen(directory), work_attempts(directory))


def cad_proposal_summary(proposal: dict) -> dict:
    return {key: proposal[key] for key in ("source_line_handle", "string_id")}


def evidence_context(directory: Path) -> Evidence:
    latest, discovery = task_results(directory)
    return Evidence({key: {"file": value["path"], "sha256": value["sha256"]}
                     for key, value in (discovery["sources"] | latest["sources"]).items()}, directory)


def original_source(evidence: Evidence, source_id: str, *formats: str) -> Path:
    if source_id not in evidence.sources:
        fault("invalid_config", f"Unknown source_id {source_id!r}. Use a registered source from the task result.",
              field="source_id")
    source = evidence.sources[source_id]
    path = Path(source["file"])
    if formats and path.suffix.lower() not in formats:
        raise ValueError(f"Choose an original source in one of these formats: {', '.join(formats)}.")
    if source_info(path) != source:
        raise ValueError(f"Original source {source_id!r} has changed. Start a new task with discover.")
    return path


EVIDENCE_LEDGER = "work/evidence-seen.json"


def draft_identity(directory: Path) -> str:
    """Identity of the draft the fetched evidence belongs to; a re-extract invalidates the ledger."""
    review = directory / "result" / "work" / "whole-book-review.json"
    return read(review).get("draft_sha256", "") if review.is_file() else ""


def evidence_seen(directory: Path) -> set[str]:
    """Evidence areas already fetched for the current draft, keyed like the planner keys them."""
    path = directory / "result" / EVIDENCE_LEDGER
    if not path.is_file():
        return set()
    ledger = read(path)
    return set(ledger.get("areas", ())) if ledger.get("draft") == draft_identity(directory) else set()


def record_evidence(directory: Path, keys) -> None:
    """Remember which original areas a caller has fetched for the current draft."""
    keys = {key for key in keys if key}
    if not keys:
        return
    path = directory / "result" / EVIDENCE_LEDGER
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {"draft": draft_identity(directory), "areas": sorted(evidence_seen(directory) | keys)})


def request_evidence_keys(request) -> list[str]:
    """Areas one evidence request reads, derived from the request itself."""
    source = getattr(request, "source_id", "main") or "main"
    keys = []
    if isinstance(request, PdfCropRequest):
        keys = [area_key(source, page=crop.page, bbox=crop.bbox) for crop in request.crops]
    elif isinstance(request, BitmapRequest):
        keys = [area_key(source, bbox=request.bbox)]
    elif isinstance(request, CadViewRequest):
        keys = [area_key(source, layout=request.layout, bbox=request.bbox)]
    elif isinstance(request, OverlayRequest):
        keys = [area_key(source, page=request.page)]
    return keys




def next_request(request, **changes):
    """Build the follow-up request that continues a page; every paging reply carries one."""
    payload = request.model_dump(exclude_none=True)
    payload.update(changes)
    return payload


def table_id(source_id: str, ref: dict) -> str:
    """Stable handle for one access table: the source plus the geometry that identifies it."""
    return f"{source_id}:{digest(ref)[:16]}"


def paging_reply(request, page, items=None, **extra):
    """Assemble a page reply: the items under data, the cursor and, whenever more remains, a callable next request."""
    cursor = page.get("next_offset")
    reply = {**extra, "total": page["total"], "offset": page.get("offset", 0), "next_offset": cursor}
    reply[items or "data"] = page.get("data") or []
    if cursor is not None:
        reply["next_request"] = next_request(request, offset=cursor)
    if "entry_section" in page:
        reply["message"] = page["message"]
        reply["entry_index"] = page["entry_index"]
        reply["keys"] = page["keys"]
        reply["next_request"] = next_request(request, offset=page["entry_index"], limit=1,
                                             select_fields=page["keys"] and page["keys"][:1])
        reply["next_request"]["note"] = "Add the fields you need to select_fields from keys."
    return reply

def select_data(data: Any, section: list[str | int], where: dict | None, offset: int, limit: int,
                select_fields: list[str] | None = None) -> dict:
    path = []
    for key in section:
        try:
            data = data[key]
        except (KeyError, IndexError, TypeError):
            fault("invalid_section",
                  f"Section {chr(46).join(str(part) for part in section)} is not part of this document.",
                  field=chr(46).join(str(part) for part in [*path, key]))
        path.append(key)
    if where and not isinstance(data, list):
        raise ValueError("Filter a list section such as regions, rows, strings or unresolved.")
    if isinstance(data, list):
        entries = list(enumerate(data))
        if where:
            entries = [(index, value) for index, value in entries if isinstance(value, dict)
                       and all(key in value and value[key] == expected for key, expected in where.items())]
        if select_fields:
            if any(not isinstance(value, dict) for _, value in entries):
                raise ValueError("select_fields requires object entries.")
            entries = [(index, {key: value[key] for key in select_fields if key in value})
                       for index, value in entries]
        items = []
        remaining = JSON_BYTES
        for index, item in entries[offset:offset + limit]:
            size = len(json.dumps(item, ensure_ascii=False).encode())
            if size > remaining:
                if not items:
                    return {"total": len(entries), "message": "Select a field within this entry using section.",
                            "entry_section": [*section, index], "entry_index": index,
                            "keys": list(item) if isinstance(item, dict) else None}
                break
            items.append(item)
            remaining -= size
        end = offset + len(items)
        return {"data": items, "total": len(entries), "offset": offset,
                "next_offset": end if end < len(entries) else None}
    if select_fields:
        if not isinstance(data, dict):
            raise ValueError("select_fields requires an object or list of objects.")
        data = {key: data[key] for key in select_fields if key in data}
    if isinstance(data, dict) and len(json.dumps(data, ensure_ascii=False).encode()) > JSON_BYTES:
        end = offset + limit
        return {"message": "Select a section to read its details.",
                "sections": [{"name": key, "count": len(value)} if isinstance(value, (list, dict)) else {"name": key}
                             for key, value in list(data.items())[offset:end]],
                "next_offset": end if end < len(data) else None}
    return {"data": data}


def preflight_view(data, section, *, hide_raster_matches=False):
    """Project old section paths and keep the default read small."""
    locations = ("region_id", "page", "layout", "bounds_pt", "bounds")
    regions = data.get("regions", [])
    if hide_raster_matches:
        for region in regions:
            if "raster_wiring" in region:
                wiring = region["raster_wiring"]
                wiring["rows"] = [{key: row[key] for key in ("label_ref", "source_ref") if key in row}
                                  for row in wiring["rows"]]
    if not section:
        keys = (*locations, "modules", "routes", "labels", "holdout_status", "unassigned")
        summaries = []
        for region in regions:
            summary = {key: region[key] for key in keys if key in region}
            if stages := region.get("calibration_stages"):
                summary["calibration_stages"] = {**stages, "linework": {
                    key: value for key, value in stages["linework"].items() if key != "examples"}}
            if "calibration_comparison" in region:
                summary["calibration_comparison"] = region["calibration_comparison"]
            if "raster_wiring" in region:
                rows = region["raster_wiring"]["rows"]
                summary["raster_rows"] = rows if hide_raster_matches else [
                    {"label_text": row.get("label_text"), "status": row["status"],
                     "observed_module_count": len(row["observed_module_ids"]),
                     "mppt": (row.get("mppt_reading") or {}).get("mppt")}
                    for row in rows
                ]
            summaries.append(summary)
        return {**{key: value for key, value in data.items() if not isinstance(value, (list, dict))},
                "sections": [key for key, value in data.items() if isinstance(value, (list, dict))],
                "regions": summaries}
    if section[0] == "uncovered_access_blocks" and section[0] not in data and "access_blocks" in data:
        return {**data, section[0]: [block["source_ref"] for block in data["access_blocks"]
                                    if block["holdout_status"] == "required"]}
    if section[0] == "holdout_requirements" and section[0] not in data and "declared_access_blocks" in data:
        return {**data, section[0]: {"regions": [{key: region[key] for key in locations if key in region}
                                               for region in regions],
                                    "declared_access_blocks": data["declared_access_blocks"]}}
    if len(section) >= 3 and section[0] == "regions" and isinstance(section[1], int) and section[2] == "label_candidates":
        region = regions[section[1]]
        if "label_candidates" not in region:
            region["label_candidates"] = [label["source_ref"] for label in region["label_readings"]]
    return data


def read_artifact(role: str, task_id: str | None = None, section: list[str | int] | None = None,
                  where: dict[str, Any] | None = None, offset: Annotated[int, Field(ge=0)] = 0,
                  limit: Annotated[int, Field(ge=1, le=300)] = 20,
                  publication_id: str | None = None, select_fields: list[str] | None = None,
                  brief: bool = False) -> ArtifactResult:
    return guarded("audit" if role == "audit" else None, read_artifact_impl, role, task_id, section, where,
                   offset, limit, publication_id, select_fields, brief)


def read_artifact_impl(role: str, task_id: str | None = None, section: list[str | int] | None = None,
                       where: dict[str, Any] | None = None, offset: Annotated[int, Field(ge=0)] = 0,
                       limit: Annotated[int, Field(ge=1, le=300)] = 20,
                       publication_id: str | None = None, select_fields: list[str] | None = None,
                       brief: bool = False) -> ArtifactResult:
    """Read a reference guide or one saved task artifact. Returns JSON, or the guide lines with numbering.""

    Guide roles name the domain judgment a stage cannot carry: calibration (linework encodings, how to calibrate),
    review_rules (conflicts, holdouts, evidence), manifest_rules (manifest semantics), fields (task contract),
    workflow (stage fields and examples), skill (overview) and io_schema. Read the one a diagnostic names. Task
    roles: result,
    audit, task_config, review_work, discovery, preflight_report, draft_topology, draft_manifest, whole_book_review,
    whole_book_strings, review_queue, coverage, topology, report, validation, manifest, string_review and
    route_candidates and cable_proposals (candidate handles for view_evidence(kind='cad_proposal')).
    Pass publication_id with role='audit' to recompute a published result independently;
    brief=true trims that reply to status and gates. section is a path such as ["regions", 0, "label_readings"];
    where filters list rows, select_fields keeps only named keys, and offset/limit page long lists.
    """
    section = section or []
    if (role == "audit") != (publication_id is not None):
        fault("invalid_config", "Use publication_id with role='audit'.", field="publication_id")
    if role in GUIDES:
        path = SKILL / GUIDES[role]
        data = read(path) if path.suffix == ".json" else [
            f"{number}: {line}" for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)]
        return select_data(data, section, where, offset, limit, select_fields)
    if task_id is None:
        fault("invalid_config", "Provide task_id for a run artifact.", field="task_id")
    directory = task_directory(task_id)
    with locked_task(directory):
        if role == "audit":
            data = run_action(directory, "audit", publication_id)
            if brief and not section:
                data = {**data, "audit": {key: value for key, value in data.get("audit", {}).items()
                                           if key in ("status", "recomputed_status", "source_sha256", "gates")}}
        elif role in ("result", "review_work"):
            result, _ = task_results(directory)
            result["task_revision"] = read(directory / "task.json").get("task_revision", 0)
            result["review_work"] = review_work(directory, result)
            apply_answer_progress(directory, result)
            work = result.pop("review_work")
            data = result if role == "result" else work
        elif role == "task_config":
            data = read(directory / "task.json")
            for section_name, key in (("extraction", "manifest"), ("review", "glyph_map")):
                if key in data.get(section_name, {}):
                    data[section_name][key] = read(directory / data[section_name][key])
        else:
            book = read(directory / "task.json").get("whole_book", {})
            source_first = book.get("source_first")
            if source_first and role in ("draft_topology", "draft_manifest", "candidate_manifest"):
                raise ValueError("Use original drawing evidence for source-first review. Draft member assignments are withheld.")
            path = indexed_artifact(directory, role)
            if path.suffix != ".json":
                raise ValueError("Use view_evidence for image artifacts.")
            data = read(path)
            original_observations_pending = False
            if source_first and observation_first_enabled(book):
                if role == "whole_book_review" and (pending := pending_observations(data)):
                    for key in ("census_gaps", "unregistered_access_blocks", "count_conflicts", "mppt", "connection_gaps",
                                "scanned_partial_strings", "unverified_strings"):
                        data.pop(key, None)
                    data["issues"] = [f"Submit original observations for the remaining {len(pending)} strings."]
                if role in ("preflight_report", "review_queue"):
                    latest, _ = task_results(directory)
                    original_observations_pending = "whole_book_review" in latest["artifacts"] and bool(
                        pending_observations(read(indexed_artifact(directory, "whole_book_review"))))
                if role == "review_queue" and original_observations_pending:
                    fault("evidence_missing", "Submit the original observations before reading draft differences.",
                          field="review.whole_book.string_checks")
            if role == "preflight_report":
                data = preflight_view(data, section, hide_raster_matches=original_observations_pending)
                if source_first:
                    for region in data.get("regions", []):
                        for row in region.get("raster_wiring", {}).get("rows", []):
                            row.pop("observed_module_ids", None)
            if source_first and role == "whole_book_strings":
                keep = (("string_id", "region_id", "label_ref", "route_ref")
                        if observation_first_enabled(book) else None)
                data = [{key: value for key, value in row.items()
                         if (key in keep if keep is not None else key not in ("ordered_module_ids", "connection"))}
                        for row in data]
            if source_first and role == "cable_proposals":
                data["proposals"] = [cad_proposal_summary(row) for row in data["proposals"]]
            if role == "report" and section[:2] in (["audit", "summary"], ["audit", "electrical_summary"],
                                                     ["validation", "electrical_summary"]):
                part, key = section[:2]
                if key not in data[part]:
                    original = data["validation"] if key == "summary" else data["coverage"]
                    data[part][key] = original[key]
        return select_data(data, section, where, offset, limit, select_fields)


read_artifact.__doc__ = read_artifact_impl.__doc__
mcp.tool()(read_artifact)


class ImageRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["image"]
    roles: list[str] = Field(min_length=1, max_length=MAX_IMAGES)


class BitmapRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["bitmap"]
    source_id: str = "main"
    bbox: list[int] | None = None


class PdfBox(BaseModel):
    model_config = ConfigDict(extra="forbid")

    page: int
    bbox: list[float] | None = None
    scale: float = Field(default=4, gt=0)


class PdfCropRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pdf_crops"]
    source_id: str = "main"
    crops: list[PdfBox] = Field(default_factory=list, max_length=MAX_IMAGES)
    offset: int = Field(default=0, ge=0)


class PdfGeometryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pdf_geometry"]
    source_id: str = "main"
    boxes: list[dict[str, Any]] = Field(min_length=1)


class PdfObjectsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pdf_objects"]
    source_id: str = "main"
    page: int = Field(ge=1)
    bbox: list[float] | None = None
    objects: Literal["words", "paths"]
    seqnos: list[int] = Field(default_factory=list)
    include_items: bool = False
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class PdfGridRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pdf_table_grid"]
    source_id: str = "main"
    blocks: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_IMAGES)


class PdfRowsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pdf_table_rows"]
    source_id: str = "main"
    rows: list[dict[str, Any]] = Field(min_length=1)
    grid_id: str | None = None


class PdfNativeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["pdf_native_access"]
    table_id: str | None = Field(default=None, description="Read one table's rows; omit for the table list.")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=100)
    select_fields: list[str] | None = None


class CadViewRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["cad_view"]
    source_id: str | None = None
    layout: str
    bbox: list[float] | None = None
    handles: list[str] = Field(default_factory=list, max_length=20)
    layers: list[str] = Field(default_factory=list)


class CadProposalRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["cad_proposal"]
    handle: str


class CadEntitiesRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["cad_entities"]
    source_id: str | None = None
    layout: str
    types: list[str] = Field(min_length=1)
    layers: list[str] = Field(default_factory=list)
    text_pattern: str | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class CadAccessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["cad_access"]
    source_id: str | None = None
    layout: str
    table_layer: str
    text_layer: list[str] = Field(default_factory=list)
    line_tolerance: float = Field(default=0.05, gt=0, allow_inf_nan=False)
    table_id: str | None = Field(default=None, description="Read one table's rows; omit for the table list.")
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=100)
    select_fields: list[str] | None = None


class OverlayRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["draft_overlay"]
    page: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)


class PathRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["path"]
    string_id: str
    module_ids: list[str] = Field(default_factory=list)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)
    select_fields: list[str] | None = None


EvidenceRequest = Annotated[
    ImageRequest | BitmapRequest | PdfCropRequest | PdfGeometryRequest | PdfGridRequest |
    PdfRowsRequest | PdfNativeRequest | PdfObjectsRequest | CadViewRequest | CadEntitiesRequest |
    CadAccessRequest | CadProposalRequest | OverlayRequest | PathRequest,
    Field(discriminator="kind"),
]

EVIDENCE_ADAPTER = TypeAdapter(EvidenceRequest)


def as_evidence_request(value, field="request"):
    """Validate one evidence request here so a mistyped key reports its own path, not a bare field name."""
    if isinstance(value, (ImageRequest, BitmapRequest, PdfBox, PdfCropRequest, PdfGeometryRequest,
                          PdfObjectsRequest, PdfGridRequest, PdfRowsRequest, PdfNativeRequest, CadViewRequest,
                          CadProposalRequest, CadEntitiesRequest, CadAccessRequest, OverlayRequest, PathRequest)):
        return value
    try:
        return EVIDENCE_ADAPTER.validate_python(value)
    except ValidationError as exc:
        issue = exc.errors()[0]
        path = ".".join(str(part) for part in (field, *issue["loc"]))
        fault("invalid_config", issue["msg"], field=path)


def tool_content(metadata: dict, images: tuple[ImageContent, ...] | list[ImageContent] = ()) -> CallToolResult:
    """Return one evidence payload: the structured metadata plus its image blocks, indexed as EvidenceResult."""
    payload = {**metadata, "images": [{"index": index, "media_type": image.mimeType}
                                     for index, image in enumerate(images)]}
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False)
    return CallToolResult(content=[TextContent(type="text", text=text), *images], structuredContent=payload)


def image_content(image) -> ImageContent:
    output = BytesIO()
    image.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
    image.save(output, format="PNG")
    return ImageContent(type="image", data=b64encode(output.getvalue()).decode("ascii"), mimeType="image/png")


def file_image(path: Path) -> ImageContent:
    from PIL import Image

    with Image.open(path) as image:
        return image_content(image)


def bounded_pdf_boxes(source: Path, items: list[dict]) -> list[dict]:
    import pymupdf

    boxes = []
    with pymupdf.open(source) as doc:
        for item in items:
            page = item["page"]
            if not 1 <= page <= len(doc):
                raise ValueError(f"Original PDF page must be in 1..{len(doc)}.")
            box = item["bbox"] if item.get("bbox") is not None else list(doc[page - 1].rect)
            rect = pdf_rect(doc, page, box)
            boxes.append({**item, "bbox": list(rect),
                          "scale": min(item.get("scale", 4), (IMAGE_SIDE - 2) / max(rect.width, rect.height))})
    return boxes


def show_pdf_crops(directory: Path, evidence: Evidence, request: PdfCropRequest) -> CallToolResult:
    source = original_source(evidence, request.source_id, ".pdf")
    if request.crops:
        crops = [crop.model_dump(exclude_none=True) for crop in request.crops]
        total, offset = len(crops), 0
    else:
        book = read(directory / "task.json").get("whole_book", {})
        if book.get("source_first") and book.get("observation_first") and pending_observations(
                read(indexed_artifact(directory, "whole_book_review"))):
            fault("evidence_missing", "Use the work item's original crop requests before reconciliation.",
                  field="request.pdf_crops.crops")
        queue = read(indexed_artifact(directory, "review_queue"))
        batches = queue["pdf_crop_batches"].get(request.source_id, [])
        total, offset = len(batches), request.offset
        crops = batches[offset:offset + MAX_IMAGES]
    crops = bounded_pdf_boxes(source, crops)
    with TemporaryDirectory(dir=directory) as tmp:
        result = pdf_crops(source, crops, Path(tmp))
        images = [file_image(Path(item.pop("image"))) for item in result["crops"]]
    end = offset + len(crops)
    return tool_content({**evidence.output(result), "total": total,
                         "next_offset": end if end < total else None}, images)


def show_pdf_grid(directory: Path, evidence: Evidence, request: PdfGridRequest) -> CallToolResult:
    source = original_source(evidence, request.source_id, ".pdf")
    blocks = bounded_pdf_boxes(source, request.blocks)
    with TemporaryDirectory(dir=directory) as tmp:
        grid = grid_candidates(source, blocks, Path(tmp), pdf_rect)
        images = [file_image(Path(block.pop("preview"))) for block in grid["blocks"]]
    stored = directory / attachment_name("grid", grid)
    if not stored.is_file():
        write_json(stored, grid)
    grid_id = stored.stem.removeprefix("grid-")
    return tool_content({"grid_id": grid_id, **evidence.output(grid)}, images)


def pdf_objects(evidence: Evidence, request: PdfObjectsRequest) -> CallToolResult:
    import pymupdf

    source = original_source(evidence, request.source_id, ".pdf")
    with pymupdf.open(source) as document:
        if request.page > len(document):
            raise ValueError(f"Original PDF page must be in 1..{len(document)}.")
        frame = pdf_rect(document, request.page, request.bbox) if request.bbox is not None else None
        page = pdf_page(document[request.page - 1], detailed=True)
    refs = {"source_id": request.source_id, "page": request.page, "coordinate_frame": "pdf_display_pt"}
    selected = set(request.seqnos)
    if selected and request.objects != "paths":
        raise ValueError("Filter by seqnos when reading PDF paths.")
    objects = []
    for record in page[request.objects]:
        bounds = record["bbox_pt"]
        if frame is not None and (bounds[2] < frame.x0 or bounds[0] > frame.x1
                                  or bounds[3] < frame.y0 or bounds[1] > frame.y1):
            continue
        if selected and record["seqno"] not in selected:
            continue
        locator = dict(refs)
        if "seqno" in record:
            locator["seqnos"] = [record["seqno"]]
        if ordered_box(bounds) and pymupdf.Rect(page["display_bbox_pt"]).contains(pymupdf.Rect(bounds)):
            locator["bbox"] = bounds
        if "items" in record and not request.include_items:
            record = {key: value for key, value in record.items() if key != "items"}
        objects.append({**record, "source_ref": locator})
    page = select_data(objects, [], None, request.offset, request.limit)
    return tool_content({**refs, **paging_reply(request, page)})


def pdf_rows(directory: Path, evidence: Evidence, request: PdfRowsRequest) -> CallToolResult:
    source = original_source(evidence, request.source_id, ".pdf")
    rows = request.rows
    if request.grid_id is not None:
        if not re.fullmatch(r"[a-f0-9]{64}", request.grid_id):
            raise ValueError("Use the grid_id returned by pdf_table_grid.")
        grid = read(directory / f"grid-{request.grid_id}.json")
        if digest(grid) != request.grid_id:
            raise ValueError("The saved table grid has changed. Read the table again.")
        rows = locate_grid_rows(source, grid, rows)
    return tool_content({"access": evidence.output(pdf_access(source, rows)["reviewed_access"], key="access")})


def show_cad(evidence: Evidence, request: CadViewRequest) -> CallToolResult:
    from ezdxf import recover
    from ezdxf.addons.drawing import Frontend, RenderContext
    from ezdxf.addons.drawing.matplotlib import MatplotlibBackend
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure

    source_id = request.source_id or evidence.default
    drawing = original_source(evidence, source_id, ".dxf")
    doc, _ = recover.readfile(drawing)
    layout = doc.layout(request.layout)
    by_handle = {entity.dxf.handle: entity for entity in layout}
    missing = set(request.handles) - by_handle.keys()
    if missing:
        raise ValueError(f"These handles are absent from layout {request.layout}: {', '.join(sorted(missing))}")
    if request.bbox is not None and not ordered_box(request.bbox):
        raise ValueError("CAD evidence requires ordered WCS bounds.")
    fig = Figure(figsize=(12, 8), dpi=150)
    FigureCanvasAgg(fig)
    axes = fig.add_axes((0, 0, 1, 1))
    selected = set(request.layers)
    filter_layer = (lambda entity: entity.dxf.layer in selected) if selected else None
    Frontend(RenderContext(doc), MatplotlibBackend(axes)).draw_layout(layout, filter_func=filter_layer)
    if request.bbox is not None:
        xmin, ymin, xmax, ymax = request.bbox
        axes.set_adjustable("box")
        axes.set_xlim(xmin, xmax)
        axes.set_ylim(ymin, ymax)
    extent = [axes.get_xlim()[0], axes.get_ylim()[0], axes.get_xlim()[1], axes.get_ylim()[1]]
    png = BytesIO()
    fig.savefig(png, format="png")
    ref = {"source_id": source_id, "layout": request.layout, "coordinate_frame": "drawing_xy", "bbox": extent}
    entities = [{"source_ref": {"source_id": source_id, "layout": request.layout, "entity_handles": [handle]},
                 **cad_entity(by_handle[handle])} for handle in request.handles]
    return tool_content({"source_ref": ref, "entities": entities},
                        [ImageContent(type="image", data=b64encode(png.getvalue()).decode("ascii"),
                                      mimeType="image/png")])


def show_draft_overlay(directory: Path, evidence: Evidence, request: OverlayRequest) -> CallToolResult:
    drawing = original_source(evidence, evidence.default, ".pdf", ".dxf")
    manifest = read(indexed_artifact(directory, "draft_manifest"))
    if manifest["source"].get("sha256") != source_info(drawing)["sha256"]:
        raise ValueError("Draft and original drawing have different source identities.")
    with TemporaryDirectory(dir=directory) as tmp:
        output = Path(tmp) / "overlay"
        if drawing.suffix.lower() == ".pdf":
            from render_pdf_source_overlay import render

            if request.page is None:
                raise ValueError("Select a PDF draft overlay page.")
            regions = [region for region in manifest["source"].get("regions", []) if region.get("page") == request.page]
            if not regions:
                raise ValueError("The draft has no vector extraction region on this PDF page.")
            paths = render(drawing, manifest, [request.page], output, IMAGE_SIDE - 2)
            refs = [{"source_id": evidence.default, "page": request.page, "coordinate_frame": "pdf_display_pt",
                     "bbox": region["bounds_pt"], "region_id": region["region_id"]} for region in regions]
        else:
            from render_dxf_source_overlay import manifest_bounds, render

            if request.page is not None:
                raise ValueError("Page applies to PDF draft overlays.")
            paths = [render(drawing, manifest, output, IMAGE_SIDE - 2)]
            refs = [{"source_id": evidence.default, "coordinate_frame": "drawing_xy",
                     "bbox": manifest_bounds(manifest)}]
        end = request.offset + MAX_IMAGES
        images = [file_image(path) for path in paths[request.offset:end]]
        return tool_content({"overlays": refs[request.offset:end], "total": len(paths),
                             "next_offset": end if end < len(paths) else None}, images)


def view_evidence(task_id: str, request: dict[str, Any] | EvidenceRequest) -> EvidenceResult:
    return guarded(None, lambda: view_evidence_impl(task_id, as_evidence_request(request)))


def view_evidence_impl(task_id: str, request: EvidenceRequest) -> EvidenceResult:
    """Return original-drawing evidence for one task: images plus the locators to cite as source_ref.

    request.kind selects the view: image (glyph atlas or page previews by roles), pdf_crops (page or bbox crops),
    pdf_geometry (stroke paths and sections), pdf_objects (words or paths), pdf_table_grid / pdf_table_rows
    (ruled access tables), pdf_native_access (configured native access tables), bitmap (image_px crop), cad_view
    (layout render with optional handles/layers/bbox), cad_proposal (unmatched cable proposals), cad_entities,
    cad_access, draft_overlay (draft lines over the original) and path (crossing counts along a route). Readings
    come back as pdf_display_pt page bboxes, image_px boxes or CAD layouts with entity_handles; cite those exact
    values in holdouts, review.access, whole_book pages, page_checks and string_checks.
    """
    directory = task_directory(task_id)
    with locked_task(directory):
        evidence = evidence_context(directory)
        result = view_task_evidence(directory, evidence, request)
        record_evidence(directory, request_evidence_keys(request))
        views = [item for item in result.content if isinstance(item, ImageContent)]
        return tool_content({**result.structuredContent,
                             "evidence_records": evidence_records(evidence, request.kind, result.structuredContent)}, views)


def evidence_records(evidence: Evidence, kind: str, payload: dict) -> list[dict]:
    """Bind displayed areas to the registered original. Detailed row and object refs stay in data."""
    refs = [payload.get("source_ref"), *payload.get("overlays", [])]
    for name in ("crops", "blocks", "access"):
        refs.extend(item.get("source_ref") for item in payload.get(name, []))
    if not any(refs) and ("page" in payload or "layout" in payload):
        refs.append({key: payload[key] for key in ("source_id", "page", "layout", "bbox", "coordinate_frame")
                     if key in payload})
    relation = {key: payload[key] for key in ("string_id", "module_id", "module_ids", "handle")
                if payload.get(key) is not None}
    if proposal := payload.get("proposal"):
        if isinstance(proposal, dict) and proposal.get("string_id"):
            relation.setdefault("string_id", proposal["string_id"])
    uniq = {digest(ref): ref for ref in refs if ref}
    return [evidence_record(evidence.output(ref, key="source_ref"), kind=kind,
                            source_sha256=evidence.sources[evidence.source_id(ref)]["sha256"],
                            relation=relation or None) for ref in uniq.values()]


def view_task_evidence(directory: Path, evidence: Evidence, request: EvidenceRequest) -> CallToolResult:
    if isinstance(request, (OverlayRequest, PathRequest)) and read(
            directory / "task.json").get("whole_book", {}).get("source_first"):
        raise ValueError("Use original drawing evidence for source-first review. Draft member assignments are withheld.")
    if isinstance(request, ImageRequest):
        images = []
        for role in request.roles:
            path = indexed_artifact(directory, role)
            if path.suffix != ".png":
                raise ValueError(f"{role!r} is not an indexed evidence PNG.")
            images.append(file_image(path))
        return tool_content({"roles": request.roles}, images)
    if isinstance(request, BitmapRequest):
        from PIL import Image

        source = original_source(evidence, request.source_id, *(DRAWINGS - {".pdf", ".dwg", ".dxf"}))
        with Image.open(source) as image:
            bbox = request.bbox or [0, 0, *image.size]
            if not ordered_box(bbox) or not (0 <= bbox[0] < bbox[2] <= image.width
                                             and 0 <= bbox[1] < bbox[3] <= image.height):
                raise ValueError("Pixel box must be within the original bitmap.")
            crop = image.crop(bbox)
            original_size = list(crop.size)
            block = image_content(crop)
        return tool_content({"source_ref": {"source_id": request.source_id, "bbox": bbox,
                                            "coordinate_frame": "image_px"},
                             "image_size_px": original_size, "display_size_px": list(crop.size)}, [block])
    if isinstance(request, PdfCropRequest):
        return show_pdf_crops(directory, evidence, request)
    if isinstance(request, PdfGridRequest):
        return show_pdf_grid(directory, evidence, request)
    if isinstance(request, PdfRowsRequest):
        return pdf_rows(directory, evidence, request)
    if isinstance(request, PdfGeometryRequest):
        source = original_source(evidence, request.source_id, ".pdf")
        payload = pdf_geometry_signatures(source, request.boxes, pdf_rect, calibration=True)
        return tool_content(evidence.output(payload))
    if isinstance(request, PdfObjectsRequest):
        return pdf_objects(evidence, request)
    if isinstance(request, PdfNativeRequest):
        source = original_source(evidence, "main", ".pdf")
        calibration = review_calibration(source, directory / "task.json", tables_only=True)
        for spec in pdf_access_specs(calibration):
            if "source" in spec:
                original_source(evidence, evidence.ids[spec["source"]], ".pdf")
        tables = read_access_tables(source, calibration, tables_only=True)
        keys = [table_id("main", table.get("source_ref") or {"page": table.get("page")}) for table in tables]
        known = dict(zip(keys, tables, strict=True))
        if request.table_id is None:
            summaries = [{"table_id": key, "source_ref": table.get("source_ref"), "page": table.get("page"),
                          "row_count": len(table.get("rows", ())),
                          "inverter_count": len(table.get("inverters", ()))}
                         for key, table in known.items()]
            page = select_data(summaries, [], None, request.offset, request.limit, request.select_fields)
            payload = {"table_ids": keys, **paging_reply(request, page)}
        else:
            if request.table_id not in known:
                raise ValueError(f"Unknown table_id {request.table_id!r}. Read the table list first: "
                                 f"{chr(44).join(keys)}.")
            table = known[request.table_id]
            page = select_data(table.get("rows", []), [], None, request.offset, request.limit,
                               request.select_fields)
            payload = {"table_id": request.table_id,
                       **{key: value for key, value in table.items() if key != "rows"},
                       **paging_reply(request, page, "rows")}
        return tool_content(evidence.output(payload))
    if isinstance(request, CadViewRequest):
        return show_cad(evidence, request)
    if isinstance(request, CadEntitiesRequest):
        source_id = request.source_id or evidence.default
        drawing = original_source(evidence, source_id, ".dxf")
        pattern = re.compile(request.text_pattern) if request.text_pattern is not None else None
        layout, = inspect_dxf(drawing, request.layout, request.layers, request.types, pattern)["layouts"]
        refs = {"source_id": source_id, "layout": request.layout, "coordinate_frame": "drawing_xy"}
        entities = [{**entity, "source_ref": {**refs, "entity_handles": [entity["handle"]]}}
                    for entity in layout["entities"]]
        page = select_data(entities, [], None, request.offset, request.limit)
        return tool_content({**refs, **paging_reply(request, page)})
    if isinstance(request, CadAccessRequest):
        from ezdxf import recover
        from read_dxf_access_tables import extract_tables

        source_id = request.source_id or evidence.default
        drawing = original_source(evidence, source_id, ".dxf")
        doc, _ = recover.readfile(drawing)
        layout = doc.layout(request.layout)
        tables, issues = extract_tables(layout, request.table_layer, {request.table_layer, *request.text_layer},
                                        request.line_tolerance)
        refs = {"source_id": source_id, "layout": request.layout, "coordinate_frame": "drawing_xy"}
        for table in tables:
            header = table["header_handle"]
            table["source_ref"] = {**refs, "entity_handles": [header, table["top_line_handle"]]}
            for row in table["rows"]:
                row["source_ref"] = {**refs, "entity_handles": [header, row["label_handle"]]}
                row["mppt_candidates"] = [
                    {**candidate, "source_ref": {**refs, "entity_handles": [header, row["label_handle"],
                                                                          candidate["handle"]]}}
                    for candidate in row["mppt_candidates"]
                ]
        keys = [table_id(source_id, table["source_ref"]) for table in tables]
        known = dict(zip(keys, tables, strict=True))
        if request.table_id is None:
            summaries = [{"table_id": key, "source_ref": table["source_ref"],
                          "header_text": table.get("header_text"), "row_count": len(table["rows"]),
                          "mppt_group_count": len(table.get("mppt_cells") or ())}
                         for key, table in known.items()]
            page = select_data(summaries, [], None, request.offset, request.limit, request.select_fields)
            return tool_content({**refs, "diagnostics": issues, "table_ids": keys,
                                 **paging_reply(request, page)})
        if request.table_id not in known:
            raise ValueError(f"Unknown table_id {request.table_id!r}. Read the table list first: "
                             f"{chr(44).join(keys)}.")
        table = known[request.table_id]
        page = select_data(table["rows"], [], None, request.offset, request.limit, request.select_fields)
        return tool_content({**refs, "diagnostics": issues, "table_id": request.table_id,
                             **{key: value for key, value in table.items() if key != "rows"},
                             **paging_reply(request, page, "rows")})
    if isinstance(request, OverlayRequest):
        return show_draft_overlay(directory, evidence, request)
    if isinstance(request, CadProposalRequest):
        source_first = read(directory / "task.json").get("whole_book", {}).get("source_first", False)
        source = original_source(evidence, evidence.default, ".dxf")
        proposal_index = indexed_artifact(directory, "cable_proposals")
        manifest = read(indexed_artifact(directory, "candidate_manifest"))
        with TemporaryDirectory(dir=directory) as tmp:
            image = Path(tmp) / "proposal.png"
            view = cad_proposal(source, manifest, read(proposal_index), request.handle, image,
                                highlight_members=not source_first)
            view.pop("image")
            if source_first:
                view["proposal"] = cad_proposal_summary(view["proposal"])
            view["proposal_sha256"] = source_info(proposal_index)["sha256"]
            view["source_ref"] = {"source_id": evidence.default, "layout": manifest["source"]["layout"],
                                  "entity_handles": [request.handle]}
            return tool_content(evidence.output(view), [file_image(image)])
    manifest = read(indexed_artifact(directory, "draft_manifest"))
    view = evidence.output(path_passages(manifest, request.string_id, request.module_ids))
    if "modules" not in view:
        return tool_content(view)
    modules = view["modules"]
    page = select_data(modules, [], None, request.offset, request.limit, request.select_fields)
    return tool_content({**{key: value for key, value in view.items() if key != "modules"},
                         **paging_reply(request, page)})


def view_evidence_batch(task_id: str, requests: list[dict[str, Any] | EvidenceRequest]) -> EvidenceResult:
    def run():
        parsed = [as_evidence_request(value, f"requests[{index}]") for index, value in enumerate(requests)]
        if not 1 <= len(parsed) <= MAX_IMAGES:
            fault("invalid_config", f"Submit 1 to {MAX_IMAGES} evidence requests per batch.", field="requests")
        return view_evidence_batch_impl(task_id, parsed)

    return guarded(None, run)


def view_evidence_batch_impl(task_id: str, requests: list[EvidenceRequest]) -> EvidenceResult:
    """Collect one to four evidence requests from a single task in one call, sharing the budget of four images.""

    Each item is a request shaped like the argument of view_evidence; use this to read a page together with the
    table or components you compare it against. The reply lists the images in request order with image_offset and
    image_count per item, plus the same locators view_evidence returns.
    """
    image_budget = 0
    for request in requests:
        if isinstance(request, ImageRequest):
            image_budget += len(request.roles)
        elif isinstance(request, PdfCropRequest):
            image_budget += len(request.crops) or MAX_IMAGES
        elif isinstance(request, PdfGridRequest):
            image_budget += len(request.blocks)
        elif isinstance(request, OverlayRequest):
            image_budget += MAX_IMAGES
        elif isinstance(request, (BitmapRequest, CadViewRequest, CadProposalRequest)):
            image_budget += 1
    if image_budget > MAX_IMAGES:
        raise ValueError(f"Request at most {MAX_IMAGES} images per evidence batch.")
    directory = task_directory(task_id)
    with locked_task(directory):
        evidence = evidence_context(directory)
        results, images = [], []
        keys = set()
        for request in requests:
            result = view_task_evidence(directory, evidence, request)
            keys.update(request_evidence_keys(request))
            views = [item for item in result.content if isinstance(item, ImageContent)]
            results.append({"kind": request.kind, "data": result.structuredContent,
                            "evidence_records": evidence_records(evidence, request.kind, result.structuredContent),
                            "image_offset": len(images), "image_count": len(views)})
            images.extend(views)
        record_evidence(directory, keys)
        return tool_content({"results": results}, images)


view_evidence.__doc__ = view_evidence_impl.__doc__
view_evidence_batch.__doc__ = view_evidence_batch_impl.__doc__
mcp.tool()(view_evidence)
mcp.tool()(view_evidence_batch)


if __name__ == "__main__":
    mcp.run(transport="stdio")
