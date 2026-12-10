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
from pydantic import BaseModel, ConfigDict, Field

from compile_topology import write_json
from drawing_regions import ordered_box
from evidence_refs import is_locator
from extract_pdf_strings import read_access_tables
from inspect_source import cad_entity, inspect_dxf, pdf_page, source_info
from mcp_book_review import merge_checks, next_review_work, page_key
from pdf_access_tables import pdf_access_specs
from pdf_review_grid import grid_candidates, locate_grid_rows
from review_source import (cad_proposal, path_passages, pdf_access, pdf_crops, pdf_rect,
                           review_calibration)
from review_workflow import pdf_geometry_signatures
from run_topology import TASK_VERSION, digest, execute, locked_directory, outcome, publication_receipt, read, record_error
from topology_contract import Evidence, TaskError, fields
from whole_book_review import BOOK_FIELDS

SKILL = Path(__file__).resolve().parents[1]
WORKSPACE = Path.cwd().resolve()
RUNS = WORKSPACE / "runs" / "mcp"
GUIDES = {
    "skill": "SKILL.md",
    "mcp_workflow": "references/mcp-workflow.md",
    "task_contract": "references/task-contract.md",
    "agent_review": "references/agent-review.md",
    "vector_workflow": "references/vector-workflow.md",
    "manifest_format": "references/manifest-format.md",
    "io_schema": "references/io-schema.json",
}
DRAWINGS = {".pdf", ".dwg", ".dxf", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
TASK_SECTIONS = ("scope", "holdouts", "extraction", "review")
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
    "Read the skill with read_artifact(role='skill'). Start with discover and use advance with the same task_id. "
    "Read original drawing evidence and preserve unresolved MPPT claims."
), log_level="WARNING")


class HoldoutSample(BaseModel):
    model_config = ConfigDict(extra="allow")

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


class Holdouts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    calibration_string_ids: list[str] = Field(default_factory=list)
    samples: list[HoldoutSample] = Field(default_factory=list)
    access_blocks: list[dict[str, Any]] = Field(default_factory=list)
    followups: list[HoldoutSample] = Field(default_factory=list)


class TaskConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scope: dict[str, Any] | None = None
    holdouts: Holdouts | None = None
    extraction: dict[str, Any] | None = None
    review: dict[str, Any] | None = None


def registered_original(path: str) -> dict:
    file = (WORKSPACE / path).resolve()
    if not file.is_relative_to(WORKSPACE) or file.is_relative_to(WORKSPACE / "runs"):
        raise ValueError("Register an original drawing under the current project outside runs/.")
    if file.suffix.lower() not in DRAWINGS or not file.is_file():
        raise ValueError(f"Original drawing is missing or has an unsupported format: {file}")
    return {"path": str(file), "sha256": source_info(file)["sha256"]}


def task_directory(task_id: str) -> Path:
    if not re.fullmatch(r"[a-f0-9]{32}", task_id):
        raise ValueError("Use the task_id returned by discover.")
    directory = (RUNS / task_id).resolve()
    if directory.parent != RUNS or not (directory / "task.json").is_file():
        raise ValueError("This task_id does not identify a saved MCP task.")
    return directory


def run_action(directory: Path, action: str, publication_id: str | None = None) -> dict:
    result = outcome(action)
    try:
        execute(action, directory / "task.json", result, publication_id)
    except (OSError, KeyError, ValueError, TypeError) as exc:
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


def save_attachment(directory: Path, name: str, data: dict) -> str:
    path = directory / f"{name}-{digest(data)}.json"
    if not path.is_file():
        write_json(path, data)
    return path.name


