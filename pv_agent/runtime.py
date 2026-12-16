"""Deep Agents runtime for autonomous booklet extraction and independent review."""

from __future__ import annotations

from contextlib import nullcontext
import json
import logging
from pathlib import Path
import threading
from time import monotonic
from typing import Any, Literal, TypedDict

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from deepagents.backends.utils import create_file_data
from deepagents.middleware.filesystem import FilesystemMiddleware, FilesystemPermission
from deepagents.middleware.subagents import SubAgent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRetryMiddleware,
    ToolCallLimitMiddleware,
    ToolErrorMiddleware,
    ToolRetryMiddleware,
)
from langchain.agents.middleware.model_call_limit import ModelCallLimitExceededError
from langchain.agents.middleware.tool_call_limit import ToolCallLimitExceededError
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphRecursionError
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ConfigDict, Field
from typing_extensions import NotRequired

from .delivery import Delivery, Review
from .gateway import Gateway, client_for
from .model import build_model
from .settings import AgentSettings


logger = logging.getLogger(__name__)
TRACER = trace.get_tracer(__name__)
SKILLS_ROOT = Path(__file__).resolve().parent / "skills"
SKILL_SOURCE = "/skills/"

GENERAL_READ_TOOLS = frozenset({
    "view_unit",
    "query_primitives",
    "calibrate_region",
    "plan_regions",
    "read_trial",
    "trial_glyphs",
    "read_candidate",
})
DELIVERY_ARTIFACTS = (
    "task.json",
    "units.json",
    "discovery.json",
    "corrections.json",
    "result/result.json",
    "result/topology.json",
    "result/issues.json",
    "result/manifest.json",
    "result/label_candidates.json",
)

LEAD_PROMPT = """你是整册光伏电气拓扑任务的主智能体，对全册覆盖和逐串拓扑准确性负责。

以本册原图、本次指定参考图和本次分析结果为准。你可以自主决定查看顺序、区域划分、试验参数、何时复核以及采纳哪个版本；不要依赖固定流水线，也不要猜测未查看的内容。

工作规则：
1. 先读取技能库中的 pv-booklet 技能，并查看专业工具返回的范围与证据。需要完整参数规范时调用 read_artifact(role="skill")。
2. 用原图确认页面、图框和逐串接线；文字与图面冲突时保留两者及位置。成员顺序缺证时保留缺口，不能补造相邻边。
3. 仅主智能体可以调用 classify_units、extract、commit_candidate、run_python 和 request_delivery。按需通过 task 创建只读调查或专项分析子智能体，每次必须显式指定本次授权的 unit_ids；子智能体不继承主稿、候选或历史。汇总后记录采纳或排除依据。
4. 独立复核调用 independent_review(unit_ids=[...])。只传结构化单元标识，不要把候选、预测或分析结论传给它；收到独立观察后自行对照。
5. 工具返回错误、校验问题或超时后读取具体失败信息，修正范围或参数并重试。保留失败调查记录，不要静默跳过。
6. 完成提取或候选验证后调用 request_delivery(decision=...)。若返回 problems，按问题位置继续调查、修正并重新申请；不要声称未通过校验的版本已交付。
7. 不要尝试读取其他任务、宿主凭据或未授权路径。"""

GENERAL_PROMPT = """你是只读调查子智能体，只查看分配任务所需的本册原图和已有只读证据。
你可以使用 view_unit、query_primitives、calibrate_region、plan_regions、read_trial、trial_glyphs 和 read_candidate。
不得修改文件、试验、分类、拓扑或交付状态，不得创建候选。返回直接观察、证据位置、备选解释和缺口。"""

ANALYST_PROMPT = """你是专项分析子智能体，在授权范围内准备和比较隔离试验，核查接入表与原图对应关系。
只操作授权任务和指定单元范围，不修改共享分类或最终结果，不申请交付。返回发现、测量值、候选解释和证据位置。"""

REVIEWER_PROMPT = """你是独立复核子智能体。只根据本册原图和本次结构化单元范围独立取证。
你没有主智能体的历史、候选、叠加图或预测；不要询问或推测主智能体结论。
逐项报告你直接从原图观察到的内容、不确定处和原图位置；没有直接证据时明确说明。"""

CONTINUE_PROMPT = (
    "继续本册任务。检查当前工作结果和尚存缺口，按需调查、纠正或复核，"
    "完成时调用 request_delivery(decision=...)。不要重复已经确认的无关调查。"
)


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RunPythonInput(_StrictModel):
    code: str = Field(min_length=1, description="要执行的 Python 分析脚本；在隔离沙箱中运行")
    data: dict[str, Any] = Field(default_factory=dict, description="只读合成或分析数据，写入 /tmp/input.json 的 data 字段")
    artifacts: list[Literal["topology", "manifest", "issues"]] | None = Field(
        default=None, description="额外以只读方式传给沙箱的工作产物类型"
    )


