"""Bind professional calls to one booklet and expose only the tools allowed for each role."""
from pv_topology.contracts.boundary import DELIVERY_BOUNDARY_ERRORS, boundary_adapter

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
import json
from pathlib import Path
import re
from time import monotonic, time
import uuid
from typing import Any

from pv_topology.interfaces.local import LocalTools
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from langchain_core.tools import StructuredTool
from opentelemetry import trace

from pv_topology import tools
from pv_topology.tools.survey import initialize_survey, investigation
from pv_topology.tools.booklet import _discovery_budget, discover_registered, register_drawings
from pv_topology.contracts.station_job import drawing_inputs
from pv_topology.workspace.fact_sources import task_inventory
from pv_topology.workflow.evidence import _reference_unit
from pv_topology.tools.review import measured_access_disputes
from pv_topology.workflow.review import build_review_groups
from pv_topology.workspace.io import read_json, write_json_atomic

from . import confirmations, coverage, review_context
from .budget import workspace_revisions
from .delivery import DELIVERY_RULES_VERSION, inspect_delivery, recover_delivery


ORIGINAL = {"view_unit", "query_primitives", "calibrate_region"}
ANALYSIS = ORIGINAL | {"plan_regions", "trial_regions", "read_trial", "trial_glyphs",
                       "merge_regions", "match_access", "compile_topology", "validate_topology", "read_candidate",
                       "list_candidates", "diff_candidates"}
LEAD = ANALYSIS | {"classify_units", "extract", "commit_candidate", "select_candidate", "read_artifact",
                    "review_evidence"}
ROLE_TOOLS = {"lead": LEAD, "analyst": ANALYSIS, "reviewer": ORIGINAL}
WRITE_TOOLS = frozenset({
    "view_unit",
    "classify_units",
    "trial_regions",
    "merge_regions",
    "match_access",
    "compile_topology",
    "validate_topology",
    "extract",
    "commit_candidate",
    "select_candidate",
    "review_evidence",
})
STRING_COUNT_TOOL = "record_string_count"
STRING_COUNT_SCHEMA = {
    "type": "object",
    "properties": {
        "count": {
            "type": "integer",
            "minimum": 0,
            "description": "Whole-booklet string count established from the drawing itself, not extracted candidates.",
        },
        "unit_id": {
            "type": "string",
            "minLength": 1,
            "description": "Booklet unit whose original view supports the count.",
        },
        "source_ref": {
            "type": "object",
            "description": "Exact non-overlay source_ref returned by view_unit for unit_id.",
            "properties": {
                "source_id": {"type": "string"},
                "unit_id": {"type": "string"},
                "region_id": {"type": "string"},
                "page": {"type": "integer", "minimum": 1},
                "layout": {"type": "string"},
                "coordinate_frame": {"type": "string"},
                "bbox": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4},
            },
            "required": ["unit_id", "coordinate_frame", "bbox"],
            "additionalProperties": False,
        },
        "basis": {
            "type": "string",
            "minLength": 1,
            "description": "Visible whole-booklet drawing evidence supporting this count.",
        },
        "difference_basis": {
            "type": "string",
            "minLength": 1,
            "description": "Required when count differs from the external or previously recorded expected count; explain the conflict and why the drawing count wins.",
        },
        "independent_review_id": {
            "type": "string",
            "minLength": 1,
            "description": "Observation id returned by independent_review. Required when changing the external or previously recorded expected count.",
        },
    },
    "required": ["count", "unit_id", "source_ref", "basis"],
    "additionalProperties": False,
}
ARTIFACTS = {"station", "first_trial", "units", "discovery", "manifest", "topology", "issues", "labels", "result", "corrections",
             "glyphs", "skill", "review_groups"}
CONFIG_TOOLS = {"plan_regions", "trial_regions", "merge_regions", "extract"}
TEXT_SUMMARY_DETAIL = (
    "Compact text summary; *_approx locators are rounded to 0.1. Use offset=record_offset, "
    "limit=record_count and detail=true for exact MCP fields."
)
_SELECTION_TOOLS = frozenset({"extract", "commit_candidate"})
_FROZEN_WRITE_TOOLS = WRITE_TOOLS | {STRING_COUNT_TOOL}
_PROGRESS_DETAIL_KEYS = ("coverage", "open_issues", "topology_summary", "region_results")
# Persistence failures must abort the attempt, even when Pi can correct invalid tool arguments.
_PERSISTENCE_ERRORS = (ValueError, TypeError, OSError)
TRACER = trace.get_tracer(__name__)
_REVIEW_SESSION: ContextVar[str | None] = ContextVar("pv_independent_review_session", default=None)

_TASK_ID = re.compile(r"[0-9a-f]{32}")
_REGION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SECRET_KEY = re.compile(r"(api[_-]?key|token|secret|password|credential|authorization)", re.I)


class WorkspacePersistenceError(RuntimeError):
    """A tool's workspace state could not be persisted before returning to the model."""


client_for = LocalTools


def _document(reply):
    structured = getattr(reply, "structured_content", None)
    if structured is not None:
        return structured
    content = getattr(reply, "content", None) or []
    if len(content) == 1 and getattr(content[0], "type", None) == "text":
        try:
            return json.loads(content[0].text)
        except (json.JSONDecodeError, TypeError):
            return None
    return None


def _view_key(view):
    return (
        view["unit_id"],
        json.dumps(view["source_ref"], sort_keys=True, separators=(",", ":"), ensure_ascii=False),
        bool(view["full"]),
        bool(view["overlay"]),
        bool(view.get("overview")),
    )


def _reply_view_records(args, reply):
    default_full = args.get("bbox") is None
    views = []
    for item in getattr(reply, "content", None) or []:
        if getattr(item, "type", None) != "text":
            continue
        try:
            meta = json.loads(item.text)
        except (json.JSONDecodeError, TypeError):
            continue
        if not isinstance(meta, dict) or not isinstance(meta.get("unit_id"), str):
            continue
        source_ref = meta.get("source_ref")
        if not isinstance(source_ref, dict):
            continue
        full = meta.get("full")
        if not isinstance(full, bool):
            full = default_full
        overlay = meta.get("overlay")
        if not isinstance(overlay, bool):
            overlay = bool(args.get("overlay", False))
        views.append({
            "unit_id": meta["unit_id"],
            "source_ref": source_ref,
            "full": full,
            **({"overview": True} if meta.get("overview", meta.get("scale", 1) < 1) else {}),
            "overlay": overlay,
        })
    return views