def update_task(directory: Path, config: dict) -> dict:
    task = read(directory / "task.json")
    fields(config, "config", TASK_SECTIONS)
    saved_holdouts = task.get("holdouts", {})
    if "scope" in config:
        task["scope"] = fields(config["scope"], "scope", ("regions",))
    if "holdouts" in config:
        holdouts = fields(config["holdouts"], "holdouts", ("calibration_string_ids", "samples", "access_blocks", "followups"))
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
            extraction["manifest"] = save_attachment(directory, "manifest", manifest)
        corrections = config["extraction"].keys()
        task["extraction"] = ({**prior, **extraction}
                              if corrections and corrections <= {"expected_counts", "manifest"} else extraction)
    if "review" in config:
        updates = fields(config["review"], "review",
                         ("labels", "access", "source_issues", "inverter_groups", "labels_complete",
                          "access_string_pattern", "glyph_map", "cable_acceptance", "whole_book"))
        updates = dict(updates)
        if "whole_book" in updates:
            whole_book = fields(updates.pop("whole_book"), "review.whole_book", (*BOOK_FIELDS, "reset_string_checks"))
            saved = task.get("whole_book", {})
            guided = whole_book.get("guided", saved.get("guided", False))
            if type(guided) is not bool or (saved.get("guided") and not guided):
                raise ValueError("guided must be a boolean and stays enabled for this task.")
            source_first = whole_book.get("source_first", saved.get("source_first", False))
            work = directory / "result/work"
            if type(source_first) is not bool or (source_first and not guided) or (
                    saved.get("source_first") and not source_first):
                raise ValueError("source_first requires guided=true and stays enabled for this task.")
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
            review["glyph_map"] = save_attachment(directory, "glyph-map", updates["glyph_map"])
        task["review"] = {key: value for key, value in review.items() if value is not None}
    if task.get("whole_book", {}).get("source_first"):
        holdouts = task.get("holdouts", {})
        frozen = (directory / "result/work/engine/work/holdout-plan.json").is_file()
        if frozen and any(holdouts.get(key) != saved_holdouts.get(key) for key in ("samples", "access_blocks")):
            raise TaskError("frozen_holdouts", "Original samples and access blocks are frozen. Record a located correction in holdouts.followups.")
        if holdouts.get("followups") and (not frozen or any(
                not isinstance(row.get("reason"), str) or not row["reason"].strip() or "ordered_module_ids" in row
                for row in holdouts["followups"])):
            raise TaskError("invalid_holdout_followup", "After freeze, a follow-up needs original component references or points and a reason.")
    elif task.get("holdouts", {}).get("followups"):
        raise TaskError("invalid_holdout_followup", "Use source_first=true for separate follow-up samples.")
    verify_cad_options(task.get("extraction", {}), task.get("scope", {}))
    write_json(directory / "task.json", task)
    return task


def submit(task_id: str, action: str, config: TaskConfig | None) -> dict:
    result = outcome(action)
    try:
        directory = task_directory(task_id)
        with locked_directory(directory):
            if config is not None:
                update_task(directory, config.model_dump(exclude_unset=True))
            return run_action(directory, action)
    except (OSError, KeyError, TypeError, ValueError) as exc:
        record_error(result, exc)
        return {"task_id": task_id, **result}


@mcp.tool()
def discover(source: str, reference_sources: dict[str, str] | None = None,
             label_pattern: str | None = None) -> dict[str, Any]:
    """Bind this drawing booklet and its optional reference drawings. Return its task_id and discovery artifacts."""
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
        task = {"schema_version": TASK_VERSION, "source": original, "output_dir": "result"}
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
    return result


@mcp.tool()
def extract(task_id: str, config: TaskConfig | None = None) -> dict[str, Any]:
    """Submit scope, holdouts, extraction and review. Read diagnostics and retry with the same task_id until a draft is ready."""
    return submit(task_id, "extract", config)


@mcp.tool()
def finalize(task_id: str, config: TaskConfig | None = None) -> dict[str, Any]:
    """Apply evidence revisions, audit and publish. Run extract again after changing the scope or drawing parameters."""
    return submit(task_id, "finalize", config)


