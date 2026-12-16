"""Bind MCP calls to one booklet and expose only the tools allowed for each role."""

import asyncio
from copy import deepcopy
import json
from pathlib import Path
import re
import sys
from time import monotonic

from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError
from langchain_core.tools import StructuredTool
from opentelemetry import trace

from pv_topology import tools
from pv_topology.workspace.io import read_json, write_json_atomic

from .delivery import inspect_delivery
from .sandbox import analyze


ORIGINAL = {"view_unit", "query_primitives", "calibrate_region"}
ANALYSIS = ORIGINAL | {"plan_regions", "trial_regions", "read_trial", "trial_glyphs",
                       "merge_regions", "match_access", "compile_topology", "validate_topology", "read_candidate"}
LEAD = ANALYSIS | {"classify_units", "extract", "commit_candidate", "read_artifact"}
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
})
ARTIFACTS = {"units", "discovery", "manifest", "topology", "issues", "labels", "result", "corrections",
             "glyphs", "skill"}
ANALYSIS_ARTIFACTS = {"topology", "manifest", "issues"}
CONFIG_TOOLS = {"plan_regions", "trial_regions", "merge_regions", "extract"}
_SELECTION_TOOLS = frozenset({"extract", "commit_candidate"})
_PROGRESS_DETAIL_KEYS = ("coverage", "open_issues", "topology_summary", "region_results")
# ToolErrorMiddleware shows these exception types to the model as retryable tool errors.
# Workspace persistence failures must instead abort the execution attempt.
_MODEL_TOOL_ERRORS = (ValueError, TypeError, TimeoutError, ConnectionError, OSError)
TRACER = trace.get_tracer(__name__)

_TASK_ID = re.compile(r"[0-9a-f]{32}")
_REGION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")
_SECRET_KEY = re.compile(r"(api[_-]?key|token|secret|password|credential|authorization)", re.I)


class WorkspacePersistenceError(RuntimeError):
    """A tool's workspace state could not be persisted before returning to the model."""


def client_for(root: Path):
    return Client(StdioTransport(sys.executable, ["-B", "-m", "pv_topology.interfaces.mcp_server", "--professional"],
                                 cwd=str(Path(root).resolve()), keep_alive=False), timeout=600)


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