def _reply_error(reply):
    content = getattr(reply, "content", None) or []
    parts = [getattr(item, "text", "") for item in content if getattr(item, "type", None) == "text"]
    return "\n".join(part for part in parts if part)[:1500] or "MCP tool call failed"


def _redacted(value, depth=0):
    if depth > 6:
        return "<truncated>"
    if isinstance(value, dict):
        return {
            str(key): "<redacted>" if _SECRET_KEY.search(str(key)) else _redacted(item, depth + 1)
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redacted(item, depth + 1) for item in value]
    if isinstance(value, str) and len(value) > 4000:
        return value[:4000] + "<truncated>"
    return value


def _compact_locator(value):
    if isinstance(value, float):
        rounded = round(value, 1)
        return int(rounded) if rounded.is_integer() else rounded
    if isinstance(value, list):
        return [_compact_locator(item) for item in value]
    return value


def _text_summary_reply(data):
    """Keep every word from one MCP text page as compact columns and list rows."""
    if not isinstance(data, dict) or data.get("kind") != "text":
        return data
    records = data.get("records")
    if not records:
        return data
    offset = data["offset"]
    if all("line" in record and isinstance(record.get("bbox_pt"), list)
           and len(record["bbox_pt"]) == 4 for record in records):
        columns = ["text", "bbox_approx_pt", "line", "record_offset", "record_count"]
        rows = []
        start = 0
        for stop in range(1, len(records) + 1):
            if stop < len(records) and records[stop].get("line") == records[start].get("line"):
                continue
            line = records[start:stop]
            boxes = [record["bbox_pt"] for record in line]
            bbox = _compact_locator([
                min(box[0] for box in boxes), min(box[1] for box in boxes),
                max(box[2] for box in boxes), max(box[3] for box in boxes),
            ])
            rows.append([" ".join(record["text"] for record in line), bbox,
                         line[0]["line"], offset + start, len(line)])
            start = stop
        projection = "text_lines"
    else:
        locators = (
            ("type", "type"), ("handle", "handle"), ("layer", "layer"),
            ("bbox_pt", "bbox_approx_pt"), ("line", "line"),
            ("anchor", "anchor_approx"), ("direction", "direction_approx"),
        )
        fields = [(key, name) for key, name in locators if any(key in record for record in records)]
        columns = ["text", *(name for _, name in fields), "record_offset", "record_count"]
        rows = [[record["text"], *(_compact_locator(record.get(key)) for key, _ in fields),
                 offset + index, 1]
                for index, record in enumerate(records)]
        projection = "text_entities"
    return {**data, "projection": projection, "columns": columns, "records": rows,
            "source_record_count": len(records), "detail": TEXT_SUMMARY_DETAIL}