class RequestDeliveryInput(_StrictModel):
    decision: str = Field(min_length=1, description="选择当前工作版本并申请确定性交付校验的理由")


class TaskDelegationInput(_StrictModel):
    description: str = Field(min_length=1, description="交给子智能体的具体调查或专项分析任务")
    subagent_type: Literal["general-purpose", "analyst"] = Field(
        description="general-purpose 为只读调查，analyst 为受限专项分析"
    )
    unit_ids: list[str] = Field(
        min_length=1,
        description="本次委派明确授权的结构化单元标识列表；子智能体只能访问这些单元",
    )


class IndependentReviewInput(_StrictModel):
    unit_ids: list[str] = Field(min_length=1, description="需要独立查看的结构化单元标识列表")


class _WorkspaceRevisionState(TypedDict):
    workspace_revision: NotRequired[int]


class _SubagentReplacementMiddleware(AgentMiddleware[Any, Any, Any]):
    """Replace Deep Agents' built-in task tool with an explicitly scoped implementation."""

    def __init__(self, tools: list[Any] | None = None) -> None:
        self.tools = list(tools or [])

    @property
    def name(self) -> str:
        return "SubAgentMiddleware"


class _WorkspaceRevisionMiddleware(AgentMiddleware[_WorkspaceRevisionState, Any, Any]):
    """Persist the workspace revision in every checkpoint before each model call."""

    state_schema = _WorkspaceRevisionState

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def _update(self, state: dict[str, Any]) -> dict[str, int] | None:
        current = _workspace_revision(self.root)
        value = 0 if current is None else current
        if state.get("workspace_revision") == value:
            return None
        return {"workspace_revision": value}

    def before_model(self, state: dict[str, Any], runtime: Any) -> dict[str, int] | None:
        return self._update(state)

    async def abefore_model(self, state: dict[str, Any], runtime: Any) -> dict[str, int] | None:
        return self._update(state)


class AgentAudit:
    """Append compact, secret-free runtime audit events to the task workspace."""

    def __init__(self, root: Path) -> None:
        self.path = Path(root) / "actions.jsonl"
        self._lock = threading.Lock()

    def record(self, role: str, name: str, **data: Any) -> None:
        event = {"role": role, "tool": name, **data}
        line = json.dumps(event, ensure_ascii=False, default=str) + "\n"
        with self._lock:
            with self.path.open("a", encoding="utf-8") as stream:
                stream.write(line)


def _usage_counts(response: Any) -> dict[str, int]:
    counts: dict[str, int] = {}
    output = getattr(response, "llm_output", None) or {}
    usage = output.get("token_usage") or output.get("usage") or {}
    if isinstance(usage, dict):
        mapping = (
            ("input_tokens", ("prompt_tokens", "input_tokens")),
            ("output_tokens", ("completion_tokens", "output_tokens")),
            ("total_tokens", ("total_tokens",)),
        )
        for name, keys in mapping:
            for key in keys:
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                    counts[name] = value
                    break
    if not counts:
        for generations in getattr(response, "generations", ()) or ():
            for generation in generations:
                message = getattr(generation, "message", None)
                metadata = getattr(message, "usage_metadata", None) or {}
                if isinstance(metadata, dict):
                    for name in ("input_tokens", "output_tokens", "total_tokens"):
                        value = metadata.get(name)
                        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
                            counts[name] = value
                if counts:
                    return counts
    return counts