@mcp.tool()
def advance(task_id: str, config: TaskConfig | None = None) -> dict[str, Any]:
    """Enable autonomous review and run deterministic work until the next source judgment or publication."""
    try:
        directory = task_directory(task_id)
        with locked_directory(directory):
            task = (update_task(directory, config.model_dump(exclude_unset=True))
                    if config is not None else read(directory / "task.json"))
            if "whole_book" not in task:
                task["whole_book"] = {}
                write_json(directory / "task.json", task)
            work = directory / "result" / "work"
            latest, _ = task_results(directory)
            pending = latest["next_action"] or {}
            action = "finalize" if (work / "draft.json").is_file() and pending.get("action") != "extract" else "extract"
            result = run_action(directory, action)
            if result["next_action"] and result["next_action"]["action"] == "extract" and any(
                    item["code"] == "draft_inputs_changed" for item in result["diagnostics"]):
                result = run_action(directory, "extract")
            if result["status"] == "needs_review" and not read(work / "whole-book-review.json")["issues"]:
                result = run_action(directory, "finalize")
            if task["whole_book"].get("guided"):
                report = (read(work / "whole-book-review.json") if "whole_book_review" in result["artifacts"] else {})
                if work_item := next_review_work(result, report):
                    result["review_work"] = work_item
            return result
    except (OSError, KeyError, TypeError, ValueError) as exc:
        result = outcome("extract")
        record_error(result, exc)
        return {"task_id": task_id, **result}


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
        raise ValueError(f"Artifact {role!r} is unavailable in the current task result.")
    path = (root / index[role]["path"]).resolve()
    if not path.is_relative_to(root) or source_info(path)["sha256"] != index[role]["sha256"]:
        raise ValueError(f"Artifact {role!r} no longer matches the current task index.")
    return path


def evidence_context(directory: Path) -> Evidence:
    latest, discovery = task_results(directory)
    return Evidence({key: {"file": value["path"], "sha256": value["sha256"]}
                     for key, value in (discovery["sources"] | latest["sources"]).items()}, directory)


def original_source(evidence: Evidence, source_id: str, *formats: str) -> Path:
    if source_id not in evidence.sources:
        raise ValueError(f"Unknown source_id {source_id!r}. Use a registered source from the task result.")
    source = evidence.sources[source_id]
    path = Path(source["file"])
    if formats and path.suffix.lower() not in formats:
        raise ValueError(f"Choose an original source in one of these formats: {', '.join(formats)}.")
    if source_info(path) != source:
        raise ValueError(f"Original source {source_id!r} has changed. Start a new task with discover.")
    return path


def select_data(data: Any, section: list[str | int], where: dict | None, offset: int, limit: int,
                select_fields: list[str] | None = None) -> dict:
    for key in section:
        data = data[key]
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
                            "entry_section": [*section, index], "keys": list(item) if isinstance(item, dict) else None}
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