class Gateway:
    def __init__(self, root, client, settings, expected, progress):
        self.root = Path(root).resolve()
        self.store = client.store if isinstance(client, LocalTools) else tools.TaskStore(self.root)
        self.client = client
        self.settings = settings
        self.expected = expected
        self.progress = progress
        self.lock = asyncio.Lock()
        self.delivery: Any = None
        self.gaps: list[dict[str, Any]] = []
        self.schemas: dict[Any, Any] = {}
        self.booklet: dict[str, Any] | None = None
        self.task: str | None = None
        self.units: set[str] = set()
        self.receipt = self.root / "selection.json"
        self.revision_path = self.root / "workspace_revision.json"
        self.revision, self.effective_revision = workspace_revisions(self.root)
        self._view_keys: set[Any] | None = None
        self._review_view_keys: dict[str, set[Any]] = {}
        self.require_model_confirmation = False
        self._deferred_engine = False

    def enable_model_confirmation(self):
        self.require_model_confirmation = True

    def _bound_task(self) -> str:
        if self.task is None:
            raise ValueError("Gateway task is not bound")
        return self.task

    def _progress(self, status, data):
        try:
            self.progress(status, data)
        except _PERSISTENCE_ERRORS as exc:
            raise WorkspacePersistenceError("Workspace progress save failed") from exc

    async def _aprog(self, status, data):
        await asyncio.to_thread(self._progress, status, data)

    async def _commit_workspace(self, *, status="running", detail=None, effective_progress=True):
        revision = self.revision + 1
        effective_revision = self.effective_revision + (1 if effective_progress else 0)
        stored = {"revision": revision}
        if effective_revision != revision:
            stored["effective_revision"] = effective_revision
        try:
            write_json_atomic(self.revision_path, stored)
        except _PERSISTENCE_ERRORS as exc:
            raise WorkspacePersistenceError("Workspace revision save failed") from exc
        self.revision = revision
        self.effective_revision = effective_revision
        payload = dict(detail or {})
        payload["workspace_revision"] = revision
        await self._aprog(status, payload)

    async def _record_tool_commit(self, name, args, data, *, effective_progress=True):
        detail: dict[str, Any] = {}
        try:
            if name in _SELECTION_TOOLS and isinstance(data, dict):
                receipt = {"tool": name, "candidate": args.get("candidate_id")}
                digest = coverage.selection_digest(self.store, self.task)
                if digest is not None:
                    receipt["string_count_digest"] = digest
                write_json_atomic(self.receipt, receipt)
                self.gaps = []
                detail["preview_task_id"] = self.task
            elif name == "classify_units" and isinstance(data, dict) and data.get("result_invalidated"):
                self.receipt.unlink(missing_ok=True)
                detail["preview_invalidated"] = True
        except _PERSISTENCE_ERRORS as exc:
            raise WorkspacePersistenceError("Workspace receipt save failed") from exc
        if name in _SELECTION_TOOLS and isinstance(data, dict):
            detail.update({key: data[key] for key in _PROGRESS_DETAIL_KEYS if key in data})
        await self._commit_workspace(
            status="running",
            detail=detail,
            effective_progress=effective_progress,
        )

    async def _record_string_count(self, args):
        try:
            result = coverage.record_count(
                self.store,
                self.task,
                count=args["count"],
                unit_id=args["unit_id"],
                source_ref=args["source_ref"],
                basis=args["basis"],
                difference_basis=args.get("difference_basis"),
                external_expected=self.expected,
                independent_review_id=args.get("independent_review_id"),
            )
        except OSError as exc:
            raise WorkspacePersistenceError("String count record save failed") from exc
        await self._commit_workspace(status="running", detail={
            "string_count": result["count"],
            "string_count_revision": result["revision"],
        })
        return result

    def _record_reviewer_views(self, views):
        review_session = _REVIEW_SESSION.get()
        if review_session is None or not views:
            return False
        keys = {
            _view_key(view)
            for view in views
        }
        session_keys = self._review_view_keys.setdefault(review_session, set())
        new_evidence = not keys <= session_keys
        evidence = [
            {"role": "reviewer", **view, "review_session": review_session}
            for view in views
        ]
        try:
            coverage.record_reviewer_views(self.store, self.task, evidence)
        except OSError as exc:
            raise WorkspacePersistenceError("Independent review evidence save failed") from exc
        session_keys.update(keys)
        return new_evidence

    @contextmanager
    def review_session(self):
        review_session = uuid.uuid4().hex
        self._review_view_keys[review_session] = set()
        token = _REVIEW_SESSION.set(review_session)
        try:
            yield review_session
        finally:
            _REVIEW_SESSION.reset(token)
            self._review_view_keys.pop(review_session, None)

    def _ledger_view_keys(self):
        ledger = self.store.read_artifact(self._bound_task(), "units")
        return {
            _view_key(view)
            for view in ledger.get("views") or []
        }

    async def record_independent_observation(self, unit_ids, count, basis):
        review_session = _REVIEW_SESSION.get()
        if review_session is None:
            raise ValueError("Independent review observation requires an active reviewer session")
        async with self.lock:
            if self._task_frozen():
                raise ValueError("Task is frozen; modifications are not allowed")
            try:
                return coverage.record_independent_observation(
                    self.store,
                    self.task,
                    unit_ids=unit_ids,
                    count=count,
                    basis=basis,
                    review_session=review_session,
                )
            except OSError as exc:
                raise WorkspacePersistenceError("Independent review evidence save failed") from exc

    async def confirm_booklet(self, *, unit_ids, region_ids, source_refs, observation, decisions):
        """Persist one model confirmation batch backed by original drawing views."""
        async with self.lock:
            if self._task_frozen():
                return {"error": "Task is frozen; modifications are not allowed"}
            try:
                batch = confirmations.record_batch(
                    self.store,
                    self.task,
                    unit_ids=unit_ids,
                    region_ids=region_ids,
                    source_refs=source_refs,
                    observation=observation,
                    decisions=decisions,
                    model=self.settings.vlm_model,
                )
            except (OSError, TypeError, ValueError, KeyError) as exc:
                self.record("lead", "confirm_booklet", error=type(exc).__name__,
                            detail=str(exc)[:500] if isinstance(exc, ValueError) else None)
                return {"error": str(exc)[:1500]}
            await self._commit_workspace(status="running", detail={
                "confirmation_id": batch["confirmation_id"],
                "confirmed_units": len(batch["unit_ids"]),
                "confirmation_batches": batch["summary"]["batch_count"],
            })
            self.record(
                "lead",
                "confirm_booklet",
                confirmation_id=batch["confirmation_id"],
                unit_ids=batch["unit_ids"],
                region_ids=batch["region_ids"],
                source_refs=batch["source_refs"],
                decisions=batch["decisions"],
                summary=batch["summary"],
            )
            return batch

    def _input_file(self, name, label):
        if not isinstance(name, str) or not name or "\x00" in name:
            raise ValueError(f"{label} must be a relative file name")
        relative = Path(name)
        if relative.is_absolute() or relative == Path(".") or ".." in relative.parts:
            raise ValueError(f"{label} must stay inside the task directory")
        path = (self.root / relative).resolve()
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise ValueError(f"{label} must stay inside the task directory") from exc
        if not path.is_file():
            raise ValueError(f"{label} is missing from the task directory")
        return relative, path

    def _booklet_source(self, booklet, task_id):
        source = booklet.get("source")
        if not isinstance(source, str) or not source:
            raise ValueError("Saved booklet has no source")
        path = Path(source)
        if path.is_absolute():
            path = path.relative_to(self.store.recorded_root(task_id))
        return (self.root / path).resolve()

    def _discovery_deadline(self):
        timeout = float(self.settings.task_timeout_seconds)
        started_at = self.settings.job_started_at
        budget_path = self.root / "task_budget.json"
        if budget_path.is_file():
            started_at = read_json(budget_path)["started_at"]
        if started_at is None:
            return monotonic() + timeout
        return monotonic() + float(started_at) + timeout - time()

    def _station_inventory(self, task_id):
        task = self.store.read_task(task_id)
        from .fact_baseline import revision_inventory

        context = revision_inventory(task_inventory(task), self.settings)
        inputs = drawing_inputs(self.store.station_inputs(task_id, task))
        files = {}
        for name, meta in inputs["files"].items():
            alias = Path(name).stem
            files[alias] = dict(filename=meta.get("filename", name), path="/inputs/" + context.filenames[alias],
                                **{k: meta[k] for k in ("booklet_id", "source_role") if k in meta})
        positions = {name: index for index, name in enumerate(task["sources"])}
        units = []
        for row in context.units().values():
            key = row["source_id"]
            prefix = "" if key == "main" else f"ref{positions[key]}-"
            unit = "P" + str(row["page"]) if "page" in row else row["unit_id"].split("-")[-1]
            units.append(dict(row, engine_unit_id=prefix + unit))
        return dict(task_id=task_id, source=task["source"], units=units,
                    inventory=dict(source_ids=list(files), files=files, inventory_id=context.inventory_id))

    async def prepare_engine(self, *, measure=False):
        """Build the engine ledger only on an explicit engineering tool request."""
        task_id = self._bound_task()
        if self._deferred_engine:
            if not self.store.artifact_path(task_id, "units").exists():
                await self.client.run(discover_registered, self.store, task_id, self.settings.label_pattern)
                await self.client.run(initialize_survey, self.store, task_id)
            ledger = self.store.read_artifact(task_id, "units")
            if {u["unit_id"] for u in ledger["units"]} != self.units:
                raise ValueError("Engine units differ from registered drawing inventory")
            scope, groups = investigation(ledger)
            assert self.booklet is not None
            self.booklet.update(investigation=scope, observation_groups=groups)
            self.client.start_survey(task_id, measure=measure)
            if not scope["pending"]:
                self.client.freeze_scope(task_id, coverage.load_record(self.store, task_id))
            self._deferred_engine = False
        elif measure:
            self.client.start_survey(task_id)

    async def bind(self, source, references, *, start_survey=True, inventory_only=False):
        async with self.lock:
            source_name, source_path = self._input_file(source, "source")
            if references is None:
                references = {}
            if not isinstance(references, dict):
                raise ValueError("references must map names to relative file names")
            names = []
            for name, value in references.items():
                if not isinstance(name, str) or not name or name == "main":
                    raise ValueError("Reference names must be non-empty and other than main")
                self._input_file(value, f"reference {name!r}")
                names.append(name)

            listed = await self.client.list_tools()
            self.schemas = {tool.name: tool for tool in listed}
            if not LEAD | {"discover"} <= self.schemas.keys():
                raise RuntimeError("Professional MCP tools required")

            path = self.root / "booklet.json"
            created = not path.exists()
            if path.exists():
                booklet = read_json(path)
                if not isinstance(booklet, dict):
                    raise ValueError("Saved booklet is invalid")
                inventory = booklet.get("inventory") or {}
                source_ids = inventory.get("source_ids") if isinstance(inventory, dict) else None
                if isinstance(source_ids, list) and set(source_ids) != {"main", *names}:
                    raise ValueError("Saved booklet references do not match the task inputs")
            elif inventory_only and isinstance(self.client, LocalTools):
                with _discovery_budget(self._discovery_deadline()):
                    task_id = await self.client.run(register_drawings, self.store, source_name, references)
                booklet = await self.client.run(self._station_inventory, task_id)
            else:
                arguments = {
                    **({"label_pattern": self.settings.label_pattern} if self.settings.label_pattern else {}),
                    "source": str(source_name), "reference_sources": {name: references[name] for name in names},
                }
                if isinstance(self.client, LocalTools):
                    with _discovery_budget(self._discovery_deadline()):
                        result = await self.client.call_tool("discover", arguments)
                else:
                    result = await self.client.call_tool("discover", arguments)
                if getattr(result, "is_error", False):
                    raise ValueError(_reply_error(result))
                booklet = _document(result)
                if not isinstance(booklet, dict) or not booklet.get("task_id"):
                    raise ValueError("Missing booklet identity in discovery response")

            task_id = booklet.get("task_id")
            if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
                raise ValueError("Invalid booklet task identity")
            self.store.task_directory(task_id)
            if not created and self._booklet_source(booklet, task_id) != source_path:
                raise ValueError("Saved booklet belongs to a different source")
            if inventory_only and not created and isinstance(self.client, LocalTools):
                task = self.store.read_task(task_id)
                if any(Path(task["sources"][key]["source"]) != (self.root / value).resolve()
                       for key, value in references.items()):
                    raise ValueError("Saved references belong to different files")
                booklet = await self.client.run(self._station_inventory, task_id)
            entries = booklet.get("units")
            if not isinstance(entries, list) or any(
                    not isinstance(entry, dict) or not isinstance(entry.get("unit_id"), str) for entry in entries):
                raise ValueError("Saved booklet has invalid unit records")
            self.booklet = booklet
            self.task = task_id
            self.units = {entry.get("engine_unit_id", entry["unit_id"]) for entry in entries}
            self._view_keys = None
            if isinstance(self.client, LocalTools) and "files" in booklet["inventory"]:
                self._deferred_engine = True
                if not inventory_only or self.receipt.exists():
                    await self.prepare_engine(measure=not inventory_only and start_survey)
            elif isinstance(self.client, LocalTools):
                if created:
                    await self.client.run(initialize_survey, self.store, task_id)
                ledger = self.store.read_artifact(task_id, "units")
                booklet["inventory"] = {k: v for k, v in booklet["inventory"].items()
                                        if k in {"mode", "source_ids", "units_total"}}
                for entry in entries:
                    entry.pop("priority", None)
                    entry.pop("suggested", None)
                booklet["investigation"], booklet["observation_groups"] = investigation(ledger)
                if start_survey:
                    self.client.start_survey(task_id)
                    if not booklet["investigation"]["pending"] and not self.client.scope.exists():
                        self.client.freeze_scope(task_id, coverage.load_record(self.store, task_id))
                else:
                    self.client.start_survey(task_id, measure=False)
            if created:
                write_json_atomic(path, booklet)
            return self.booklet

    def record(self, role, name, **data):
        event = {"role": role, "tool": name, **_redacted(data)}
        with (self.root / "actions.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")

    def _scope(self, scope):
        if scope is None:
            return set(self.units)
        if isinstance(scope, str):
            scope = [scope]
        try:
            units = set(scope)
        except TypeError as exc:
            raise ValueError("Assigned scope must be a collection of unit ids") from exc
        if any(not isinstance(unit, str) for unit in units) or not units <= self.units:
            raise ValueError("Assigned scope contains an unknown unit")
        return units

    def _task_frozen(self):
        if self.delivery is not None:
            return True
        if self.task is None:
            return False
        path = self.store.task_directory(self._bound_task()) / "candidates" / "frozen.json"
        return path.is_file() and not path.is_symlink()

    def _plan(self, config=None):
        return tools.plan_regions(self.store, self._bound_task(), config)

    def _region_units(self, config=None):
        plan = self._plan(config)
        return {region["region_id"]: region["unit_id"] for region in plan.get("regions") or []}

    def _trial_unit(self, trial_id, region_id):
        if not isinstance(trial_id, str) or not _TASK_ID.fullmatch(trial_id):
            raise ValueError("Invalid trial id")
        if not isinstance(region_id, str) or not _REGION_ID.fullmatch(region_id):
            raise ValueError("Invalid region id")
        path = self.store.task_directory(self._bound_task()) / "trials" / trial_id / "regions" / region_id / "extraction.json"
        if not path.is_file():
            raise ValueError("Unknown trial or region")
        unit_id = (read_json(path).get("region") or {}).get("unit_id")
        if unit_id not in self.units:
            raise ValueError("Trial region is outside the task")
        return unit_id

    def _candidate_units(self, candidate_id):
        if not isinstance(candidate_id, str) or not _TASK_ID.fullmatch(candidate_id):
            raise ValueError("Invalid candidate id")
        path = self.store.task_directory(self._bound_task()) / "candidates" / candidate_id / "inputs.json"
        if not path.is_file():
            raise ValueError("Unknown candidate id")
        selections = read_json(path).get("selections")
        if not isinstance(selections, dict):
            raise ValueError("Candidate selection metadata is invalid")
        return {self._trial_unit(trial_id, region_id) for region_id, trial_id in selections.items()}

    def _authorize_analysis(self, name, args, units):
        if name in {"read_trial", "trial_glyphs"}:
            if self._trial_unit(args.get("trial_id"), args.get("region_id")) not in units:
                raise ValueError("Trial region outside assigned scope")
        elif name == "trial_regions":
            region_ids = args.get("region_ids")
            if not isinstance(region_ids, list) or not all(isinstance(item, str) for item in region_ids):
                raise ValueError("region_ids must be a list of region ids")
            mapping = self._region_units(args.get("config"))
            if any(mapping.get(region_id) not in units for region_id in region_ids):
                raise ValueError("Trial region outside assigned scope")
        elif name == "merge_regions" and args.get("base_candidate_id") is not None:
            if not self._candidate_units(args["base_candidate_id"]) <= units:
                raise ValueError("Candidate outside assigned scope")
        elif name == "merge_regions":
            selections = args.get("selections")
            if not isinstance(selections, dict):
                raise ValueError("selections must map region ids to trial ids")
            mapping = self._region_units(args.get("config"))
            if any(mapping.get(region_id) not in units for region_id in selections):
                raise ValueError("Candidate region outside assigned scope")
        elif name in {"match_access", "compile_topology", "validate_topology", "read_candidate",
                      "select_candidate"}:
            if not self._candidate_units(args.get("candidate_id")) <= units:
                raise ValueError("Candidate outside assigned scope")
        elif name == "diff_candidates":
            for key in ("candidate_a", "candidate_b"):
                if not self._candidate_units(args.get(key)) <= units:
                    raise ValueError("Candidate outside assigned scope")

    def _authorize(self, role, name, args, scope, *, automatic):
        allowed = ROLE_TOOLS.get(role)
        if allowed is None:
            raise ValueError("Unknown agent role")
        if name == STRING_COUNT_TOOL:
            if role != "lead":
                raise ValueError("Tool or task outside assigned scope")
        elif name not in allowed:
            raise ValueError("Tool or task outside assigned scope")
        if "task_id" in args:
            raise ValueError("Tool or task outside assigned scope")
        units = self._scope(scope)
        if name == STRING_COUNT_TOOL and args.get("unit_id") not in units:
            raise ValueError("Count evidence unit is outside assigned scope")
        if name in ORIGINAL:
            requested = args.get("unit_id")
            requested = requested if isinstance(requested, list) else [requested]
            if any(unit not in units for unit in requested) or (role == "reviewer" and args.get("overlay")):
                raise ValueError("Only assigned original views are available")
        if name == "read_artifact" and args.get("role", "topology") not in ARTIFACTS:
            raise ValueError("Artifact outside assigned scope")
        if (name == "read_artifact" and args.get("role") == "glyphs" and units != self.units
                and self._region_units().get(args.get("region_id")) not in units):
            raise ValueError("Artifact region outside assigned scope")
        config = args.get("config") if name in CONFIG_TOOLS else None
        if config is not None and not isinstance(config, dict):
            raise ValueError("config must be an object")
        if isinstance(config, dict) and (config.get("mode") == "manual_pdf" or "manifest" in config):
            raise ValueError("Use measured regions and evidence-backed corrections")
        if isinstance(config, dict) and "wiring_observations" in config and not (
                automatic and name in {"trial_regions", "merge_regions"}):
            raise ValueError("Submit wiring_observations through a replayed proposal")
        if name in _FROZEN_WRITE_TOOLS and self._task_frozen():
            raise ValueError("Task is frozen; modifications are not allowed")
        if (name in ANALYSIS or name == "select_candidate") and units != self.units:
            self._authorize_analysis(name, args, units)
        if isinstance(self.client, LocalTools) and not self.client.scope.exists():
            if automatic and name == "extract" and not args and units == self.units:
                return units
            if (name not in ORIGINAL | {"classify_units", STRING_COUNT_TOOL, "read_artifact"}
                    or name == "read_artifact" and args.get("role") != "skill"
                    or name == "view_unit" and args.get("overlay")):
                raise ValueError("View originals and classify all units before comparing results")
        return units

    def _filter_plan(self, data, units):
        if not isinstance(data, dict):
            return data
        filtered = dict(data)
        raw_regions = data.get("regions")
        regions = raw_regions if isinstance(raw_regions, list) else []
        filtered["regions"] = [region for region in regions
                               if isinstance(region, dict) and region.get("unit_id") in units]
        if isinstance(data.get("pending_units"), list):
            filtered["pending_units"] = [unit for unit in data["pending_units"] if unit in units]
        if isinstance(data.get("duplicates"), list):
            allowed_regions = {region.get("region_id") for region in regions
                               if isinstance(region, dict) and region.get("unit_id") in units}
            ledger = self.store.read_artifact(self._bound_task(), "units")
            for unit_id in units:
                decision = (ledger.get("decisions") or {}).get(unit_id) or {}
                for region in decision.get("regions") or []:
                    if isinstance(region, dict) and region.get("region_id"):
                        allowed_regions.add(region["region_id"])
            filtered["duplicates"] = [item for item in data["duplicates"]
                                       if item in units or item in allowed_regions]
        return filtered

    def _filter_candidates(self, data, units):
        if not isinstance(data, dict):
            return data
        allowed = set()
        candidates = []
        for entry in data.get("candidates") or []:
            if not isinstance(entry, dict):
                continue
            candidate_id = entry.get("candidate_id")
            try:
                if not isinstance(candidate_id, str) or not self._candidate_units(candidate_id) <= units:
                    continue
            except (OSError, ValueError, TypeError, KeyError):
                continue
            allowed.add(candidate_id)
            candidates.append(entry)
        filtered = {
            **data,
            "candidates": candidates,
            "valid_candidate_ids": [
                candidate_id for candidate_id in data.get("valid_candidate_ids") or []
                if candidate_id in allowed
            ],
        }
        selection = data.get("selection")
        competition = selection.get("competition") if isinstance(selection, dict) else None
        evidence_refs = selection.get("evidence_refs") if isinstance(selection, dict) else None
        evidence_in_scope = False
        if isinstance(evidence_refs, list):
            evidence_in_scope = True
            for item in evidence_refs:
                if not isinstance(item, dict):
                    evidence_in_scope = False
                    break
                source_ref = item.get("source_ref")
                reference = source_ref if isinstance(source_ref, dict) else item
                if reference.get("unit_id") not in units:
                    evidence_in_scope = False
                    break
        if (isinstance(selection, dict) and selection.get("candidate_id") in allowed
                and isinstance(competition, list)
                and all(isinstance(item, dict) and item.get("candidate_id") in allowed
                        for item in competition)
                and evidence_in_scope):
            filtered["selection"] = selection
        else:
            filtered["selection"] = None
        filtered["frozen"] = None
        return filtered

    @boundary_adapter
    async def invoke(self, role, name, args, scope, *, automatic=False):
        actor = "runtime" if automatic else role
        async with self.lock:
            start = monotonic()
            if args is None:
                args = {}
            if not isinstance(args, dict):
                self.record(actor, name, error="TypeError")
                return {"error": "Tool arguments must be an object"}
            try:
                detail = False
                call_args = args
                if name in {"query_primitives", "read_artifact", "review_evidence"} and "detail" in args:
                    if not isinstance(args["detail"], bool):
                        raise ValueError("detail must be a boolean")
                    detail = args["detail"]
                    call_args = {key: value for key, value in args.items() if key != "detail"}
                if self._deferred_engine:
                    await self.prepare_engine()
                units = self._authorize(role, name, call_args, scope, automatic=automatic)
                if name == STRING_COUNT_TOOL:
                    Draft202012Validator(STRING_COUNT_SCHEMA).validate(args)
                else:
                    params = {**call_args, "task_id": self.task}
                    Draft202012Validator(self.schemas[name].input_schema).validate(params)
            except (ValueError, TypeError, KeyError, OSError, ValidationError) as exc:
                self.record(actor, name, error=type(exc).__name__)
                return {"error": str(exc)[:1500]}

            if name == STRING_COUNT_TOOL:
                try:
                    data = await self._record_string_count(args)
                except (ValueError, TypeError, KeyError) as exc:
                    self.record(actor, name, error=type(exc).__name__)
                    return {"error": str(exc)[:1500]}
                self.record(actor, name, args=args, seconds=monotonic() - start)
                return json.dumps(data, ensure_ascii=False)

            if name not in WRITE_TOOLS:
                await self._aprog("running", {})
            try:
                if name in {"view_unit", "review_evidence"} and self._view_keys is None:
                    self._view_keys = self._ledger_view_keys()
                comparison = None
                if isinstance(self.client, LocalTools) and self.client.scope.exists():
                    if name == "extract" or (name == "read_artifact" and args.get("role") == "first_trial"):
                        self.client.start_survey(self._bound_task())
                    if name == "read_artifact" and args.get("role") == "first_trial":
                        comparison = await self.client.compare(wait=True)
                    elif name == "extract" and not self.client.report.exists():
                        # Without an investigation phase, extraction can race the first measurement.
                        booklet_state = self.booklet or {}
                        investigation_state = booklet_state.get("investigation") or {}
                        comparison = await self.client.compare(wait=not investigation_state.get("pending"))
                reply = await self.client.call_tool(name, params)
                if getattr(reply, "is_error", False):
                    raise ValueError(_reply_error(reply))
                data = _document(reply)
                if comparison is not None and (name == "extract" or not args.get("string_id") and args.get("page", 1) == 1):
                    data["first_trial"] = comparison
            except Exception as exc:
                if name == "view_unit":
                    self._view_keys = None
                self.record(actor, name, error=type(exc).__name__)
                return {"error": str(exc)[:1500]}

            new_view = False
            reviewer_progress = False
            if name in {"view_unit", "review_evidence"}:
                returned = _reply_view_records(args, reply)
                keys = {
                    _view_key(view)
                    for view in returned
                }
                view_keys = self._view_keys if self._view_keys is not None else set()
                new_view = not keys <= view_keys
                view_keys.update(keys)
                self._view_keys = view_keys
                if role == "reviewer":
                    reviewer_progress = self._record_reviewer_views([v for v in returned if not v.get("overview")])
            if name == "plan_regions" and units != self.units:
                data = self._filter_plan(data, units)
            if name == "list_candidates" and units != self.units:
                data = self._filter_candidates(data, units)
            if name in WRITE_TOOLS:
                if name in {"view_unit", "review_evidence"}:
                    effective_progress = new_view or reviewer_progress
                elif name == "classify_units":
                    effective_progress = not (
                        isinstance(data, dict) and data.get("result_invalidated") is False
                    )
                else:
                    effective_progress = True
                if name == "classify_units" and isinstance(self.client, LocalTools):
                    assert self.booklet is not None
                    ledger = self.store.read_artifact(self._bound_task(), "units")
                    self.booklet["investigation"], self.booklet["observation_groups"] = investigation(ledger)
                    if data["pending"]:
                        data["next"] = "Only resolve pending_review before extraction"
                    else:
                        self.client.freeze_scope(self.task, coverage.load_record(self.store, self.task))
                        if self.client.trial is not None or self.client.report.exists():
                            data["first_trial"] = await self.client.compare()
                await self._record_tool_commit(name, args, data, effective_progress=effective_progress)
            self.record(actor, name, args=args, seconds=monotonic() - start)
            if automatic:
                if name == "review_evidence":
                    return json.loads(reply.content[0].text)
                return data
            if data is not None:
                if name == "query_primitives" and args.get("kind") == "text" and not detail:
                    data = _text_summary_reply(data)
                elif name == "extract" and "issue_groups" in data:
                    data = review_context.extraction_summary(data)
                elif name == "read_artifact" and args.get("role") == "review_groups" and not detail:
                    data = review_context.group_index(data)
                elif name == "review_evidence" and not detail:
                    data = review_context.evidence_summary(data)
                if not detail and (name in {"extract", "review_evidence"} or args.get("role") == "review_groups"):
                    return json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                return json.dumps(data, ensure_ascii=False)
            blocks = []
            for item in getattr(reply, "content", None) or []:
                kind = getattr(item, "type", None)
                if kind == "image":
                    mime = getattr(item, "mime_type", None) or getattr(item, "mimeType", None) or "image/png"
                    blocks.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{item.data}"}})
                elif kind == "text":
                    value = item.text
                    if name == "review_evidence" and not detail:
                        project = review_context.tile_summary if blocks else review_context.evidence_summary
                        value = json.dumps(project(json.loads(value)), ensure_ascii=False, separators=(",", ":"))
                    blocks.append({"type": "text", "text": value})
            return blocks

    async def reanalysis_reply(self, result, scope):
        """Attach original views to the lead's tool response after the write lock is released."""
        payload = json.loads(result) if isinstance(result, str) else result
        if not isinstance(payload, dict):
            return result
        pending = list(payload.get("invalidations") or [])
        for problem in payload.get("problems") or []:
            if isinstance(problem, dict):
                pending.extend(problem.get("invalidations") or [])
        if not pending:
            return result
        ledger = self.store.read_artifact(self._bound_task(), "units")
        blocks = [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]
        seen = set()
        for item in pending:
            ref = item.get("source_ref") if isinstance(item, dict) else None
            if not isinstance(ref, dict):
                continue
            unit = _reference_unit(ledger, ref)
            bbox = ref.get("bbox")
            key = (unit, json.dumps(bbox))
            if not unit or key in seen:
                continue
            seen.add(key)
            view = await self.invoke("lead", "view_unit", {"unit_id": unit, "bbox": bbox}, scope)
            if isinstance(view, list):
                blocks.extend(view)
            else:
                blocks.append({"type": "text", "text": json.dumps(view, ensure_ascii=False)})
            if len(seen) == 2:
                break
        return blocks

    def _tool(self, role, name, scope):
        spec = self.schemas[name]
        schema = deepcopy(spec.input_schema)
        properties = schema.get("properties", {})
        properties.pop("task_id", None)
        # LangChain reserves config for its own RunnableConfig.
        if "config" in properties:
            properties["extraction_config"] = properties.pop("config")
        if name == "query_primitives":
            properties["detail"] = {
                "type": "boolean",
                "default": False,
                "description": "Return exact MCP primitive records instead of the compact runtime text summary.",
            }
        elif name in {"read_artifact", "review_evidence"}:
            properties["detail"] = {
                "type": "boolean", "default": False,
                "description": "Include full review_groups or review_evidence metadata, including all members.",
            }
        schema["properties"] = properties
        schema["required"] = [
            "extraction_config" if key == "config" else key
            for key in schema.get("required", []) if key != "task_id"
        ]
        schema["additionalProperties"] = False

        async def call(**kwargs):
            if "extraction_config" in kwargs:
                kwargs["config"] = kwargs.pop("extraction_config")
            result = await self.invoke(role, name, kwargs, scope)
            if role == "lead" and name in {"extract", "validate_topology", "commit_candidate"}:
                return await self.reanalysis_reply(result, scope)
            return result

        description = spec.description or name
        if "extraction_config" in properties:
            description = re.sub(r"\bconfig\b", "extraction_config", description)
        if name == "query_primitives":
            description += (
                " For kind='text', this runtime returns a compact columns/records summary keeping all text"
                " from the current MCP page; *_approx coordinate locators are rounded to 0.1. Follow"
                " next_offset and fragment fields unchanged. Use offset=record_offset, limit=record_count"
                " and detail=true for exact original fields."
            )
        return StructuredTool.from_function(coroutine=call, name=name, description=description, args_schema=schema)

    def _string_count_tool(self, scope):
        async def call(**kwargs):
            return await self.invoke("lead", STRING_COUNT_TOOL, kwargs, scope)

        return StructuredTool.from_function(
            coroutine=call,
            name=STRING_COUNT_TOOL,
            description=(
                "Record or revise the whole-booklet expected string count from visible drawing evidence. "
                "Do not derive count from extract, compile, or candidate totals. Reuse an exact non-overlay "
                "view_unit source_ref and provide difference_basis whenever the count changes the external "
                "expected or the previously recorded count. Changing an existing expected count also requires "
                "independent_review_id from independent_review with a matching count and full non-overlay evidence."
            ),
            args_schema=deepcopy(STRING_COUNT_SCHEMA),
        )

    def available(self, role, scope=None):
        if role not in ROLE_TOOLS:
            raise ValueError("Unknown agent role")
        units = self._scope(scope)
        available = [self._tool(role, name, units) for name in sorted(ROLE_TOOLS[role])]
        if role == "lead":
            available.append(self._string_count_tool(units))
        return available

    def _access_review(self, reverse):
        trial = read_json(self.client.report)
        topology = self.store.read_artifact(self._bound_task(), "topology")
        topology.pop("schema_version", None)
        document = self.store.read_artifact(self._bound_task(), "issues")
        if (trial["topology"] != topology
                or document["issues"] != topology["unresolved"]
                or trial["problems"] != self.store.read_artifact(self._bound_task(), "manifest")["unresolved"]):
            return None
        reasons = measured_access_disputes(topology, reverse, trial["problems"])
        if reasons:
            groups = [g["review_group_id"] for g in build_review_groups(document)["groups"]]
            return reasons, groups, topology

    async def _review_access_disputes(self, result):
        review = await self.client.run(self._access_review, result["reverse_check"])
        if not review:
            return result
        reasons, groups, before = review
        refs: dict[Any, list[Any]] = {key: [] for key in reasons}
        page = 1
        while page:
            meta = await self.invoke("lead", "review_evidence", {"groups": groups, "page": page},
                                     self.units, automatic=True)
            if "error" in meta:
                self.gaps = [{"type": "review_evidence", "detail": meta["error"]}]
                return result
            if meta["overview_tiles"]:
                return result
            for tile in meta["tiles"]:
                for key in tile["issue_ids"]:
                    refs[key].append(tile["source_ref"])
            page = meta["next_page"]
        corrections = [dict(type="unresolved", issue_id=key, checked_refs=refs[key], reason=reason)
                       for key, reason in reasons.items()]
        reviewed = await self.invoke("lead", "extract", {"config": {"corrections": corrections}},
                                     self.units, automatic=True)
        if "error" in reviewed:
            self.gaps = [{"type": "extract", "detail": reviewed["error"]}]
            return result
        after = await self.client.run(self.store.read_artifact, self.task, "topology")
        if (reviewed["status"] == "completed_with_unresolved" and not reviewed["open_issues"]
                and reviewed["unresolved_issues"] == result["open_issues"] == len(reasons)
                and reviewed["reverse_check"] == result["reverse_check"]
                and reviewed["topology_summary"] == result["topology_summary"]
                and all(after[k] == before[k] for k in ("modules", "strings", "devices", "connection_observations"))
                and after["relations"]["series"] == before["relations"]["series"]
                and {i["issue_id"] for i in after["unresolved"] if i["status"] == "unresolved"} == reasons.keys()):
            self.gaps = []
        else:
            self.gaps = [{"type": "access_review", "detail": "接入表未决登记前后的拓扑或问题范围发生变化。"}]
        return reviewed

    async def extract_automatically(self) -> dict:
        """Save the working draft before model calls. Only a complete scope can enter release checks."""
        booklet_state = self.booklet or {}
        investigation_state = booklet_state.get("investigation") or {}
        trial = None if investigation_state.get("pending") else await self.client.compare(wait=True)
        result = await self.invoke("lead", "extract", {}, self.units, automatic=True)
        if "error" in result:
            return result
        if trial is None:
            return {"status": result["status"]}
        reverse = result["reverse_check"]
        summary = result["topology_summary"]
        scope_gaps = {k: trial[k][:8] for k in ("outside_scope", "not_measured", "access_outside_scope",
                                                "access_not_measured", "wiring_review") if trial[k]}
        measured = trial["summary"]
        count = reverse["strings"]
        trial_agrees = (not scope_gaps and measured
                        and all(measured[k] == summary[k] for k in ("module_count", "string_count")))
        all_bound = (count > 0 and count == reverse["membership_supported"] == reverse["label_bindings_supported"]
                     and not reverse["unmatched_modules"] and result["module_check"]["consistent"] is not False)
        if trial_agrees and all_bound:
            if (not trial["problem_count"] and result["status"] in {"completed", "completed_with_unresolved"}
                    and not result["open_issues"] and not result["unresolved_issues"]):
                self.gaps = []
            elif (trial["problem_count"] and reverse.get("verified_access_views") and result["open_issues"]
                  and isinstance(self.client, LocalTools) and summary["assigned_module_count"] == summary["module_count"]):
                result = await self._review_access_disputes(result)
                reverse = result["reverse_check"]
                count = reverse["strings"]
        return dict(status=result["status"], strings=count, membership_supported=reverse["membership_supported"],
                    label_bindings_supported=reverse["label_bindings_supported"],
                    review=review_context.review_summary(result["review"]),
                    trial_scope=scope_gaps, trial_problems=trial["problem_groups"], measured=measured,
                    delivery_problems=self.gaps[:3])

    @boundary_adapter
    async def request_delivery(self, decision: str, *, automatic: bool = False) -> dict:
        """Submit the current station for release with the reasoning behind its selection. Correct any gaps returned."""
        actor = "runtime" if automatic else "lead"
        async with self.lock:
            if self.task is None:
                return {"error": "Task is not bound"}
            if self.delivery:
                return {"accepted": self.delivery.version}
            if self.settings._fact_parent:
                return {"count": 1, "problems": [{"type": "revision_requires_drawing_facts"}]}
            evidence = {}
            if self.require_model_confirmation:
                try:
                    evidence = await asyncio.to_thread(confirmations.delivery_evidence, self.store, self.task)
                except (OSError, TypeError, ValueError, KeyError) as exc:
                    self.gaps = [{
                        "type": ("model_relation_confirmation_required"
                                 if isinstance(exc, confirmations.RelationConfirmationError)
                                 else "model_confirmation_required"),
                        "detail": str(exc)[:1000],
                    }]
                    self.record(actor, "request_delivery", decision=decision, problems=1)
                    await self._aprog("correcting", {"gaps": self.gaps[:20]})
                    return {"count": 1, "problems": self.gaps[:20]}
            if self._task_frozen():
                accepted, problems = await asyncio.to_thread(
                    recover_delivery, self.root, self.task, self.expected, self.settings,
                    require_model_confirmation=self.require_model_confirmation,
                )
                if accepted is None:
                    return {"error": "Task is frozen; accepted delivery is unavailable", "problems": problems}
                self.delivery = accepted
                return {"accepted": accepted.version}
            if not isinstance(decision, str) or not decision.strip() or not self.receipt.exists():
                return {"error": "Select a working station using extract or commit_candidate and explain the decision"}
            try:
                receipt = read_json(self.receipt)
                if not isinstance(receipt, dict):
                    raise ValueError("Selection receipt must be an object")
                current_digest = coverage.selection_digest(self.store, self.task)
            except (OSError, ValueError, TypeError) as exc:
                self.gaps = [{"type": "selection", "detail": str(exc)[:500]}]
                self.record(actor, "request_delivery", decision=decision, problems=1)
                await self._aprog("correcting", {"gaps": self.gaps[:20]})
                return {"count": 1, "problems": self.gaps[:20]}
            if receipt.get("string_count_digest") != current_digest:
                self.gaps = [{
                    "type": "stale_selection",
                    "detail": (
                        "String count expectation changed after the working station was selected; "
                        "run extract or commit_candidate again before requesting delivery."
                    ),
                }]
                self.record(actor, "request_delivery", decision=decision, problems=1)
                await self._aprog("correcting", {"gaps": self.gaps[:20]})
                return {"count": 1, "problems": self.gaps[:20]}
            try:
                plan = await asyncio.to_thread(tools.prepare_plan, self.store, self.task)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                self.gaps = [{"type": "stale_version", "detail": str(exc)[:500]}]
                self.record(actor, "request_delivery", decision=decision, problems=1)
                await self._aprog("correcting", {"gaps": self.gaps[:20]})
                return {"count": 1, "problems": self.gaps[:20]}
            invalidations = getattr(plan, "invalidations", None)
            if invalidations:
                values = invalidations if isinstance(invalidations, list) else [invalidations]
                self.gaps = [{
                    "type": "revision_invalidations",
                    "count": len(values),
                    "invalidations": values[:10],
                    "detail": "Resolved revision invalidations are required before delivery.",
                }]
                self.record(actor, "request_delivery", decision=decision, problems=1)
                await self._aprog("correcting", {"gaps": self.gaps[:20]})
                return {"count": 1, "problems": self.gaps[:20]}
            await self._aprog("validating", {})
            provenance = {
                **receipt,
                **evidence,
                "model": None if automatic else self.settings.vlm_model,
                "rules": DELIVERY_RULES_VERSION,
            }
            delivery = None
            try:
                review = await asyncio.to_thread(inspect_delivery, self.store, self.task, self.expected,
                                                 decision, provenance)
                delivery = review.delivery
                self.gaps = review.problems
            except DELIVERY_BOUNDARY_ERRORS as exc:
                self.gaps = [{"type": "validation_error", "detail": str(exc)[:1000]}]
            self.record(actor, "request_delivery", decision=decision, problems=len(self.gaps))
            if delivery is not None:
                return await self._accept(delivery)
            await self._aprog("correcting", {"gaps": self.gaps[:20]})
            return {"count": len(self.gaps), "problems": self.gaps[:20]}

    async def _accept(self, delivery):
        try:
            write_json_atomic(self.root / "accepted.json", delivery.model_dump(mode="json"))
        except _PERSISTENCE_ERRORS as exc:
            raise WorkspacePersistenceError("Accepted delivery save failed") from exc
        publication = {"task_id": self.task, "version": delivery.version, "accepted_at": time()}
        await self._commit_workspace(status="validating", detail={"publication": publication})
        self.delivery = delivery
        return {"accepted": delivery.version}

    async def submit_facts(self, raw, review_id, replay_id):
        from .fact_baseline import fact_delivery

        async with self.lock:
            if self.delivery:
                return {"accepted": self.delivery.version}
            delivery = await asyncio.to_thread(fact_delivery, self.store, self._bound_task(), self.expected,
                                               raw, review_id, replay_id, settings=self.settings)
            return await self._accept(delivery)