class _ModelAuditCallback(BaseCallbackHandler):
    """Record model timing/token usage and optional OTel spans without prompting data."""

    def __init__(self, audit: AgentAudit, model_name: str, *, otel_enabled: bool) -> None:
        super().__init__()
        self.audit = audit
        self.model_name = model_name
        self.otel_enabled = otel_enabled
        self._lock = threading.Lock()
        self._started: dict[Any, float] = {}
        self._spans: dict[Any, Any] = {}

    def _start(self, run_id: Any) -> None:
        with self._lock:
            if run_id in self._started:
                return
            self._started[run_id] = monotonic()
            if self.otel_enabled:
                span = TRACER.start_span("pv.model.call")
                span.set_attribute("pv.model", self.model_name)
                self._spans[run_id] = span

    def on_chat_model_start(self, serialized: dict[str, Any], messages: list[list[BaseMessage]], *, run_id: Any, **kwargs: Any) -> None:
        self._start(run_id)

    def on_llm_start(self, serialized: dict[str, Any], prompts: list[str], *, run_id: Any, **kwargs: Any) -> None:
        self._start(run_id)

    def _finish(self, run_id: Any, *, error: Exception | None = None, response: Any = None) -> None:
        with self._lock:
            started = self._started.pop(run_id, None)
            span = self._spans.pop(run_id, None)
        if started is None:
            return
        seconds = round(monotonic() - started, 3)
        if error is not None:
            self.audit.record("runtime", "model_error", model=self.model_name, error=type(error).__name__, seconds=seconds)
            if span is not None:
                span.set_status(Status(StatusCode.ERROR))
                span.record_exception(error)
                span.end()
            return
        usage = _usage_counts(response) if response is not None else {}
        self.audit.record("runtime", "model_call", model=self.model_name, seconds=seconds, **usage)
        if span is not None:
            for key, value in usage.items():
                span.set_attribute(f"pv.{key}", value)
            span.set_attribute("pv.duration_ms", int(seconds * 1000))
            span.set_status(Status(StatusCode.OK))
            span.end()

    def on_llm_end(self, response: Any, *, run_id: Any, **kwargs: Any) -> None:
        self._finish(run_id, response=response)

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        exception = error if isinstance(error, Exception) else RuntimeError(type(error).__name__)
        self._finish(run_id, error=exception)


def _telemetry(
    settings: AgentSettings,
    audit: AgentAudit,
) -> tuple[list[BaseCallbackHandler], Any | None]:
    callbacks: list[BaseCallbackHandler] = [
        _ModelAuditCallback(audit, settings.vlm_model, otel_enabled=settings.otel_enabled)
    ]
    client: Any | None = None
    if not (settings.langfuse_public_key and settings.langfuse_secret_key):
        return callbacks, client
    try:
        from langfuse import Langfuse
        from langfuse.langchain import CallbackHandler
    except ImportError:
        audit.record("runtime", "telemetry_unavailable", backend="langfuse")
        return callbacks, client
    try:
        client = Langfuse(
            public_key=settings.langfuse_public_key,
            secret_key=settings.langfuse_secret_key.get_secret_value(),
            host=settings.langfuse_host or None,
        )
        callbacks.append(CallbackHandler(public_key=settings.langfuse_public_key))
        audit.record("runtime", "telemetry_enabled", backend="langfuse")
    except Exception as exc:  # telemetry must not prevent the extraction run
        audit.record("runtime", "telemetry_error", backend="langfuse", error=type(exc).__name__)
        client = None
    return callbacks, client


def _close_telemetry(client: Any | None, audit: AgentAudit) -> None:
    if client is None:
        return
    for name in ("flush", "shutdown"):
        method = getattr(client, name, None)
        if method is None:
            continue
        try:
            method()
        except Exception as exc:
            audit.record("runtime", "telemetry_error", backend="langfuse", operation=name,
                         error=type(exc).__name__)


def _tool_error(exc: Exception, request: Any) -> str | None:
    if isinstance(exc, (ValueError, TypeError, TimeoutError, ConnectionError, OSError)):
        name = request.tool_call.get("name", "tool")
        detail = str(exc).strip().replace("\n", " ")[:800]
        return f"{name} 调用失败（{type(exc).__name__}）：{detail}。检查参数或输入后重试。"
    return None


def _read_only_permissions() -> list[FilesystemPermission]:
    return [FilesystemPermission(operations=["write"], paths=["/**"], mode="deny")]


def _lead_permissions() -> list[FilesystemPermission]:
    return [FilesystemPermission(operations=["write"], paths=["/blobs/**", "/skills/**"], mode="deny")]


def _backend(root: Path, settings: AgentSettings) -> CompositeBackend:
    blob_backend = FilesystemBackend(
        root_dir=root / "blobs",
        virtual_mode=True,
        max_file_size_mb=settings.max_media_mb,
    )
    return CompositeBackend(default=StateBackend(), routes={"/blobs/": blob_backend})


def _middleware(
    backend: CompositeBackend,
    settings: AgentSettings,
    permissions: list[FilesystemPermission],
) -> list[Any]:
    return [
        FilesystemMiddleware(
            backend=backend,
            offload_binary_content=True,
            permissions=permissions,
        ),
        ToolErrorMiddleware(on_error=_tool_error),
        ToolRetryMiddleware(
            max_retries=settings.tool_retries,
            retry_on=(TimeoutError, ConnectionError, OSError),
            on_failure="error",
        ),
        ToolCallLimitMiddleware(thread_limit=settings.max_tool_calls, exit_behavior="error"),
        ModelCallLimitMiddleware(thread_limit=settings.max_model_calls, exit_behavior="error"),
        ModelRetryMiddleware(max_retries=settings.model_retries, on_failure="continue"),
    ]