def preflight_view(data, section):
    """Project old section paths and keep the default read small."""
    locations = ("region_id", "page", "layout", "bounds_pt", "bounds")
    regions = data.get("regions", [])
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
                summary["raster_rows"] = [
                    {"label_text": row.get("label_text"), "status": row["status"],
                     "observed_module_count": len(row["observed_module_ids"]),
                     "mppt": (row.get("mppt_reading") or {}).get("mppt")}
                    for row in region["raster_wiring"]["rows"]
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


@mcp.tool()
def read_artifact(role: str, task_id: str | None = None, section: list[str | int] | None = None,
                  where: dict[str, Any] | None = None, offset: Annotated[int, Field(ge=0)] = 0,
                  limit: Annotated[int, Field(ge=1, le=100)] = 20,
                  publication_id: str | None = None, select_fields: list[str] | None = None,
                  brief: bool = False) -> dict[str, Any]:
    """Read a guide or task artifact. Use role='audit' with publication_id to independently recompute a published result."""
    section = section or []
    if (role == "audit") != (publication_id is not None):
        raise ValueError("Use publication_id with role='audit'.")
    if role in GUIDES:
        path = SKILL / GUIDES[role]
        data = read(path) if path.suffix == ".json" else path.read_text(encoding="utf-8").splitlines()
        return select_data(data, section, where, offset, limit, select_fields)
    if task_id is None:
        raise ValueError("Provide task_id for a run artifact.")
    directory = task_directory(task_id)
    with locked_directory(directory):
        if role == "audit":
            data = run_action(directory, "audit", publication_id)
            if brief and not section:
                data = {**data, "audit": {key: value for key, value in data.get("audit", {}).items()
                                           if key in ("status", "recomputed_status", "source_sha256", "gates")}}
        elif role == "result":
            data = task_results(directory)[0]
        elif role == "review_work":
            result, _ = task_results(directory)
            if not read(directory / "task.json").get("whole_book", {}).get("guided"):
                raise ValueError("Enable guided whole-book review with advance.")
            report = (read(indexed_artifact(directory, "whole_book_review"))
                      if "whole_book_review" in result["artifacts"] else {})
            data = next_review_work(result, report)
        elif role == "task_config":
            data = read(directory / "task.json")
            for section_name, key in (("extraction", "manifest"), ("review", "glyph_map")):
                if key in data.get(section_name, {}):
                    data[section_name][key] = read(directory / data[section_name][key])
        else:
            source_first = read(directory / "task.json").get("whole_book", {}).get("source_first")
            if source_first and role in ("draft_topology", "draft_manifest", "candidate_manifest", "cable_proposals"):
                raise ValueError("Use original drawing evidence for source-first review. Draft member assignments are withheld.")
            path = indexed_artifact(directory, role)
            if path.suffix != ".json":
                raise ValueError("Use view_evidence for image artifacts.")
            data = read(path)
            if role == "preflight_report":
                data = preflight_view(data, section)
                if source_first:
                    for region in data.get("regions", []):
                        for row in region.get("raster_wiring", {}).get("rows", []):
                            row.pop("observed_module_ids", None)
            if source_first and role == "whole_book_strings":
                data = [{key: value for key, value in row.items() if key not in ("ordered_module_ids", "connection")}
                        for row in data]
            if role == "report" and section[:2] in (["audit", "summary"], ["audit", "electrical_summary"],
                                                     ["validation", "electrical_summary"]):
                part, key = section[:2]
                if key not in data[part]:
                    original = data["validation"] if key == "summary" else data["coverage"]
                    data[part][key] = original[key]
        return select_data(data, section, where, offset, limit, select_fields)


class ImageRequest(BaseModel):
    kind: Literal["image"]
    roles: list[str] = Field(min_length=1, max_length=MAX_IMAGES)


class BitmapRequest(BaseModel):
    kind: Literal["bitmap"]
    source_id: str = "main"
    bbox: list[int] | None = None


class PdfBox(BaseModel):
    page: int
    bbox: list[float] | None = None
    scale: float = Field(default=4, gt=0)


class PdfCropRequest(BaseModel):
    kind: Literal["pdf_crops"]
    source_id: str = "main"
    crops: list[PdfBox] = Field(default_factory=list, max_length=MAX_IMAGES)
    offset: int = Field(default=0, ge=0)


class PdfGeometryRequest(BaseModel):
    kind: Literal["pdf_geometry"]
    source_id: str = "main"
    boxes: list[dict[str, Any]] = Field(min_length=1)


class PdfObjectsRequest(BaseModel):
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
    kind: Literal["pdf_table_grid"]
    source_id: str = "main"
    blocks: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_IMAGES)


class PdfRowsRequest(BaseModel):
    kind: Literal["pdf_table_rows"]
    source_id: str = "main"
    rows: list[dict[str, Any]] = Field(min_length=1)
    grid_id: str | None = None


class PdfNativeRequest(BaseModel):
    kind: Literal["pdf_native_access"]


class CadViewRequest(BaseModel):
    kind: Literal["cad_view"]
    source_id: str | None = None
    layout: str
    bbox: list[float] | None = None
    handles: list[str] = Field(default_factory=list, max_length=20)
    layers: list[str] = Field(default_factory=list)


class CadProposalRequest(BaseModel):
    kind: Literal["cad_proposal"]
    handle: str


class CadEntitiesRequest(BaseModel):
    kind: Literal["cad_entities"]
    source_id: str | None = None
    layout: str
    types: list[str] = Field(min_length=1)
    layers: list[str] = Field(default_factory=list)
    text_pattern: str | None = None
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=20, ge=1, le=100)


class CadAccessRequest(BaseModel):
    kind: Literal["cad_access"]
    source_id: str | None = None
    layout: str
    table_layer: str
    text_layer: list[str] = Field(default_factory=list)
    line_tolerance: float = Field(default=0.05, gt=0, allow_inf_nan=False)
    offset: int = Field(default=0, ge=0)
    limit: int = Field(default=10, ge=1, le=100)


class OverlayRequest(BaseModel):
    kind: Literal["draft_overlay"]
    page: int | None = Field(default=None, ge=1)
    offset: int = Field(default=0, ge=0)


class PathRequest(BaseModel):
    kind: Literal["path"]
    string_id: str
    module_ids: list[str] = Field(default_factory=list)