class Gateway:
    def __init__(self, root, client, settings, expected, progress):
        self.root = Path(root).resolve()
        self.store = tools.TaskStore(self.root)
        self.client = client
        self.settings = settings
        self.expected = expected
        self.progress = progress
        self.lock = asyncio.Lock()
        self.delivery = None
        self.gaps = []
        self.schemas = {}
        self.booklet = None
        self.task = None
        self.units = set()
        self.receipt = self.root / "selection.json"
        self.revision_path = self.root / "workspace_revision.json"
        self.revision = self._initial_revision()

    def _initial_revision(self):
        if not self.revision_path.exists():
            return 0
        data = read_json(self.revision_path)
        revision = data.get("revision") if isinstance(data, dict) else None
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            raise ValueError("workspace_revision.json must contain a nonnegative integer revision")
        return revision

    def _progress(self, status, data):
        try:
            self.progress(status, data)
        except _MODEL_TOOL_ERRORS as exc:
            raise WorkspacePersistenceError("Workspace progress save failed") from exc

    def _commit_workspace(self, *, status="running", detail=None):
        revision = self.revision + 1
        try:
            write_json_atomic(self.revision_path, {"revision": revision})
        except _MODEL_TOOL_ERRORS as exc:
            raise WorkspacePersistenceError("Workspace revision save failed") from exc
        self.revision = revision
        payload = dict(detail or {})
        payload["workspace_revision"] = revision
        self._progress(status, payload)

    def _record_tool_commit(self, name, args, data):
        try:
            if name in _SELECTION_TOOLS and isinstance(data, dict):
                write_json_atomic(self.receipt, {"tool": name, "candidate": args.get("candidate_id")})
            elif name == "classify_units" and isinstance(data, dict) and data.get("result_invalidated"):
                self.receipt.unlink(missing_ok=True)
        except _MODEL_TOOL_ERRORS as exc:
            raise WorkspacePersistenceError("Workspace receipt save failed") from exc
        detail = {}
        if name in _SELECTION_TOOLS and isinstance(data, dict):
            detail = {key: data[key] for key in _PROGRESS_DETAIL_KEYS if key in data}
        self._commit_workspace(status="running", detail=detail)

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

    @staticmethod
    def _booklet_source(booklet, root):
        source = booklet.get("source")
        if not isinstance(source, str) or not source:
            raise ValueError("Saved booklet has no source")
        path = Path(source)
        return (root / path).resolve() if not path.is_absolute() else path.resolve()

    async def bind(self, source, references):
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
                if self._booklet_source(booklet, self.root) != source_path:
                    raise ValueError("Saved booklet belongs to a different source")
                inventory = booklet.get("inventory") or {}
                source_ids = inventory.get("source_ids") if isinstance(inventory, dict) else None
                if isinstance(source_ids, list) and set(source_ids) != {"main", *names}:
                    raise ValueError("Saved booklet references do not match the task inputs")
            else:
                result = await self.client.call_tool("discover", {
                    "source": str(source_name), "reference_sources": {name: references[name] for name in names},
                })
                if getattr(result, "is_error", False):
                    raise ValueError(_reply_error(result))
                booklet = _document(result)
                if not isinstance(booklet, dict) or not booklet.get("task_id"):
                    raise ValueError("Missing booklet identity in discovery response")

            task_id = booklet.get("task_id")
            if not isinstance(task_id, str) or not _TASK_ID.fullmatch(task_id):
                raise ValueError("Invalid booklet task identity")
            self.store.task_directory(task_id)
            entries = booklet.get("units")
            if not isinstance(entries, list) or any(
                    not isinstance(entry, dict) or not isinstance(entry.get("unit_id"), str) for entry in entries):
                raise ValueError("Saved booklet has invalid unit records")
            self.booklet = booklet
            self.task = task_id
            self.units = {entry["unit_id"] for entry in entries}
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

    def _plan(self, config=None):
        return tools.plan_regions(self.store, self.task, config)

    def _region_units(self, config=None):
        plan = self._plan(config)
        return {region["region_id"]: region["unit_id"] for region in plan.get("regions") or []}

    def _trial_unit(self, trial_id, region_id):
        if not isinstance(trial_id, str) or not _TASK_ID.fullmatch(trial_id):
            raise ValueError("Invalid trial id")
        if not isinstance(region_id, str) or not _REGION_ID.fullmatch(region_id):
            raise ValueError("Invalid region id")
        path = self.store.task_directory(self.task) / "trials" / trial_id / "regions" / region_id / "extraction.json"
        if not path.is_file():
            raise ValueError("Unknown trial or region")
        unit_id = (read_json(path).get("region") or {}).get("unit_id")
        if unit_id not in self.units:
            raise ValueError("Trial region is outside the task")
        return unit_id

    def _candidate_units(self, candidate_id):
        if not isinstance(candidate_id, str) or not _TASK_ID.fullmatch(candidate_id):
            raise ValueError("Invalid candidate id")
        path = self.store.task_directory(self.task) / "candidates" / candidate_id / "inputs.json"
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
        elif name == "merge_regions":
            selections = args.get("selections")
            if not isinstance(selections, dict):
                raise ValueError("selections must map region ids to trial ids")
            mapping = self._region_units(args.get("config"))
            if any(mapping.get(region_id) not in units for region_id in selections):
                raise ValueError("Candidate region outside assigned scope")
        elif name in {"match_access", "compile_topology", "validate_topology", "read_candidate"}:
            if not self._candidate_units(args.get("candidate_id")) <= units:
                raise ValueError("Candidate outside assigned scope")

    def _authorize(self, role, name, args, scope):
        allowed = ROLE_TOOLS.get(role)
        if allowed is None:
            raise ValueError("Unknown agent role")
        if name not in allowed or "task_id" in args:
            raise ValueError("Tool or task outside assigned scope")
        units = self._scope(scope)
        if name in ORIGINAL:
            requested = args.get("unit_id")
            requested = requested if isinstance(requested, list) else [requested]
            if any(unit not in units for unit in requested) or (role == "reviewer" and args.get("overlay")):
                raise ValueError("Only assigned original views are available")
        if name == "read_artifact" and args.get("role", "topology") not in ARTIFACTS:
            raise ValueError("Artifact outside assigned scope")
        config = args.get("config") if name in CONFIG_TOOLS else None
        if config is not None and not isinstance(config, dict):
            raise ValueError("config must be an object")
        if isinstance(config, dict) and (config.get("mode") == "manual_pdf" or "manifest" in config):
            raise ValueError("Use measured regions and evidence-backed corrections")
        if self.delivery:
            raise ValueError("Delivery version already frozen")
        if name in ANALYSIS and units != self.units:
            self._authorize_analysis(name, args, units)
        return units

    def _filter_plan(self, data, units):
        if not isinstance(data, dict):
            return data
        filtered = dict(data)
        regions = data.get("regions") if isinstance(data.get("regions"), list) else []
        filtered["regions"] = [region for region in regions
                               if isinstance(region, dict) and region.get("unit_id") in units]
        if isinstance(data.get("pending_units"), list):
            filtered["pending_units"] = [unit for unit in data["pending_units"] if unit in units]
        if isinstance(data.get("duplicates"), list):
            allowed_regions = {region.get("region_id") for region in regions
                               if isinstance(region, dict) and region.get("unit_id") in units}
            ledger = self.store.read_artifact(self.task, "units")
            for unit_id in units:
                decision = (ledger.get("decisions") or {}).get(unit_id) or {}
                for region in decision.get("regions") or []:
                    if isinstance(region, dict) and region.get("region_id"):
                        allowed_regions.add(region["region_id"])
            filtered["duplicates"] = [item for item in data["duplicates"]
                                       if item in units or item in allowed_regions]
        return filtered

    async def invoke(self, role, name, args, scope):
        async with self.lock:
            start = monotonic()
            if args is None:
                args = {}
            if not isinstance(args, dict):
                self.record(role, name, error="TypeError")
                return {"error": "Tool arguments must be an object"}
            try:
                units = self._authorize(role, name, args, scope)
                params = {**args, "task_id": self.task}
                Draft202012Validator(self.schemas[name].input_schema).validate(params)
            except (ValueError, TypeError, KeyError, OSError, ValidationError) as exc:
                self.record(role, name, error=type(exc).__name__)
                return {"error": str(exc)[:1500]}

            if name not in WRITE_TOOLS:
                self._progress("running", {})
            try:
                reply = await self.client.call_tool(name, params)
                if getattr(reply, "is_error", False):
                    raise ToolError(_reply_error(reply))
                data = _document(reply)
            except Exception as exc:
                self.record(role, name, error=type(exc).__name__)
                return {"error": str(exc)[:1500]}

            if name == "plan_regions" and units != self.units:
                data = self._filter_plan(data, units)
            if name in WRITE_TOOLS:
                self._record_tool_commit(name, args, data)
            self.record(role, name, args=args, seconds=monotonic() - start)
            if data is not None:
                return json.dumps(data, ensure_ascii=False)
            blocks = []
            for item in getattr(reply, "content", None) or []:
                kind = getattr(item, "type", None)
                if kind == "image":
                    mime = getattr(item, "mime_type", None) or getattr(item, "mimeType", None) or "image/png"
                    blocks.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{item.data}"}})
                elif kind == "text":
                    blocks.append({"type": "text", "text": item.text})
            return blocks

    def _tool(self, role, name, scope):
        spec = self.schemas[name]
        schema = deepcopy(spec.input_schema)
        properties = schema.get("properties", {})
        properties.pop("task_id", None)
        # LangChain reserves config for its own RunnableConfig.
        if "config" in properties:
            properties["extraction_config"] = properties.pop("config")
        schema["properties"] = properties
        schema["required"] = [
            "extraction_config" if key == "config" else key
            for key in schema.get("required", []) if key != "task_id"
        ]
        schema["additionalProperties"] = False

        async def call(**kwargs):
            if "extraction_config" in kwargs:
                kwargs["config"] = kwargs.pop("extraction_config")
            return await self.invoke(role, name, kwargs, scope)

        description = spec.description or name
        if "extraction_config" in properties:
            description = re.sub(r"\bconfig\b", "extraction_config", description)
        return StructuredTool.from_function(coroutine=call, name=name, description=description, args_schema=schema)

    def available(self, role, scope=None):
        if role not in ROLE_TOOLS:
            raise ValueError("Unknown agent role")
        units = self._scope(scope)
        return [self._tool(role, name, units) for name in sorted(ROLE_TOOLS[role])]

    async def run_python(self, code: str, data: dict, artifacts: list[str] | None = None) -> dict:
        """Execute Python in OpenSandbox. Read /tmp/input.json with data and optional topology/manifest/issues."""
        async with self.lock:
            if not isinstance(code, str) or not code.strip():
                self.record("lead", "run_python", error="ValueError")
                return {"error": "code must be non-empty text"}
            if not isinstance(data, dict):
                self.record("lead", "run_python", error="TypeError")
                return {"error": "data must be an object"}
            if artifacts is not None and (not isinstance(artifacts, list)
                                          or not all(isinstance(role, str) for role in artifacts)):
                self.record("lead", "run_python", error="TypeError")
                return {"error": "artifacts must be a list of artifact names"}
            inputs = {"data": data}
            self._progress("running", {})
            try:
                with self.store.lock(self.task):
                    for role in artifacts or []:
                        if role not in ANALYSIS_ARTIFACTS:
                            raise ValueError("Unsupported artifact")
                        inputs[role] = self.store.read_artifact(self.task, role)
            except (ValueError, OSError) as exc:
                self.record("lead", "run_python", error=type(exc).__name__)
                return {"error": str(exc)[:500]}
        try:
            result = await analyze(self.root, self.settings, code, inputs)
        except Exception as exc:
            result = {"error": type(exc).__name__}
        async with self.lock:
            if isinstance(result, dict) and result.get("experiment"):
                self._commit_workspace(status="running")
            audit = {key: result.get(key) for key in ("experiment", "exit_code", "inputs", "script", "error")
                     if result.get(key) is not None}
            self.record("lead", "run_python", **audit)
        return result

    async def request_delivery(self, decision: str) -> dict:
        """Submit the current station for release with the reasoning behind its selection. Correct any gaps returned."""
        async with self.lock:
            if self.delivery:
                return {"accepted": self.delivery.version}
            if not isinstance(decision, str) or not decision.strip() or not self.receipt.exists():
                return {"error": "Select a working station using extract or commit_candidate and explain the decision"}
            self._progress("validating", {})
            provenance = {**read_json(self.receipt), "model": self.settings.vlm_model, "rules": 1}
            try:
                review = await asyncio.to_thread(inspect_delivery, self.store, self.task, self.expected,
                                                 decision, provenance)
                self.delivery = review.delivery
                self.gaps = review.problems
            except Exception as exc:
                self.gaps = [{"type": "validation_error", "detail": str(exc)[:1000]}]
            self.record("lead", "request_delivery", decision=decision, problems=len(self.gaps))
            if self.delivery:
                try:
                    write_json_atomic(self.root / "accepted.json", self.delivery.model_dump(mode="json"))
                except _MODEL_TOOL_ERRORS as exc:
                    raise WorkspacePersistenceError("Accepted delivery save failed") from exc
                self._commit_workspace(status="validating")
                return {"accepted": self.delivery.version}
            self._progress("correcting", {"gaps": self.gaps[:20]})
            return {"count": len(self.gaps), "problems": self.gaps[:20]}