def load_skill_files(
    settings: AgentSettings,
    root: Path | None = None,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Load bundled text skills into state files with explicit count and size caps."""
    skill_root = (root or SKILLS_ROOT).resolve()
    files: dict[str, dict[str, Any]] = {}
    warnings: list[str] = []
    if not skill_root.is_dir():
        return files, ["skill directory is missing"]

    skill_files = sorted(path for path in skill_root.rglob("SKILL.md") if path.is_file())
    total_bytes = 0
    loaded_skills = 0
    for skill_file in skill_files:
        if loaded_skills >= settings.skill_max_count:
            warnings.append(f"skill count limit {settings.skill_max_count} reached")
            break
        try:
            resolved = skill_file.resolve()
            relative = resolved.relative_to(skill_root)
        except (OSError, ValueError):
            warnings.append("skill path escapes package directory")
            continue
        raw_skill = skill_file.read_bytes()
        if len(raw_skill) > settings.skill_max_bytes:
            warnings.append(f"{relative.as_posix()} exceeds {settings.skill_max_bytes} bytes")
            continue
        try:
            raw_skill.decode("utf-8")
        except UnicodeDecodeError:
            warnings.append(f"{relative.as_posix()} is not UTF-8")
            continue

        pending: dict[str, dict[str, Any]] = {}
        directory = skill_file.parent.resolve()
        for path in sorted(directory.rglob("*")):
            if not path.is_file():
                continue
            try:
                file_resolved = path.resolve()
                file_relative = file_resolved.relative_to(skill_root)
            except (OSError, ValueError):
                warnings.append("skill file path escapes package directory")
                continue
            raw = path.read_bytes()
            if len(raw) > settings.skill_max_bytes:
                warnings.append(f"{file_relative.as_posix()} exceeds {settings.skill_max_bytes} bytes")
                continue
            if total_bytes + len(raw) > settings.skill_max_bytes * settings.skill_max_count:
                warnings.append("skill total byte limit reached")
                break
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                warnings.append(f"{file_relative.as_posix()} is not UTF-8")
                continue
            total_bytes += len(raw)
            pending[f"{SKILL_SOURCE}{file_relative.as_posix()}"] = create_file_data(text)
        files.update(pending)
        loaded_skills += 1
    return files, warnings


def _request_delivery_tool(gateway: Gateway) -> StructuredTool:
    async def request_delivery(decision: str) -> str:
        result = await gateway.request_delivery(decision)
        return json.dumps(result, ensure_ascii=False)

    return StructuredTool.from_function(
        coroutine=request_delivery,
        name="request_delivery",
        description=(
            "选定当前工作版本并申请服务端确定性交付校验。传入 decision 说明选择理由。"
            "若返回 problems，按问题位置调查或修正后再次调用；只有 accepted 才表示版本已通过校验。"
        ),
        args_schema=RequestDeliveryInput,
    )


def _run_python_tool(gateway: Gateway) -> StructuredTool:
    async def run_python(code: str, data: dict[str, Any], artifacts: list[str] | None = None) -> str:
        result = await gateway.run_python(code, data, artifacts)
        return json.dumps(result, ensure_ascii=False)

    return StructuredTool.from_function(
        coroutine=run_python,
        name="run_python",
        description=(
            "在隔离 OpenSandbox 中运行临时 Python 分析。脚本读取 /tmp/input.json 的 data 字段，"
            "可附带 topology/manifest/issues；脚本输出只作分析，不作为正式拓扑。"
        ),
        args_schema=RunPythonInput,
    )


def booklet_subagents(
    gateway: Gateway,
    settings: AgentSettings,
    model: BaseChatModel,
    backend: CompositeBackend,
) -> list[SubAgent]:
    """Provide a read-only placeholder so SDK never builds a write-capable default GP.

    Actual delegations are constructed per call by ``_delegation_tool`` with an
    explicit ``unit_ids`` scope and a fresh state that contains only the task,
    skill files and scoped tools.
    """
    read_only = _read_only_permissions()
    return [
        {
            "name": "general-purpose",
            "description": "安全占位；实际 task 委派会按本次 unit_ids 创建全新只读子图。",
            "model": model,
            "tools": [],
            "middleware": _middleware(backend, settings, read_only),
            "permissions": read_only,
            "skills": [SKILL_SOURCE],
            "system_prompt": GENERAL_PROMPT,
            "mode": "isolated",
        },
    ]


def _last_ai_text(result: Any) -> str:
    messages = result.get("messages", []) if isinstance(result, dict) else []
    for message in reversed(messages):
        if not isinstance(message, AIMessage):
            continue
        content = message.content
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            text = "\n".join(
                block.get("text", "") for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        else:
            text = ""
        if text.strip():
            return text.strip()
    return ""


def _validated_unit_scope(
    gateway: Gateway,
    settings: AgentSettings,
    unit_ids: list[str],
) -> list[str]:
    if not isinstance(unit_ids, list) or not unit_ids:
        raise ValueError("unit_ids must be a non-empty list")
    if len(set(unit_ids)) != len(unit_ids):
        raise ValueError("unit_ids must not contain duplicates")
    if len(unit_ids) > settings.review_max_units:
        raise ValueError(f"At most {settings.review_max_units} unit_ids may be selected at once")
    unknown = [unit_id for unit_id in unit_ids if unit_id not in gateway.units]
    if unknown:
        raise ValueError(f"Unknown or unauthorized unit_ids: {unknown[:8]}")
    return list(unit_ids)


def _validated_review_scope(gateway: Gateway, settings: AgentSettings, unit_ids: list[str]) -> list[str]:
    return _validated_unit_scope(gateway, settings, unit_ids)


def _workspace_revision(root: Path) -> int | None:
    path = Path(root) / "workspace_revision.json"
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError("workspace_revision.json is not valid JSON") from exc
    revision = payload.get("revision") if isinstance(payload, dict) else None
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        raise ValueError("workspace_revision.json must contain a nonnegative integer revision")
    return revision


def build_scoped_subagent_agent(
    role: Literal["general-purpose", "analyst"],
    scope: list[str],
    gateway: Gateway,
    settings: AgentSettings,
    model: BaseChatModel,
    backend: CompositeBackend,
    skill_files: dict[str, dict[str, Any]],
) -> Any:
    """Build a fresh, non-delegating leaf graph bound to one unit scope."""
    read_only = _read_only_permissions()
    scoped = frozenset(scope)
    available = gateway.available("analyst", scoped)
    if role == "general-purpose":
        tools = [tool for tool in available if tool.name in GENERAL_READ_TOOLS]
        prompt = GENERAL_PROMPT
    else:
        tools = available
        prompt = ANALYST_PROMPT
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=prompt,
        middleware=[*_middleware(backend, settings, read_only), _SubagentReplacementMiddleware()],
        skills=[SKILL_SOURCE] if skill_files else None,
        permissions=read_only,
        backend=backend,
        checkpointer=None,
        name=f"pv-booklet-{role}",
    )


def _delegation_tool(
    gateway: Gateway,
    settings: AgentSettings,
    model: BaseChatModel,
    backend: CompositeBackend,
    skill_files: dict[str, dict[str, Any]],
    callbacks: list[BaseCallbackHandler],
) -> StructuredTool:
    async def task(description: str, subagent_type: str, unit_ids: list[str]) -> str:
        if subagent_type not in {"general-purpose", "analyst"}:
            raise ValueError("Unknown subagent_type")
        scope = _validated_unit_scope(gateway, settings, unit_ids)
        role: Literal["general-purpose", "analyst"] = (
            "general-purpose" if subagent_type == "general-purpose" else "analyst"
        )
        subagent = build_scoped_subagent_agent(
            role,
            scope,
            gateway,
            settings,
            model,
            backend,
            skill_files,
        )
        prompt = (
            "本次委派授权单元（结构化标识）：" + json.dumps(scope, ensure_ascii=False) + "\n"
            "你只收到本次任务、技能和授权范围的工具；没有主智能体草稿、候选、历史或其他结论。"
            "请直接查看授权原图并返回观察、证据位置、备选解释和缺口。\n"
            "委派任务：\n" + description
        )
        result = await subagent.ainvoke(
            {"messages": [HumanMessage(content=prompt)], "files": dict(skill_files)},
            config={
                "recursion_limit": settings.recursion_limit,
                "callbacks": list(callbacks),
                "metadata": {
                    "pv_subagent": role,
                    "pv_unit_scope_size": len(scope),
                },
            },
        )
        observations = _last_ai_text(result)
        if not observations:
            raise ValueError("Scoped subagent returned no observations; retry the task")
        return json.dumps(
            {"subagent_type": role, "unit_ids": scope, "observations": observations},
            ensure_ascii=False,
        )

    return StructuredTool.from_function(
        coroutine=task,
        name="task",
        description=(
            "按需创建全新上下文的子智能体。必须显式提供 subagent_type（general-purpose 只读调查或 "
            "analyst 受限专项分析）以及本次授权的 unit_ids；子智能体不继承主稿或历史，"
            "只获得本次任务、技能和授权范围工具。"
        ),
        args_schema=TaskDelegationInput,
    )


def build_reviewer_agent(
    gateway: Gateway,
    settings: AgentSettings,
    model: BaseChatModel,
    backend: CompositeBackend,
    scope: list[str],
    *,
    skill_files: dict[str, dict[str, Any]] | None = None,
) -> Any:
    """Build a fresh, isolated reviewer graph restricted to reviewer original-view tools."""
    permissions = _read_only_permissions()
    return create_deep_agent(
        model=model,
        tools=gateway.available("reviewer", frozenset(scope)),
        system_prompt=REVIEWER_PROMPT,
        middleware=[*_middleware(backend, settings, permissions), _SubagentReplacementMiddleware()],
        skills=[SKILL_SOURCE] if skill_files else None,
        permissions=permissions,
        backend=backend,
        checkpointer=None,
        name="pv-independent-reviewer",
    )


def _independent_review_tool(
    gateway: Gateway,
    settings: AgentSettings,
    model: BaseChatModel,
    backend: CompositeBackend,
    skill_files: dict[str, dict[str, Any]],
    callbacks: list[BaseCallbackHandler],
) -> StructuredTool:
    async def independent_review(unit_ids: list[str]) -> str:
        scope = _validated_review_scope(gateway, settings, unit_ids)
        reviewer = build_reviewer_agent(
            gateway,
            settings,
            model,
            backend,
            scope,
            skill_files=skill_files,
        )
        prompt = (
            "独立复核范围（结构化单元标识）：" + json.dumps(scope, ensure_ascii=False) + "\n"
            "请从本册原图独立查看上述单元，只报告直接观察、定位、备选解释和证据缺口。"
            "没有附带任何主智能体预判、候选或共享草稿。"
        )
        result = await reviewer.ainvoke(
            {"messages": [HumanMessage(content=prompt)], "files": dict(skill_files)},
            config={
                "recursion_limit": settings.recursion_limit,
                "callbacks": list(callbacks),
                "metadata": {"pv_independent_review": True},
            },
        )
        observations = _last_ai_text(result)
        if not observations:
            raise ValueError("Independent reviewer returned no observations; retry the review")
        return json.dumps({"unit_ids": scope, "observations": observations}, ensure_ascii=False)

    return StructuredTool.from_function(
        coroutine=independent_review,
        name="independent_review",
        description=(
            "启动全新上下文的独立复核子智能体，只接收结构化 unit_ids 列表并仅查看授权原图。"
            "不要传入候选、预测或已有结论；它返回独立观察和证据位置。"
        ),
        args_schema=IndependentReviewInput,
    )


def build_booklet_agent(
    root: Path,
    gateway: Gateway,
    settings: AgentSettings,
    checkpointer: Any | None = None,
    *,
    model: BaseChatModel | None = None,
    callbacks: list[BaseCallbackHandler] | None = None,
    skill_files: dict[str, dict[str, Any]] | None = None,
) -> Any:
    """Build the real Deep Agents lead graph with an explicit model injection point."""
    root = Path(root).resolve()
    active_model = model or build_model(settings)
    backend = _backend(root, settings)
    if skill_files is None:
        skill_files, _warnings = load_skill_files(settings)
    active_callbacks = list(callbacks or [])
    permissions = _lead_permissions()
    tools: list[Any] = list(gateway.available("lead"))
    tools.extend([
        _run_python_tool(gateway),
        _request_delivery_tool(gateway),
        _independent_review_tool(
            gateway,
            settings,
            active_model,
            backend,
            skill_files,
            active_callbacks,
        ),
    ])
    delegation = _delegation_tool(
        gateway,
        settings,
        active_model,
        backend,
        skill_files,
        active_callbacks,
    )
    return create_deep_agent(
        model=active_model,
        tools=tools,
        system_prompt=LEAD_PROMPT,
        middleware=[
            *_middleware(backend, settings, permissions),
            _WorkspaceRevisionMiddleware(root),
            _SubagentReplacementMiddleware([delegation]),
        ],
        subagents=booklet_subagents(gateway, settings, active_model, backend),
        skills=[SKILL_SOURCE] if skill_files else None,
        permissions=permissions,
        backend=backend,
        checkpointer=checkpointer,
        name="pv-booklet-lead",
    )


def _input_path(root: Path, name: str, label: str) -> None:
    if not isinstance(name, str) or not name.strip():
        raise ValueError(f"{label} must be a nonempty relative filename")
    relative = Path(name)
    if relative.is_absolute():
        raise ValueError(f"{label} must be relative to the task workspace")
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as exc:
        raise ValueError(f"{label} escapes the task workspace") from exc
    if not candidate.is_file():
        raise FileNotFoundError(f"{label} is missing: {name}")


def _accepted_delivery(root: Path) -> Delivery | None:
    path = root / "accepted.json"
    if not path.is_file():
        return None
    return Delivery.model_validate(json.loads(path.read_text(encoding="utf-8")))


def _run_config(
    thread_id: str,
    settings: AgentSettings,
    task_id: str,
    callbacks: list[BaseCallbackHandler],
) -> dict[str, Any]:
    return {
        "configurable": {"thread_id": thread_id},
        "recursion_limit": settings.recursion_limit,
        "callbacks": callbacks,
        "metadata": {"pv_task_id": task_id, "pv_model": settings.vlm_model},
    }


def _start_prompt(source: str, references: dict[str, str], expected: int | None) -> str:
    reference_text = json.dumps(references, ensure_ascii=False, sort_keys=True) if references else "无"
    expected_text = str(expected) if expected is not None else "未指定"
    return (
        f"开始整册自主分析。主图文件：{source}；指定参考图：{reference_text}；期望组串数：{expected_text}。"
        "专业工具的任务和工作目录已绑定。先读取技能并规划，再按原图证据调查、提取、复核和申请交付。"
    )


def _cleaned_problems(gaps: list[Any]) -> list[dict[str, Any]]:
    return [dict(item) if isinstance(item, dict) else {"type": "validation_error", "detail": str(item)} for item in gaps]


def _missing_delivery_artifacts(root: Path, task_id: str) -> list[str]:
    task_root = root / "runs" / task_id
    missing = [relative for relative in DELIVERY_ARTIFACTS if not (task_root / relative).is_file()]
    if not (root / "selection.json").is_file():
        missing.append("selection.json")
    return missing


def _recovery_issues(snapshot: Any, root: Path, task_id: str) -> list[dict[str, Any]]:
    if snapshot is None:
        return []
    values = snapshot.values if isinstance(getattr(snapshot, "values", None), dict) else {}
    if not values.get("messages"):
        return []
    issues: list[dict[str, Any]] = []
    stored = values.get("workspace_revision")
    current = _workspace_revision(root)
    current_value = 0 if current is None else current
    if isinstance(stored, bool) or not isinstance(stored, int) or stored < 0:
        issues.append({
            "type": "workspace_revision_missing",
            "current_revision": current_value,
            "detail": "checkpoint does not record a valid workspace_revision",
        })
    elif stored != current_value:
        issues.append({
            "type": "workspace_revision_mismatch",
            "checkpoint_revision": stored,
            "current_revision": current_value,
            "detail": "restored workspace revision differs from the checkpoint",
        })
    missing = _missing_delivery_artifacts(root, task_id)
    if missing:
        issues.append({
            "type": "missing_delivery_artifacts",
            "artifacts": missing,
            "detail": "restored workspace is missing delivery artifacts",
        })
    return issues


def _recovery_prompt(issues: list[dict[str, Any]]) -> str:
    return (
        "恢复检查发现工作目录版本不一致或交付产物缺失："
        + json.dumps(issues, ensure_ascii=False)
        + "。不要沿用旧 accepted.json、旧候选或旧结论；请先核对当前工作版本与已有产物，"
        "对过期项或缺失项按本册原图证据重新对账、提取或重算，完成后再调用 request_delivery(decision=...)。"
    )


async def run_booklet(
    root: Path,
    source: str,
    references: dict[str, str],
    settings: AgentSettings,
    expected: int | None,
    thread_id: str,
    checkpointer: Any | None,
    progress: Any,
    *,
    model: BaseChatModel | None = None,
) -> Review:
    """Run or resume one autonomous booklet task and return the deterministic delivery review."""
    root = Path(root).resolve()
    if not root.is_dir():
        raise FileNotFoundError(f"Task workspace is missing: {root}")
    _input_path(root, source, "source")
    for index, name in enumerate(references.values(), start=1):
        _input_path(root, name, f"reference {index}")
    if not isinstance(thread_id, str) or not thread_id:
        raise ValueError("thread_id must be a nonempty string")

    audit = AgentAudit(root)
    started = monotonic()
    audit.record(
        "runtime",
        "run_start",
        model=settings.vlm_model,
        expected=expected,
        checkpointer=type(checkpointer).__name__ if checkpointer is not None else None,
    )
    span_context = (
        TRACER.start_as_current_span(
            "pv.agent.run",
            record_exception=False,
            set_status_on_exception=False,
        )
        if settings.otel_enabled
        else nullcontext()
    )
    langfuse_client: Any | None = None
    status = "failed"
    try:
        with span_context as current_span:
            span = current_span
            try:
                if span is not None:
                    span.set_attribute("pv.model", settings.vlm_model)
                    span.set_attribute("pv.thread_id", thread_id)
                progress("running", {"phase": "bind", "model": settings.vlm_model})
                async with client_for(root) as client:
                    gateway = Gateway(root, client, settings, expected, progress)
                    await gateway.bind(source, references)
                    if span is not None:
                        span.set_attribute("pv.task_id", gateway.task)
                    audit.record("runtime", "booklet_bound", task_id=gateway.task, units=len(gateway.units))

                    skill_files, skill_warnings = load_skill_files(settings)
                    audit.record("runtime", "skills_loaded", count=len(skill_files), warnings=len(skill_warnings))
                    callbacks, langfuse_client = _telemetry(settings, audit)
                    active_model = model or build_model(settings)
                    agent = build_booklet_agent(
                        root,
                        gateway,
                        settings,
                        checkpointer,
                        model=active_model,
                        callbacks=callbacks,
                        skill_files=skill_files,
                    )
                    config = _run_config(thread_id, settings, gateway.task, callbacks)

                    snapshot = await agent.aget_state(config) if checkpointer is not None else None
                    messages = snapshot.values.get("messages", []) if snapshot is not None and snapshot.values else []
                    pending = bool(snapshot is not None and snapshot.next)
                    resumed = pending or bool(messages)
                    recovery_issues = _recovery_issues(snapshot, root, gateway.task)
                    if recovery_issues:
                        audit.record(
                            "runtime",
                            "recovery_mismatch",
                            issues=[item.get("type") for item in recovery_issues],
                        )

                    if resumed:
                        progress("recovering", {
                            "phase": "reconcile" if recovery_issues else "checkpoint",
                            "pending": len(snapshot.next) if snapshot else 0,
                            "issues": len(recovery_issues),
                        })
                        progress("running", {"phase": "resume"})
                    else:
                        progress("running", {"phase": "plan"})

                    if not recovery_issues and not pending:
                        recovered = _accepted_delivery(root)
                        if recovered is not None:
                            status = "delivered"
                            audit.record("runtime", "run_end", status=status, delivery=recovered.version,
                                         problems=0, seconds=round(monotonic() - started, 3))
                            return Review(problems=[], delivery=recovered)

                    if resumed and recovery_issues:
                        if pending:
                            await agent.ainvoke(None, config)
                        result = await agent.ainvoke(
                            {"messages": [HumanMessage(content=_recovery_prompt(recovery_issues))]},
                            config,
                        )
                    elif resumed and pending:
                        result = await agent.ainvoke(None, config)
                    elif resumed:
                        result = await agent.ainvoke(
                            {"messages": [HumanMessage(content=CONTINUE_PROMPT)]},
                            config,
                        )
                    else:
                        result = await agent.ainvoke(
                            {
                                "messages": [HumanMessage(content=_start_prompt(source, references, expected))],
                                "files": skill_files,
                            },
                            config,
                        )

                    delivery = gateway.delivery
                    if delivery is None and not recovery_issues:
                        delivery = _accepted_delivery(root)
                    if delivery is not None:
                        problems: list[dict[str, Any]] = []
                        status = "delivered"
                    else:
                        problems = [*recovery_issues, *_cleaned_problems(gateway.gaps)]
                        if not problems:
                            problems = [{
                                "type": "incomplete",
                                "reason": "delivery_not_requested",
                                "detail": _last_ai_text(result)[:1000],
                            }]
                        status = "incomplete"
                    audit.record(
                        "runtime",
                        "run_end",
                        status=status,
                        delivery=delivery.version if delivery is not None else None,
                        problems=len(problems),
                        seconds=round(monotonic() - started, 3),
                    )
                    return Review(problems=problems, delivery=delivery)
            except (ModelCallLimitExceededError, ToolCallLimitExceededError) as exc:
                model_limit = isinstance(exc, ModelCallLimitExceededError)
                problems = [{
                    "type": "budget_exceeded",
                    "reason": "model_call_limit" if model_limit else "tool_call_limit",
                    "limit": settings.max_model_calls if model_limit else settings.max_tool_calls,
                    "detail": str(exc),
                }]
                status = "incomplete"
                audit.record("runtime", "run_end", status=status, problems=1,
                             seconds=round(monotonic() - started, 3))
                return Review(problems=problems)
            except GraphRecursionError:
                problems = [{
                    "type": "budget_exceeded",
                    "reason": "recursion_limit",
                    "limit": settings.recursion_limit,
                }]
                status = "incomplete"
                audit.record("runtime", "run_end", status=status, problems=1,
                             seconds=round(monotonic() - started, 3))
                return Review(problems=problems)
            except BaseException as exc:
                status = "error"
                if isinstance(exc, Exception):
                    audit.record("runtime", "run_error", error=type(exc).__name__)
                if span is not None:
                    span.set_attribute("pv.error", type(exc).__name__)
                raise
            finally:
                if span is not None:
                    span.set_attribute("pv.status", status)
                    span.set_status(
                        Status(StatusCode.OK if status in {"delivered", "incomplete"} else StatusCode.ERROR)
                    )
    finally:
        _close_telemetry(langfuse_client, audit)