EvidenceRequest = Annotated[
    ImageRequest | BitmapRequest | PdfCropRequest | PdfGeometryRequest | PdfGridRequest |
    PdfRowsRequest | PdfNativeRequest | PdfObjectsRequest | CadViewRequest | CadEntitiesRequest |
    CadAccessRequest | CadProposalRequest | OverlayRequest | PathRequest,
    Field(discriminator="kind"),
]


def tool_content(metadata: dict, images: tuple[ImageContent, ...] | list[ImageContent] = ()) -> CallToolResult:
    text = json.dumps(metadata, ensure_ascii=False, allow_nan=False)
    return CallToolResult(content=[TextContent(type="text", text=text), *images], structuredContent=metadata)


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
    stored = save_attachment(directory, "grid", grid)
    grid_id = Path(stored).stem.removeprefix("grid-")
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
    return tool_content({**refs, **select_data(objects, [], None, request.offset, request.limit)})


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


@mcp.tool()
def view_evidence(task_id: str, request: EvidenceRequest) -> CallToolResult:
    """View original pages, batch crops, table cells, glyph atlases, bitmap crops, CAD layouts/proposals and traced cable evidence."""
    directory = task_directory(task_id)
    with locked_directory(directory):
        return view_task_evidence(directory, evidence_context(directory), request)


def view_task_evidence(directory: Path, evidence: Evidence, request: EvidenceRequest) -> CallToolResult:
    if isinstance(request, (CadProposalRequest, OverlayRequest, PathRequest)) and read(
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
        return tool_content(evidence.output({"tables": read_access_tables(source, calibration, tables_only=True)}))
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
        return tool_content({**refs, **select_data(entities, [], None, request.offset, request.limit)})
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
        return tool_content({**refs, "diagnostics": issues,
                             **select_data(tables, [], None, request.offset, request.limit)})
    if isinstance(request, OverlayRequest):
        return show_draft_overlay(directory, evidence, request)
    if isinstance(request, CadProposalRequest):
        source = original_source(evidence, evidence.default, ".dxf")
        proposal_index = indexed_artifact(directory, "cable_proposals")
        manifest = read(indexed_artifact(directory, "candidate_manifest"))
        with TemporaryDirectory(dir=directory) as tmp:
            image = Path(tmp) / "proposal.png"
            view = cad_proposal(source, manifest, read(proposal_index), request.handle, image)
            view.pop("image")
            view["proposal_sha256"] = source_info(proposal_index)["sha256"]
            view["source_ref"] = {"source_id": evidence.default, "layout": manifest["source"]["layout"],
                                  "entity_handles": [request.handle]}
            return tool_content(evidence.output(view), [file_image(image)])
    manifest = read(indexed_artifact(directory, "draft_manifest"))
    return tool_content(evidence.output(path_passages(manifest, request.string_id, request.module_ids)))


@mcp.tool()
def view_evidence_batch(task_id: str, requests: Annotated[list[EvidenceRequest], Field(min_length=1, max_length=4)]) -> CallToolResult:
    """Collect several original evidence requests from one task. Up to four output images."""
    image_budget = 0
    for request in requests:
        if isinstance(request, ImageRequest):
            image_budget += len(request.roles)
        elif isinstance(request, PdfCropRequest):
            image_budget += len(request.crops) or MAX_IMAGES
        elif isinstance(request, PdfGridRequest):
            image_budget += len(request.blocks)
        elif isinstance(request, (BitmapRequest, CadViewRequest, CadProposalRequest, OverlayRequest)):
            image_budget += 1
    if image_budget > MAX_IMAGES:
        raise ValueError(f"Request at most {MAX_IMAGES} images per evidence batch.")
    directory = task_directory(task_id)
    with locked_directory(directory):
        evidence = evidence_context(directory)
        results, images = [], []
        for request in requests:
            result = view_task_evidence(directory, evidence, request)
            views = [item for item in result.content if isinstance(item, ImageContent)]
            results.append({"kind": request.kind, "data": result.structuredContent,
                            "image_offset": len(images), "image_count": len(views)})
            images.extend(views)
        return tool_content({"results": results}, images)


if __name__ == "__main__":
    mcp.run(transport="stdio")
