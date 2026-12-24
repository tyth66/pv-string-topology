"""Deep Agents runtime for autonomous booklet extraction and independent review."""

from __future__ import annotations
from pv_topology.contracts.boundary import DELIVERY_BOUNDARY_ERRORS, boundary_adapter
from pv_topology.contracts.confirmations import RelationField
from pv_topology.contracts.evidence import EvidenceClass, ResolutionStatus

import asyncio
from collections.abc import Mapping
from contextlib import nullcontext
import json
import logging
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
import threading
from time import monotonic
from typing import Any, Literal, TypedDict

from deepagents import create_deep_agent
from deepagents.backends import CompositeBackend, FilesystemBackend, StateBackend
from deepagents.backends.utils import create_file_data
from deepagents.middleware.filesystem import FilesystemPermission
from deepagents.middleware.subagents import SubAgent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRetryMiddleware,
    ModelResponse,
    ToolErrorMiddleware,
    ToolRetryMiddleware,
    hook_config,
)
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.errors import GraphRecursionError
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ConfigDict, Field, StrictInt
from typing_extensions import NotRequired

from pv_topology import tools
from pv_topology.contracts.drawing import uid as drawing_unit_uid
from pv_topology.tools.candidate_versions import freeze_candidate_selection

from . import confirmations, delivery as delivery_module, review_context
from .budget import TaskBudget, TaskBudgetExceeded, format_budget_note
from .booklet_review import BookletReview
from .delivery import DeliveryReceipt, Review
from .gateway import Gateway, WRITE_TOOLS, client_for
from .history import _HistoryImageFilesystemMiddleware, _compact_image_message
from .model import build_model
from .model_errors import (
    classify_model_error,
    is_model_error,
    is_retryable_model_error,
    model_failure_message,
    model_failure_problem,
    model_failure_record,
)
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
    "list_candidates",
    "diff_candidates",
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
2. 按程序给出的疑点清单核查页面和图框。优先用局部原图和已有证据核对走线，仅当证据不足时按范围查询图元。文字与图面冲突时保留两者及位置。全册预期组串数由你依据设计说明、设备表和图面路径自主提出并修订，冲突以实际绘线为准；无外部或先前预期时，首个自主值用 record_string_count(count, unit_id, source_ref, basis) 直接记录，改动外部 expected 或先前记录值须填写 difference_basis 并附 independent_review 返回且数量一致的 independent_review_id；source_ref 必须来自已查看的非叠加 view_unit。成员顺序缺证时保留缺口，不能补造相邻边。
3. 仅主智能体可以调用 classify_units、extract、commit_candidate、select_candidate、run_python 和 request_delivery。可按需并行创建多个只读调查或专项分析子智能体；每次 task 必须显式指定本次授权的 unit_ids；同一任务内相同角色和相同 unit_ids 集合的后续委派默认复用普通子图及既往调查记录，但不继承主稿、候选、其他角色、其他范围、其他任务或失效状态。主智能体与子智能体共享任务级调用预算，汇总后记录采纳或排除依据。遇到成批缺标、未配表或同类冲突时，先归并共同原因，复用当前原图、多粒度图集与已有观测，修正后只做受影响局部复算并由你汇总结论。字形按图集次序核对，具体调用以工具契约为准。
4. 独立复核调用 independent_review(unit_ids=[...])。只传结构化单元标识，不要把候选、预测或分析结论传给它；收到独立观察后自行对照。
5. 工具返回错误、校验问题或超时后读取具体失败信息，修正范围或参数并重试。保留失败调查记录，不要静默跳过。
6. 多个候选都通过确定性校验时，先用 list_candidates 和 diff_candidates 比较差异，再回到原图核对；使用已查看的非叠加 view_unit source_ref 调用 select_candidate 或 commit_candidate(rationale=..., evidence_refs=[...]) 记录择优依据。只有一份有效候选时可直接 commit_candidate。需要结构化修订时通过 extract(extraction_config={"revisions": [...]}) 提交，保留 revision_id、action、target、change、basis 和 source_ref；若结果或 request_delivery 返回 invalidations，重新核对随附的原图（最多两处），其余位置用 view_unit 查看。根据原图用新 revision_id 和 replaces 指向失效记录，提交 supersede 或 revoke，复算后再申请交付。
7. 按疑点核对组件属于哪条组串，并保留组件在组串中的串联顺序。成员反核通过且仅缺串联顺序时无需查图，无需分析正负极。清点空闲设备。提取遗漏或无编号设备可通过 device_inventory 数组补录，每项含稳定 key、kind（inverter/mppt/terminal）、非叠加 source_ref、basis，可给 original_code、parent_key、candidate_keys、usage_status（used/unused/unknown）。部分串联路径使用 route 修正的 member_ids 和 confirmed_segments。原图声明通过 declared_totals 与 source_ref 单独记录，外部 expected 由任务传入，排查遗漏页、重复图框、续接和接入表后，再对 declared_total_mismatch 和 module_membership_unresolved 逐项提交带 checked_refs 和 reason 的未决复核。`unresolved` 或 `unresolved_group` 只能引用 `read_artifact(role="issues")` 返回的现有 issue 或 group。不要把没有对应 issue 的缺失逆变器、MPPT、端子字段写入电气修订，也不要用未决修订直接改写 issues artifact。调用 `record_string_count` 后必须立即重新调用 `extract`，再进行候选选择或交付。申请交付前，所有 unresolved 关系都必须已有对应的 unresolved issue，所有 open issue 必须先按准确的 issue/group 提交复核，不能带着 open issue 反复申请交付。若返回 problems，按问题位置继续调查、修正或提交确认批次后重新申请；不要声称未通过校验的版本已交付。
8. 无论程序的确定性提取是否完整，每册都必须先调用 `confirm_booklet`。每个确认批次必须明确列出 unit_ids、原图 source_refs、观察和 decisions。source_refs 必须来自已查看的非叠加原图，批次可以覆盖同页组或重复视图。每个 decision 必须给出 target_object、field、status、evidence_class 和简短 reason。`target_object` 必须使用 topology artifact 中关系对象的精确 uid，`field` 必须覆盖每条组串的 membership、order，每条组串连接的 inverter、mppt、terminal，以及 terminal_mppts 和 mppt_inverters 的 target。直接观察使用 evidence_class="direct"，高可信推断使用 status="inferred"、evidence_class="inferred"，未决关系使用 status="unresolved"、evidence_class="unresolved"。确认必须覆盖全册所有单元和上述每个关系，再调用 request_delivery。
9. 不要尝试读取其他任务、宿主凭据或未授权路径。
10. 任务预算按图册复杂度分配并随有效进展调整。每次模型调用会提供余量、硬截止剩余时间、无进展反馈和已记录预期组串数；结合这些信息自主决定并行调查、调整策略或收敛交付。30 分钟是软目标，硬截止独立执行；接近硬截止时停止无效重复调用并申请已具备条件的交付。
11. 控制单次输出，推理保持简短，直接调用工具分小步调查和提取，避免把长篇分析或完整方案写进回复。收到长度截断或“只给阶段说明”的续行反馈时，立即调用工具继续当前任务，每次处理少量单元并将结果落到工作产物，具备条件时调用 confirm_booklet 和 request_delivery(decision=...)。"""

GENERAL_PROMPT = """你是只读调查子智能体，只查看分配任务所需的本册原图和已有只读证据。
你可以使用 view_unit、query_primitives、calibrate_region、plan_regions、read_trial、trial_glyphs、read_candidate、list_candidates 和 diff_candidates。
不得修改文件、试验、分类、拓扑或交付状态，不得创建候选。返回直接观察、证据位置、备选解释和缺口。
同一任务、角色和授权范围的后续委派会延续你的既往调查记录；记录不包含主智能体草稿、候选、其他角色、其他授权范围、其他任务或当前可变工作状态。工作状态变化或引用旧结论前，请按需重新核对最新原图和工具证据。"""

ANALYST_PROMPT = """你是专项分析子智能体，在授权范围内准备和比较隔离试验，核查接入表与原图对应关系。
只操作授权任务和指定单元范围，不修改共享分类或最终结果，不申请交付，也不调用 select_candidate 或 commit_candidate。可用 list_candidates、diff_candidates 和 read_candidate 比较授权范围内的候选，再回到原图核对差异并返回发现、测量值、候选解释和证据位置。
同一任务、角色和授权范围的后续委派会延续你的既往调查记录；记录不包含主智能体草稿、候选、其他角色、其他授权范围、其他任务或当前可变工作状态。工作状态变化或引用旧结论前，请按需重新核对最新工具证据。"""

REVIEWER_PROMPT = """你是独立复核子智能体。只根据本册原图和本次结构化单元范围独立取证。
你没有主智能体的历史、候选、叠加图或预测；不要询问或推测主智能体结论。
先对授权范围内的每个单元调用 view_unit 查看整幅非叠加原图，再按需裁剪细查；没有直接证据时明确说明。
若整幅原图足以独立判断整册可见组串数，最终回答只输出一个完整 JSON 对象，结构固定为：
{"observations":"<直接观察、定位和不确定处>","string_count":{"count":<非负整数>,"basis":"<整图核查理由>"}}
或者仅输出一个只包含该 JSON 对象的完整代码块。不要在 JSON 前后添加解释或示例。
数量只能来自本次原图观察。无法判断整册数量时，将 string_count 设为 null。"""

CONTINUE_PROMPT = (
    "继续本册任务。检查当前工作结果和尚存缺口，按需调查、纠正或复核，"
    "多候选时用 list_candidates、diff_candidates 回到原图择优并记录 source_ref 依据；"
    "有 invalidations 时先修复受影响目标。完成时调用 request_delivery(decision=...)。不要重复已经确认的无关调查。"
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


class ConfirmationDecisionInput(_StrictModel):
    target_object: str = Field(min_length=1, description="被确认的拓扑对象或关系")
    value: str | StrictInt | list[str] | None = Field(default=None, description="设备 UID、接入序号、组件 UID 列表或未决 null")
    source_refs: list[dict[str, Any]] = Field(default_factory=list, min_length=1, description="本项实际引用的批次原图视图")
    field: RelationField
    status: ResolutionStatus
    evidence_class: EvidenceClass
    reason: str = Field(min_length=1, description="基于原图观察的简短原因")


class ConfirmBookletInput(_StrictModel):
    unit_ids: list[str] = Field(min_length=1, description="本批次明确确认的整册单元范围")
    region_ids: list[str] = Field(default_factory=list, description="本批次涉及的区域范围，可为空")
    source_refs: list[dict[str, Any]] = Field(min_length=1, description="已查看的非叠加原图 source_ref")
    observation: str = Field(min_length=1, description="本批次原图观察摘要")
    decisions: list[ConfirmationDecisionInput] = Field(min_length=1, description="逐对象逐字段确认判断")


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
    """Persist workspace revision before each model call and end after delivery."""

    state_schema = _WorkspaceRevisionState

    def __init__(self, root: Path, gateway: Gateway | None = None) -> None:
        self.root = Path(root)
        self.gateway = gateway

    def _update(self, state: dict[str, Any]) -> dict[str, int] | None:
        current = _workspace_revision(self.root)
        value = 0 if current is None else current
        if state.get("workspace_revision") == value:
            return None
        return {"workspace_revision": value}

    @hook_config(can_jump_to=["end"])
    def before_model(self, state: dict[str, Any], runtime: Any) -> dict[str, Any] | None:
        update = self._update(state)
        if self.gateway is not None and getattr(self.gateway, "delivery", None) is not None:
            return {**(update or {}), "jump_to": "end"}
        return update

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state: dict[str, Any], runtime: Any) -> dict[str, Any] | None:
        return self.before_model(state, runtime)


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

    def summary(self) -> dict[str, Any]:
        """Summarize this run. The task budget and the append-only log span retries."""
        events: list[dict[str, Any]] = []
        with self._lock:
            if self.path.is_file():
                with self.path.open(encoding="utf-8") as stream:
                    for line in stream:
                        if line.strip():
                            event = json.loads(line)
                            if event["tool"] == "run_start":
                                events.clear()
                            events.append(event)
        model_calls = [event for event in events if event.get("tool") == "model_call"]
        model_errors = [event for event in events if event.get("tool") == "model_error"]
        model_events = [*model_calls, *model_errors]
        usage_fields = ("input_tokens", "output_tokens", "total_tokens")
        usage_complete = not model_events or all(
            all(type(event.get(field)) is int and event[field] >= 0
                for field in usage_fields)
            for event in model_events
        )
        usage = {
            field: (sum(event[field] for event in model_events) if usage_complete else None)
            for field in usage_fields
        }
        agent_tools = [event for event in events if event["role"] != "runtime"]
        automatic_tools = [event for event in events if event["role"] == "runtime"
                           and (event["tool"] in WRITE_TOOLS or event["tool"] == "request_delivery")]
        views = [event for event in events if event["tool"] in {"view_unit", "review_evidence"}
                 and isinstance(event.get("args"), dict)]
        view_events = [event for event in views if event["role"] != "runtime"]
        view_keys = {
            json.dumps({"tool": event["tool"], "args": event["args"]}, ensure_ascii=False, sort_keys=True)
            for event in view_events
        }
        return {
            "model_requests": len(model_calls) + len(model_errors),
            "model_call_events": len(model_calls),
            "model_errors": len(model_errors),
            "token_usage_complete": usage_complete,
            "token_usage_unavailable_reason": (
                None if usage_complete else
                ("model_error_without_usage" if model_errors else "model_call_without_usage")
            ),
            **usage,
            "tool_calls": len(agent_tools),
            "automatic_tool_calls": len(automatic_tools),
            "automatic_view_calls": len(views) - len(view_events),
            "view_calls": len(view_events),
            "unique_view_calls": len(view_keys),
        }


def _record_run_end(audit: AgentAudit, **data: Any) -> None:
    audit.record("runtime", "run_end", **data, audit=audit.summary())


def _agent_identity(metadata: Any) -> tuple[str, str]:
    values = metadata if isinstance(metadata, Mapping) else {}
    kind = values.get("pv_agent_kind")
    role = values.get("pv_agent_role")
    if kind not in {"main", "subagent"}:
        kind = "unknown"
    if not isinstance(role, str) or not role:
        role = "unknown"
    return kind, role


def _with_budget_note(request: Any, note: str) -> Any:
    messages = list(getattr(request, "messages", ()))
    if messages and isinstance(messages[-1], HumanMessage):
        current = messages[-1]
        content = current.content
        merged: Any
        if isinstance(content, str):
            merged = f"{content}\n\n{note}" if content.strip() else note
        elif isinstance(content, list):
            merged = [*content, {"type": "text", "text": note}]
        else:
            merged = note
        messages[-1] = current.model_copy(update={"content": merged})
    else:
        messages.append(HumanMessage(content=note))
    return request.override(messages=messages)


class _TaskBudgetMiddleware(AgentMiddleware[Any, Any, Any]):
    """Enforce one persistent task budget across lead, subagents, and retries."""

    def __init__(
        self,
        budget: TaskBudget,
        *,
        agent_kind: str,
        agent_role: str,
        show_budget: bool = False,
        audit: AgentAudit | None = None,
    ) -> None:
        super().__init__()
        self.budget = budget
        self.agent_kind = agent_kind
        self.agent_role = agent_role
        self.show_budget = show_budget
        self.audit = audit

    def _audit_events(self, events: list[dict[str, Any]]) -> None:
        if self.audit is None:
            return
        for event in events:
            data = dict(event)
            name = data.pop("event")
            self.audit.record(
                "runtime",
                name,
                agent_kind=self.agent_kind,
                agent_role=self.agent_role,
                **data,
            )

    def _audit_exceeded(self, exc: TaskBudgetExceeded) -> None:
        if self.audit is None:
            return
        self.audit.record(
            "runtime",
            "budget_exceeded",
            agent_kind=self.agent_kind,
            agent_role=self.agent_role,
            reason=exc.reason,
            limit=exc.limit,
            used=exc.used,
        )

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        try:
            snapshot, events = await asyncio.to_thread(self.budget.begin_model_call, self.agent_role)
        except TaskBudgetExceeded as exc:
            self._audit_exceeded(exc)
            raise
        self._audit_events(events)
        if self.show_budget:
            request = _with_budget_note(request, format_budget_note(snapshot))
        try:
            return await self.budget.run_until_deadline(lambda: handler(request))
        except TaskBudgetExceeded as exc:
            self._audit_exceeded(exc)
            raise

    async def awrap_tool_call(self, request: Any, handler: Any) -> Any:
        try:
            events = await asyncio.to_thread(self.budget.reserve_tool_call, self.agent_role)
        except TaskBudgetExceeded as exc:
            self._audit_exceeded(exc)
            raise
        self._audit_events(events)
        try:
            result = await self.budget.run_until_deadline(lambda: handler(request))
        except TaskBudgetExceeded as exc:
            self._audit_exceeded(exc)
            raise
        tool_call = getattr(request, "tool_call", None)
        tool_name = tool_call.get("name", "") if isinstance(tool_call, Mapping) else ""
        events = await asyncio.to_thread(
            self.budget.after_tool_call, self.agent_role, str(tool_name), result
        )
        self._audit_events(events)
        return result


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
        self._identities: dict[Any, tuple[str, str]] = {}
        self._spans: dict[Any, Any] = {}
        self.last_main_call: dict[str, Any] | None = None
        self.last_main_error: dict[str, Any] | None = None

    def reset_main_call(self) -> None:
        with self._lock:
            self.last_main_call = None
            self.last_main_error = None

    def _start(self, run_id: Any, metadata: Any = None) -> None:
        with self._lock:
            if run_id in self._started:
                return
            kind, role = _agent_identity(metadata)
            self._started[run_id] = monotonic()
            self._identities[run_id] = (kind, role)
            if kind == "main" and role == "lead":
                self.last_main_call = None
            if self.otel_enabled:
                span = TRACER.start_span("pv.model.call")
                span.set_attribute("pv.model", self.model_name)
                span.set_attribute("pv.agent_kind", kind)
                span.set_attribute("pv.agent_role", role)
                self._spans[run_id] = span

    def on_chat_model_start(
        self,
        serialized: dict[str, Any],
        messages: list[list[BaseMessage]],
        *,
        run_id: Any,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(run_id, metadata)

    def on_llm_start(
        self,
        serialized: dict[str, Any],
        prompts: list[str],
        *,
        run_id: Any,
        metadata: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> None:
        self._start(run_id, metadata)

    def _finish(self, run_id: Any, *, error: BaseException | None = None, response: Any = None) -> None:
        with self._lock:
            started = self._started.pop(run_id, None)
            span = self._spans.pop(run_id, None)
            kind, role = self._identities.pop(run_id, ("unknown", "unknown"))
        if started is None:
            return
        seconds = round(monotonic() - started, 3)
        if error is not None:
            failure = classify_model_error(error)
            if kind == "main" and role == "lead" and failure is not None:
                with self._lock:
                    attempts = 1 if self.last_main_error is None else self.last_main_error["attempts"] + 1
                    self.last_main_error = model_failure_record(failure, error, attempts)
            failure_type = failure.type if failure is not None else "internal_error"
            retryable = failure.retryable if failure is not None else False
            error_type = type(error).__name__
            event = {
                "model": self.model_name,
                "agent_kind": kind,
                "agent_role": role,
                "error": error_type,
                "failure_type": failure_type,
                "retryable": retryable,
                "seconds": seconds,
            }
            if failure is not None and failure.status_code is not None:
                event["status_code"] = failure.status_code
            self.audit.record(
                "runtime",
                "model_error",
                **event,
            )
            if span is not None:
                span.set_attribute("pv.model_error_type", failure_type)
                span.set_attribute("pv.model_error_class", error_type)
                span.set_attribute("pv.model_error_retryable", retryable)
                if failure is not None and failure.status_code is not None:
                    span.set_attribute("pv.model_error_status_code", failure.status_code)
                span.set_status(Status(StatusCode.ERROR))
                span.end()
            return
        finish_reason: str | None = None
        tool_calls = 0
        if response is not None:
            for group in response.generations:
                for generation in group:
                    info = generation.generation_info or {}
                    raw_reason = info.get("finish_reason")
                    if finish_reason is None and isinstance(raw_reason, str) and raw_reason.strip():
                        token = raw_reason.strip().lower().replace("-", "_")
                        finish_reason = {
                            "stop": "stop",
                            "end_turn": "stop",
                            "stop_sequence": "stop",
                            "length": "length",
                            "max_tokens": "length",
                            "tool_calls": "tool_calls",
                            "function_call": "function_call",
                            "content_filter": "content_filter",
                        }.get(token, "other")
                    message = generation.message
                    if isinstance(message, AIMessage):
                        tool_calls += len(message.tool_calls)
        usage = _usage_counts(response) if response is not None else {}
        if kind == "main" and role == "lead":
            with self._lock:
                self.last_main_call = {
                    "finish_reason": finish_reason,
                    "tool_calls": tool_calls,
                    "output_tokens": usage.get("output_tokens"),
                }
                self.last_main_error = None
        self.audit.record(
            "runtime",
            "model_call",
            model=self.model_name,
            agent_kind=kind,
            agent_role=role,
            finish_reason=finish_reason,
            tool_calls=tool_calls,
            seconds=seconds,
            **usage,
        )
        if span is not None:
            for key, value in usage.items():
                span.set_attribute(f"pv.{key}", value)
            if finish_reason is not None:
                span.set_attribute("pv.finish_reason", finish_reason)
            span.set_attribute("pv.tool_calls", tool_calls)
            span.set_attribute("pv.duration_ms", int(seconds * 1000))
            span.set_status(Status(StatusCode.OK))
            span.end()

    def on_llm_end(self, response: Any, *, run_id: Any, **kwargs: Any) -> None:
        self._finish(run_id, response=response)

    def on_llm_error(self, error: BaseException, *, run_id: Any, **kwargs: Any) -> None:
        self._finish(run_id, error=error)


@boundary_adapter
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


@boundary_adapter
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


def _retryable_model_error(exc: Exception) -> bool:
    return is_retryable_model_error(exc)


class _ModelRetryMiddleware(ModelRetryMiddleware):
    """Return controlled messages for classified model failures only."""

    def _failure_response(self, exc: Exception) -> ModelResponse:
        attempts = self.max_retries + 1 if is_retryable_model_error(exc) else 1
        return ModelResponse(result=[AIMessage(content=model_failure_message(exc, attempts))])

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        try:
            return super().wrap_model_call(request, handler)
        except Exception as exc:
            if not is_model_error(exc):
                raise
            return self._failure_response(exc)

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        try:
            return await super().awrap_model_call(request, handler)
        except Exception as exc:
            if not is_model_error(exc):
                raise
            return self._failure_response(exc)


def _middleware(
    backend: CompositeBackend,
    settings: AgentSettings,
    permissions: list[FilesystemPermission],
    *,
    budget: TaskBudget,
    agent_role: str,
    show_budget: bool = False,
    audit: AgentAudit | None = None,
    offload_binary_content: bool = True,
) -> list[Any]:
    agent_kind = "main" if agent_role == "lead" else "subagent"
    return [
        _HistoryImageFilesystemMiddleware(
            backend=backend,
            offload_binary_content=offload_binary_content,
            permissions=permissions,
            compact_history=agent_role == "lead",
        ),
        ToolErrorMiddleware(on_error=_tool_error),
        ToolRetryMiddleware(
            max_retries=settings.tool_retries,
            retry_on=(TimeoutError, ConnectionError, OSError),
            on_failure="error",
        ),
        _ModelRetryMiddleware(
            max_retries=settings.model_retries,
            retry_on=_retryable_model_error,
            on_failure=lambda exc: model_failure_message(exc, settings.model_retries + 1),
        ),
        _TaskBudgetMiddleware(
            budget,
            agent_kind=agent_kind,
            agent_role=agent_role,
            show_budget=show_budget,
            audit=audit,
        ),
    ]


class AgentFactory:
    """Create role-specific agents with one shared runtime policy."""

    def __init__(
        self,
        root: Path,
        gateway: Gateway,
        settings: AgentSettings,
        model: BaseChatModel,
        *,
        checkpointer: Any | None = None,
        budget: TaskBudget | None = None,
        audit: AgentAudit | None = None,
        callbacks: list[BaseCallbackHandler] | None = None,
    ) -> None:
        self.root = Path(root).resolve()
        self.gateway = gateway
        self.settings = settings
        self.model = model
        self.checkpointer = checkpointer
        self.budget = budget or TaskBudget(self.root, settings, gateway.booklet)
        self.audit = audit
        self.callbacks = list(callbacks or [])

    def build(
        self,
        *,
        role: str,
        tools: list[Any],
        system_prompt: str,
        name: str,
        permissions: list[FilesystemPermission] | None = None,
        backend: Any | None = None,
        checkpointer: Any | None = None,
        subagents: list[Any] | None = None,
        show_budget: bool = False,
    ) -> Any:
        active_permissions = permissions or _read_only_permissions()
        active_backend = backend or _backend(self.root, self.settings)
        active_checkpointer = self.checkpointer if checkpointer is None else checkpointer
        return create_deep_agent(
            model=self.model,
            tools=tools,
            system_prompt=system_prompt,
            middleware=[
                *_middleware(
                    active_backend,
                    self.settings,
                    active_permissions,
                    budget=self.budget,
                    agent_role=role,
                    show_budget=show_budget,
                    audit=self.audit,
                ),
                _SubagentReplacementMiddleware(),
            ],
            subagents=subagents,
            permissions=active_permissions,
            backend=active_backend,
            checkpointer=active_checkpointer,
            name=name,
        )


def _safe_experience_path(path: Any) -> str | None:
    if not isinstance(path, str) or not path.startswith(SKILL_SOURCE) or "\x00" in path or "\\" in path:
        return None
    virtual = PurePosixPath(path)
    if not virtual.is_absolute() or virtual.as_posix() != path:
        return None
    if ".." in virtual.parts or "." in virtual.parts or len(virtual.parts) < 3:
        return None
    return virtual.as_posix()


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

    from pv_agent.experience import load_verified_experience

    verified = load_verified_experience(settings.experience_dir)
    total_limit = settings.skill_max_bytes * settings.skill_max_count
    pending_experience: list[tuple[str, str]] = []
    bundled_paths = {SKILL_SOURCE + path.relative_to(skill_root).as_posix() for path in skill_files}
    for raw_path, text in sorted(verified.items()):
        virtual_path = _safe_experience_path(raw_path)
        if virtual_path is None:
            warnings.append("verified experience path must be a safe absolute /skills/ path")
            continue
        if virtual_path in bundled_paths or virtual_path in files:
            warnings.append(f"{virtual_path} already exists in bundled skills")
            continue
        if loaded_skills + len(pending_experience) >= settings.skill_max_count:
            warnings.append(f"skill count limit {settings.skill_max_count} reached")
            break
        raw = text.encode("utf-8")
        if len(raw) > settings.skill_max_bytes:
            warnings.append(f"{virtual_path} exceeds {settings.skill_max_bytes} bytes")
            continue
        if total_bytes + len(raw) > total_limit:
            warnings.append("skill total byte limit reached")
            break
        total_bytes += len(raw)
        pending_experience.append((virtual_path, text))
    for virtual_path, text in pending_experience:
        files[virtual_path] = create_file_data(text)
        loaded_skills += 1
    return files, warnings


_REVISION_ACCEPTANCE_WRITES = frozenset({
    "extract",
    "commit_candidate",
    "select_candidate",
    "confirm_booklet",
})


def _action_unit_ids(args: Any) -> set[str]:
    if not isinstance(args, Mapping):
        return set()
    values: list[Any] = []
    for key in ("unit_id", "unit_ids"):
        value = args.get(key)
        if isinstance(value, str):
            values.append(value)
        elif isinstance(value, list):
            values.extend(value)
    return {value for value in values if isinstance(value, str) and value}


def _revision_workspace_unit_mapping(
    finding: Mapping[str, Any], workspace_units: set[str]
) -> tuple[set[str], list[str]]:
    raw_units = finding.get("unit_uids")
    if (
        not isinstance(raw_units, list)
        or not raw_units
        or any(not isinstance(unit, str) or not unit.strip() for unit in raw_units)
    ):
        return set(), ["<invalid>"]
    evidence_units = set(raw_units)
    by_evidence_uid: dict[str, list[str]] = {}
    for unit_id in sorted(workspace_units):
        by_evidence_uid.setdefault(drawing_unit_uid("unit", unit_id), []).append(unit_id)
    mapped: set[str] = set()
    unmapped: list[str] = []
    for evidence_uid in sorted(evidence_units):
        matches = by_evidence_uid.get(evidence_uid, [])
        if len(matches) == 1:
            mapped.add(matches[0])
        else:
            unmapped.append(evidence_uid)
    return mapped, unmapped


def _revision_difference_reviewed(
    root: Path,
    finding: Mapping[str, Any],
    workspace_units: set[str],
) -> bool:
    targets, unmapped = _revision_workspace_unit_mapping(finding, workspace_units)
    if not targets or unmapped:
        return False
    path = Path(root) / "actions.jsonl"
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    events: list[dict[str, Any]] = []
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        if not isinstance(event, dict):
            return False
        if event.get("tool") == "run_start":
            events.clear()
        events.append(event)
    viewed = False
    for event in events:
        if event.get("role") == "runtime" or event.get("error"):
            continue
        tool = event.get("tool")
        args = event.get("args")
        if (
            tool == "view_unit"
            and not (isinstance(args, Mapping) and args.get("overlay") is True)
            and _action_unit_ids(args) & targets
        ):
            viewed = True
            continue
        if viewed and tool in _REVISION_ACCEPTANCE_WRITES:
            return True
    return False


def _request_delivery_tool(
    gateway: Gateway, *, revision_finding: Mapping[str, Any] | None = None,
    batch_review: BookletReview | None = None,
) -> StructuredTool:
    async def request_delivery(decision: str):
        if revision_finding is not None and not _revision_difference_reviewed(
            gateway.root, revision_finding, gateway.units
        ):
            return json.dumps({
                "count": 1,
                "problems": [{
                    "type": "revision_review_required",
                    "detail": (
                        "修订任务必须先查看修订线索指向的原图单元，并重新提取或确认差异后才能申请交付。"
                    ),
                }],
            }, ensure_ascii=False)
        result = await batch_review.finish_pending() if batch_review is not None else None
        if result is None:
            result = await gateway.request_delivery(decision)
        if any(isinstance(item, dict) and item.get("invalidations") for item in result.get("problems", [])):
            return await gateway.reanalysis_reply(result, gateway.units)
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


def _confirm_booklet_tool(gateway: Gateway) -> StructuredTool:
    async def confirm_booklet(
        unit_ids: list[str],
        region_ids: list[str],
        source_refs: list[dict[str, Any]],
        observation: str,
        decisions: list[ConfirmationDecisionInput],
    ):
        result = await gateway.confirm_booklet(
            unit_ids=unit_ids,
            region_ids=region_ids,
            source_refs=source_refs,
            observation=observation,
            decisions=[item.model_dump(mode="json", exclude_unset=True) for item in decisions],
        )
        return json.dumps(result, ensure_ascii=False)

    return StructuredTool.from_function(
        coroutine=confirm_booklet,
        name="confirm_booklet",
        description=(
            "记录模型对明确单元范围的原图确认。存在 connection_order 时也必须确认其值。每个 unit_id 必须出现在 source_refs 中，"
            "source_refs 必须来自已查看的非叠加原图。每个 decision 必须区分直接证据、推断和未决关系。"
            "判断与当前拓扑的已解析或未决状态冲突时，先复查原图并修订提取结果或判断。"
        ),
        args_schema=ConfirmBookletInput,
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
    *,
    budget: TaskBudget,
    audit: AgentAudit | None = None,
) -> list[SubAgent]:
    """Provide a read-only placeholder so SDK never builds a write-capable default GP.

    Actual delegations are built once per session by ``_delegation_tool`` with an
    explicit ``unit_ids`` scope, an isolated in-memory backend, and continuation
    messages limited to the same task, role and scope.
    """
    read_only = _read_only_permissions()
    placeholder_backend = CompositeBackend(default=StateBackend(), routes={})
    return [
        {
            "name": "general-purpose",
            "description": "安全占位；实际 task 委派会按角色和 unit_ids 创建隔离的只读子图，并在同一任务范围内延续调查记录。",
            "model": model,
            "tools": [],
            "middleware": _middleware(
                placeholder_backend,
                settings,
                read_only,
                budget=budget,
                agent_role="general-purpose",
                audit=audit,
                offload_binary_content=False,
            ),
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
    *,
    budget: TaskBudget | None = None,
    audit: AgentAudit | None = None,
) -> Any:
    """Build a non-delegating leaf graph bound to one role and unit scope."""
    read_only = _read_only_permissions()
    scoped = frozenset(scope)
    available = gateway.available("analyst", scoped)
    if role == "general-purpose":
        tools = [tool for tool in available if tool.name in GENERAL_READ_TOOLS]
        prompt = GENERAL_PROMPT
    else:
        tools = available
        prompt = ANALYST_PROMPT
    active_budget = budget or TaskBudget(
        Path(gateway.root),
        settings,
        gateway.booklet,
    )
    return create_deep_agent(
        model=model,
        tools=tools,
        system_prompt=prompt,
        middleware=[
            *_middleware(
                backend,
                settings,
                read_only,
                budget=active_budget,
                agent_role=role,
                audit=audit,
                offload_binary_content=False,
            ),
            _SubagentReplacementMiddleware(),
        ],
        skills=[SKILL_SOURCE] if skill_files else None,
        permissions=read_only,
        backend=backend,
        checkpointer=None,
        name=f"pv-booklet-{role}",
    )


class _ModelOutcomeTracker(BaseCallbackHandler):
    """Track whether the last model attempt in one delegation failed."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.last_failed = False

    def _started(self) -> None:
        with self._lock:
            self.last_failed = False

    def on_chat_model_start(self, *args: Any, **kwargs: Any) -> None:
        self._started()

    def on_llm_start(self, *args: Any, **kwargs: Any) -> None:
        self._started()

    def on_llm_end(self, *args: Any, **kwargs: Any) -> None:
        self._started()

    def on_llm_error(self, *args: Any, **kwargs: Any) -> None:
        with self._lock:
            self.last_failed = True


def _delegation_observation(
    messages: list[BaseMessage],
    prior_messages: tuple[BaseMessage, ...],
    prompt_message: HumanMessage,
) -> str:
    prior_objects = {id(message) for message in prior_messages}
    prior_ais = {
        message.id: (message.content, message.tool_calls, message.invalid_tool_calls)
        for message in prior_messages
        if isinstance(message, AIMessage) and message.id is not None
    }
    boundary = next((index for index, message in enumerate(messages) if message is prompt_message), None)
    if boundary is None and prompt_message.id is not None:
        boundary = next(
            (
                index
                for index, message in enumerate(messages)
                if message.id == prompt_message.id and isinstance(message, HumanMessage)
            ),
            None,
        )
    current_ais: list[AIMessage] = []
    for index, message in enumerate(messages):
        if not isinstance(message, AIMessage):
            continue
        if boundary is not None and index > boundary:
            current_ais.append(message)
        elif id(message) not in prior_objects:
            signature = (message.content, message.tool_calls, message.invalid_tool_calls)
            if message.id is None or prior_ais.get(message.id) != signature:
                current_ais.append(message)
    final = next((message for message in reversed(current_ais) if not message.tool_calls), None)
    return _last_ai_text({"messages": [final]}) if final is not None else ""


_DELEGATION_SESSION_LIMIT = 32
_DELEGATION_HISTORY_MAX_MESSAGES = 120
_DELEGATION_HISTORY_MAX_BYTES = 256 * 1024
_DELEGATION_FILE_LIMIT = 32
_DELEGATION_FILE_MAX_BYTES = 2 * 1024 * 1024


def _history_message_size(message: BaseMessage) -> int:
    content = getattr(message, "content", "")
    if isinstance(content, str):
        size = len(content.encode("utf-8"))
    else:
        size = len(json.dumps(content, ensure_ascii=False, default=str).encode("utf-8"))
    tool_calls = getattr(message, "tool_calls", None)
    if tool_calls:
        size += len(json.dumps(tool_calls, ensure_ascii=False, default=str).encode("utf-8"))
    return size + 64


def _bounded_session_history(messages: tuple[BaseMessage, ...]) -> tuple[tuple[BaseMessage, ...], bool]:
    if not messages:
        return (), False
    kept: list[BaseMessage] = []
    total = 0
    for message in reversed(messages):
        size = _history_message_size(message)
        if kept and (len(kept) >= _DELEGATION_HISTORY_MAX_MESSAGES
                     or total + size > _DELEGATION_HISTORY_MAX_BYTES):
            break
        kept.append(message)
        total += size
    kept.reverse()
    while kept and isinstance(kept[0], ToolMessage):
        kept.pop(0)
    if not kept:
        kept = [messages[-1]]
    bounded = tuple(kept)
    return bounded, bounded != messages


def _bounded_session_files(files: Any, skill_files: Mapping[str, Any]) -> dict[str, Any]:
    if not isinstance(files, Mapping):
        return {}
    sized = []
    for path, data in files.items():
        if not isinstance(path, str) or path in skill_files:
            continue
        try:
            size = len(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))
        except (TypeError, ValueError):
            continue
        sized.append((path, data, size))
    kept: dict[str, Any] = {}
    total = 0
    for path, data, size in reversed(sized):
        if kept and (len(kept) >= _DELEGATION_FILE_LIMIT
                     or total + size > _DELEGATION_FILE_MAX_BYTES):
            break
        kept[path] = data
        total += size
    return dict(reversed(kept.items()))


def _delegation_tool(
    gateway: Gateway,
    settings: AgentSettings,
    model: BaseChatModel,
    backend: CompositeBackend,
    skill_files: dict[str, dict[str, Any]],
    callbacks: list[BaseCallbackHandler],
    *,
    budget: TaskBudget | None = None,
    audit: AgentAudit | None = None,
) -> StructuredTool:
    sessions: dict[tuple[Any, str, frozenset[str]], dict[str, Any]] = {}

    async def task(description: str, subagent_type: str, unit_ids: list[str]) -> str:
        if subagent_type not in {"general-purpose", "analyst"}:
            raise ValueError("Unknown subagent_type")
        scope = _validated_unit_scope(gateway, settings, unit_ids)
        role: Literal["general-purpose", "analyst"] = (
            "general-purpose" if subagent_type == "general-purpose" else "analyst"
        )
        root = Path(gateway.root)
        session_key = (gateway.task, role, frozenset(scope))
        session = sessions.get(session_key)
        if session is None:
            if len(sessions) >= _DELEGATION_SESSION_LIMIT:
                sessions.pop(next(iter(sessions)))
            session = {
                "lock": asyncio.Lock(),
                "agent": None,
                "messages": (),
                "files": {},
                "revision": None,
                "truncated": False,
            }
            sessions[session_key] = session
        async with session["lock"]:
            prior_messages: tuple[BaseMessage, ...] = session["messages"]
            prior_revision: int | None = session["revision"]
            revision = _workspace_revision(root)
            current_revision = 0 if revision is None else revision
            if prior_revision is None:
                continuity = (
                    "你只收到本次任务、技能和授权范围的工具；没有主智能体草稿、候选、历史或其他结论。"
                    "请直接查看授权原图并返回观察、证据位置、备选解释和缺口。"
                )
            elif prior_revision != current_revision:
                continuity = (
                    "以下历史消息仅来自本角色、本任务、相同授权范围的既往委派，属于你的既往调查记录；"
                    "它们不包含主智能体草稿、候选、其他角色、其他授权范围、其他任务或当前可变工作状态。"
                    f"工作状态已从 revision {prior_revision} 变更为 revision {current_revision}，"
                    "此前记录可能已失效；引用旧结论前请先核对最新证据（当前原图、试验与服务端工具返回）。"
                    "历史图像已压缩，回看时按前文原工具调用及参数重新获取。"
                )
            else:
                continuity = (
                    "以下历史消息仅来自本角色、本任务、相同授权范围的既往委派，属于你的既往调查记录；"
                    "它们不包含主智能体草稿、候选、其他角色、其他授权范围、其他任务或当前可变工作状态。"
                    f"当前工作状态 revision {current_revision} 与上次调查时一致；"
                    "引用旧结论前仍请核对最新证据，不要只凭旧记录下结论。"
                    "历史图像已压缩，回看时按前文原工具调用及参数重新获取。"
                )
            if prior_messages and session.get("truncated"):
                continuity += "较早历史已按会话上限裁剪，仅保留最近完整记录。"
            prompt = (
                "本次委派授权单元（结构化标识）：" + json.dumps(scope, ensure_ascii=False) + "\n"
                + continuity + "\n"
                "委派任务：\n" + description
            )
            prompt_message = HumanMessage(content=prompt)
            inherited_files = dict(skill_files)
            inherited_files.update(session.get("files") or {})
            subagent = session["agent"]
            graph_reused = subagent is not None
            if subagent is None:
                scoped_backend = CompositeBackend(default=StateBackend(), routes={})
                subagent = build_scoped_subagent_agent(
                    role,
                    scope,
                    gateway,
                    settings,
                    model,
                    scoped_backend,
                    skill_files,
                    budget=budget,
                    audit=audit,
                )
                session["agent"] = subagent
            if audit is not None:
                audit.record(
                    "runtime",
                    "delegation_started",
                    agent_kind="subagent",
                    agent_role=role,
                    unit_count=len(scope),
                    graph_reused=graph_reused,
                    history_inherited=bool(prior_messages),
                )
            outcome = _ModelOutcomeTracker()
            result = await subagent.ainvoke(
                {
                    "messages": [*prior_messages, prompt_message],
                    "files": inherited_files,
                },
                config={
                    "recursion_limit": settings.recursion_limit,
                    "callbacks": [*callbacks, outcome],
                    "metadata": {
                        "pv_subagent": role,
                        "pv_unit_scope_size": len(scope),
                        "pv_agent_kind": "subagent",
                        "pv_agent_role": role,
                    },
                },
            )
            raw_messages = result.get("messages", []) if isinstance(result, dict) else []
            result_messages = (
                [message for message in raw_messages if isinstance(message, BaseMessage)]
                if isinstance(raw_messages, list)
                else []
            )
            observations = _delegation_observation(result_messages, prior_messages, prompt_message)
            if not observations:
                raise ValueError("Scoped subagent returned no observations; retry the task")
            if not outcome.last_failed:
                compacted_messages = tuple(_compact_image_message(message) for message in result_messages)
                bounded_messages, history_truncated = _bounded_session_history(compacted_messages)
                session["messages"] = bounded_messages
                raw_files = result.get("files") if isinstance(result, Mapping) else None
                if isinstance(raw_files, Mapping):
                    session["files"] = _bounded_session_files(raw_files, skill_files)
                session["revision"] = current_revision
                session["truncated"] = bool(session.get("truncated")) or history_truncated
        return json.dumps(
            {"subagent_type": role, "unit_ids": scope, "observations": observations},
            ensure_ascii=False,
        )

    return StructuredTool.from_function(
        coroutine=task,
        name="task",
        description=(
            "按需委派只读调查或专项分析子智能体。必须显式提供 subagent_type（general-purpose 只读调查或 "
            "analyst 受限专项分析）以及本次授权的 unit_ids；同一任务内相同角色和相同 unit_ids 集合的后续"
            "委派默认复用该子图和既往调查记录，但不继承主稿、候选、其他角色、其他范围、其他任务或失效状态。"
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
    budget: TaskBudget | None = None,
    audit: AgentAudit | None = None,
) -> Any:
    """Build a fresh, isolated reviewer graph restricted to reviewer original-view tools."""
    permissions = _read_only_permissions()
    active_budget = budget or TaskBudget(
        Path(gateway.root),
        settings,
        gateway.booklet,
    )
    return create_deep_agent(
        model=model,
        tools=gateway.available("reviewer", frozenset(scope)),
        system_prompt=REVIEWER_PROMPT,
        middleware=[
            *_middleware(
                backend,
                settings,
                permissions,
                budget=active_budget,
                agent_role="reviewer",
                audit=audit,
            ),
            _SubagentReplacementMiddleware(),
        ],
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
    *,
    budget: TaskBudget | None = None,
    audit: AgentAudit | None = None,
) -> StructuredTool:
    async def independent_review(unit_ids: list[str]) -> str:
        scope = _validated_review_scope(gateway, settings, unit_ids)
        prompt = (
            "独立复核范围（结构化单元标识）：" + json.dumps(scope, ensure_ascii=False) + "\n"
            "请先对范围内每个单元调用 view_unit 查看整幅非叠加原图（不传 bbox，overlay=false），再按需细查。"
            "只报告直接观察、定位、备选解释和证据缺口。若整幅原图足以判断整册可见组串数，"
            "请按系统要求给出独立数量观察。没有附带任何主智能体预判、候选、共享草稿或预期值。"
        )
        with gateway.review_session(), TemporaryDirectory(prefix="pv-agent-blobs-") as temp:
            scoped_backend = _backend(Path(temp), settings)
            reviewer = build_reviewer_agent(
                gateway,
                settings,
                model,
                scoped_backend,
                scope,
                skill_files=skill_files,
                budget=budget,
                audit=audit,
            )
            if audit is not None:
                audit.record(
                    "runtime",
                    "delegation_started",
                    agent_kind="subagent",
                    agent_role="reviewer",
                    unit_count=len(scope),
                    graph_reused=False,
                    history_inherited=False,
                )
            result = await reviewer.ainvoke(
                {"messages": [HumanMessage(content=prompt)], "files": dict(skill_files)},
                config={
                    "recursion_limit": settings.recursion_limit,
                    "callbacks": list(callbacks),
                    "metadata": {
                        "pv_independent_review": True,
                        "pv_agent_kind": "subagent",
                        "pv_agent_role": "reviewer",
                    },
                },
            )
            observations = _last_ai_text(result)
            if not observations:
                raise ValueError("Independent reviewer returned no observations; retry the review")
            stripped = observations.strip()
            body = None
            if stripped.startswith("```"):
                lines = stripped.splitlines()
                if (
                    len(lines) >= 3
                    and lines[0].startswith("```")
                    and lines[-1].strip() == "```"
                ):
                    body = "\n".join(lines[1:-1]).strip()
            else:
                body = stripped
            payload = None
            if body:
                try:
                    parsed = json.loads(body)
                except json.JSONDecodeError:
                    parsed = None
                if isinstance(parsed, dict):
                    payload = parsed
            observations_text = observations
            independent_observation = None
            if payload is not None and set(payload) == {"observations", "string_count"}:
                text = payload.get("observations")
                count_data = payload.get("string_count")
                if isinstance(text, str) and text.strip():
                    if count_data is None:
                        observations_text = text.strip()
                    elif (
                        isinstance(count_data, dict)
                        and set(count_data) == {"count", "basis"}
                        and isinstance(count_data.get("count"), int)
                        and not isinstance(count_data.get("count"), bool)
                        and count_data["count"] >= 0
                        and isinstance(count_data.get("basis"), str)
                        and count_data["basis"].strip()
                    ):
                        observations_text = text.strip()
                        independent_observation = await gateway.record_independent_observation(
                            scope, count_data["count"], count_data["basis"].strip()
                        )
            response = {"unit_ids": scope, "observations": observations_text}
            if independent_observation is not None:
                response["independent_observation"] = independent_observation
            return json.dumps(response, ensure_ascii=False)

    return StructuredTool.from_function(
        coroutine=independent_review,
        name="independent_review",
        description=(
            "启动全新上下文的独立复核子智能体，只接收结构化 unit_ids 列表并仅查看授权原图。"
            "不要传入候选、预测或已有结论；它返回独立观察和证据位置，并在整幅原图有依据时"
            "返回可供 record_string_count 采纳的独立数量观察。"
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
    budget: TaskBudget | None = None,
    audit: AgentAudit | None = None,
    batch_review: BookletReview | None = None,
) -> Any:
    """Build the real Deep Agents lead graph with an explicit model injection point."""
    root = Path(root).resolve()
    active_model = model or build_model(settings)
    backend = _backend(root, settings)
    if skill_files is None:
        skill_files, _warnings = load_skill_files(settings)
    active_budget = budget or TaskBudget(root, settings, gateway.booklet)
    active_callbacks = list(callbacks or [])
    permissions = _lead_permissions()
    tools: list[Any] = list(gateway.available("lead"))
    tools.extend([
        _run_python_tool(gateway),
        _confirm_booklet_tool(gateway),
        _request_delivery_tool(gateway, revision_finding=settings.revision_finding, batch_review=batch_review),
        _independent_review_tool(
            gateway,
            settings,
            active_model,
            backend,
            skill_files,
            active_callbacks,
            budget=active_budget,
            audit=audit,
        ),
    ])
    delegation = _delegation_tool(
        gateway,
        settings,
        active_model,
        backend,
        skill_files,
        active_callbacks,
        budget=active_budget,
        audit=audit,
    )
    return create_deep_agent(
        model=active_model,
        tools=tools,
        system_prompt=LEAD_PROMPT,
        middleware=[
            *_middleware(
                backend,
                settings,
                permissions,
                budget=active_budget,
                agent_role="lead",
                show_budget=True,
                audit=audit,
            ),
            _WorkspaceRevisionMiddleware(root, gateway),
            _SubagentReplacementMiddleware([delegation]),
        ],
        subagents=booklet_subagents(
            gateway,
            settings,
            active_model,
            backend,
            budget=active_budget,
            audit=audit,
        ),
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


@boundary_adapter
async def _freeze_delivery(root: Path, task_id: str, delivery: DeliveryReceipt, audit: AgentAudit) -> None:
    """Best-effort local finalization; a freeze failure must not invalidate the accepted delivery."""
    provenance = delivery.provenance if isinstance(delivery.provenance, dict) else {}
    selection = provenance.get("candidate_selection")
    candidate_id = provenance.get("candidate") or provenance.get("candidate_id")
    if not candidate_id and isinstance(selection, dict):
        candidate_id = selection.get("candidate_id")
    if not isinstance(candidate_id, str) or not candidate_id:
        return
    selection_digest = selection.get("selection_digest") if isinstance(selection, dict) else None
    try:
        result = await asyncio.to_thread(
            freeze_candidate_selection,
            tools.TaskStore(root),
            task_id,
            candidate_id,
            selection_digest=selection_digest,
        )
    except DELIVERY_BOUNDARY_ERRORS as exc:
        audit.record(
            "runtime",
            "candidate_freeze_failed",
            candidate_id=candidate_id,
            error=type(exc).__name__,
            detail=str(exc)[:500],
        )
        return
    audit.record(
        "runtime",
        "candidate_frozen",
        candidate_id=candidate_id,
        selection_digest=selection_digest,
        cleanup_complete=bool(result.get("cleanup_complete")) if isinstance(result, dict) else None,
    )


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
        "metadata": {
            "pv_task_id": task_id,
            "pv_model": settings.vlm_model,
            "pv_agent_kind": "main",
            "pv_agent_role": "lead",
        },
    }


def _investigation_prompt(scope):
    prefix = (f"全册 {scope['total']} 个单元，程序已分类 {scope['automatic']} 个。"
              "已分类单元无需看图、查图元或重报分类。")
    if not scope["pending"]:
        return prefix + "没有待分类单元，直接调用 extract。按 review.focus 和 first_trial 差异复核局部证据。"
    whole: dict[str, list[str]] = {}
    crops: dict[str, Any] = {}
    frames: dict[str, Any] = {}
    for uid, question in scope["pending"].items():
        if "bbox" in question:
            crops[uid] = question["bbox"]
        else:
            whole.setdefault(question["reason"], []).append(uid)
            if question.get("frames"):
                frames[uid] = question["frames"]
    sections = [prefix, "只调查下列疑点。"]
    if whole:
        sections.append("按原因分组整幅查看，每批最多八个单元。" + json.dumps(whole, ensure_ascii=False))
    if frames:
        sections.append("CAD 可按这些候选框局部核对。" + json.dumps(frames))
    if crops:
        sections.append('下列接线页仅需 view_unit(unit_id, bbox) 看编号区。若为图例，提交 decision="extract"、'
                        'roles=["wiring"] 和 reason。若有接入表或范围不清，再看整页划区。' + json.dumps(crops))
    return "".join(sections) + "只为待查单元提交 classify_units。完成后调用 extract，按差异和 review.focus 局部复核。"


def _start_prompt(source: str, references: dict[str, str], expected: int | None) -> str:
    reference_text = json.dumps(references, ensure_ascii=False, sort_keys=True) if references else "无"
    expected_text = str(expected) if expected is not None else "未指定"
    return (
        f"开始整册自主分析。主图文件：{source}；指定参考图：{reference_text}；期望组串数：{expected_text}。"
        "专业工具的任务和工作目录已绑定。先读取技能并规划，再按原图证据调查、提取、复核和申请交付。"
    )


def _revision_prompt(
    finding: Mapping[str, Any], *, workspace_units: set[str] | None = None
) -> str:
    clue = json.dumps(dict(finding), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    mapping = ""
    if workspace_units is not None:
        targets, unmapped = _revision_workspace_unit_mapping(finding, workspace_units)
        if not targets or unmapped:
            mapping = (
                "修订线索的 unit_uids 无法唯一映射到当前任务原图单位；"
                "映射不清时不得申请交付。"
            )
        else:
            mapping = (
                "修订线索的 evidence unit_uids 对应当前任务原图单位："
                + json.dumps(sorted(targets), ensure_ascii=False)
                + "。必须先查看映射后的原图单位，再重新提取、复核并申请交付。"
            )
    return (
        "本任务为引用来源图纸创建的修订版。先按修订线索回到本次提供的原图重新核验，"
        "再按统一验收流程重新提取、复核并申请交付；旧版结论不能替代本次原图证据。"
        f"{mapping}修订线索：{clue}。"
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


def _pending_accepted_delivery(snapshot: Any, version: str) -> bool:
    if snapshot is None or tuple(getattr(snapshot, "next", ())) != (
        f"{_WorkspaceRevisionMiddleware.__name__}.before_model",
    ):
        return False
    values = snapshot.values if isinstance(getattr(snapshot, "values", None), dict) else {}
    messages = values.get("messages")
    if not isinstance(messages, list) or not messages:
        return False
    responses: list[ToolMessage] = []
    for message in reversed(messages):
        if not isinstance(message, ToolMessage):
            break
        responses.append(message)
    ai_index = len(messages) - len(responses) - 1
    if not responses or ai_index < 0 or not isinstance(messages[ai_index], AIMessage):
        return False
    calls = messages[ai_index].tool_calls
    if not isinstance(calls, list) or not calls:
        return False
    named = {
        call.get("id"): call.get("name")
        for call in calls
        if isinstance(call, dict) and isinstance(call.get("id"), str)
    }
    if (
        len(named) != len(calls)
        or len(responses) != len(named)
        or {item.tool_call_id for item in responses} != set(named)
    ):
        return False
    accepted = 0
    for response in responses:
        if named.get(response.tool_call_id) != "request_delivery":
            continue
        try:
            payload = json.loads(response.content) if isinstance(response.content, str) else None
        except (TypeError, ValueError):
            return False
        if not isinstance(payload, dict) or payload != {"accepted": version}:
            return False
        accepted += 1
    return accepted > 0


def _recovery_prompt(issues: list[dict[str, Any]]) -> str:
    return (
        "恢复检查发现以下阻断项："
        + json.dumps(issues, ensure_ascii=False)
        + "。不要沿用旧 accepted.json、旧候选或旧结论；请先按当前工作版本和原图证据"
        "重新对账、调查或修正，完成后再调用 request_delivery(decision=...)。"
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
    freeze_after_delivery: bool = True,
) -> Review:
    """Run or resume one autonomous booklet task and return the deterministic delivery review.

    Local callers freeze accepted candidate deliveries by default. Service workers pass
    ``freeze_after_delivery=False`` and clean up the workspace after the publication transaction commits.
    """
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
    revision_gate = settings.revision_finding is not None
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
                try:
                    budget = TaskBudget(root, settings)
                except (OSError, ValueError) as exc:
                    status = "incomplete"
                    problems: list[dict[str, Any]] = [{"type": "budget_state_error", "detail": str(exc)[:500]}]
                    audit.record("runtime", "budget_error", error=type(exc).__name__)
                    _record_run_end(audit, status=status, delivery=None, problems=1,
                                    seconds=round(monotonic() - started, 3))
                    return Review(problems=problems, delivery=None)

                async def execute() -> Review:
                    nonlocal status, langfuse_client
                    budget.ensure_open()
                    progress("running", {"phase": "bind", "model": settings.vlm_model})
                    async with client_for(root) as client:
                        gateway = Gateway(root, client, settings, expected, progress)
                        enable_model_confirmation = getattr(gateway, "enable_model_confirmation", None)
                        if enable_model_confirmation is not None:
                            enable_model_confirmation()
                        await gateway.bind(source, references)
                        bound_task = gateway.task
                        bound_booklet = gateway.booklet
                        if bound_task is None or bound_booklet is None:
                            raise ValueError("Gateway did not bind a task")
                        budget.configure_booklet(bound_booklet)
                        budget.ensure_open()
                        if span is not None:
                            span.set_attribute("pv.task_id", bound_task)
                        audit.record("runtime", "booklet_bound", task_id=bound_task, units=len(gateway.units))

                        async def finish_accepted(delivery):
                            nonlocal status
                            if freeze_after_delivery:
                                await _freeze_delivery(root, bound_task, delivery, audit)
                            status = "delivered"
                            _record_run_end(audit, status=status, delivery=delivery.version,
                                            problems=0, seconds=round(monotonic() - started, 3))
                            return Review(problems=[], delivery=delivery)

                        accepted, accepted_issues = await asyncio.to_thread(
                            delivery_module.recover_delivery,
                            root,
                            bound_task,
                            expected,
                            settings,
                        )
                        if revision_gate and accepted is not None:
                            audit.record(
                                "runtime",
                                "revision_accepted_rejected",
                                version=accepted.version,
                            )
                            accepted = None
                            accepted_issues = [
                                *accepted_issues,
                                {
                                    "type": "revision_review_required",
                                    "detail": (
                                        "修订任务不能沿用既有验收；请先对照当前原图定位差异并重新验收。"
                                    ),
                                },
                            ]
                        if accepted is not None and getattr(gateway, "require_model_confirmation", False):
                            try:
                                confirmations.validate_complete(
                                    tools.TaskStore(root), bound_task, gateway.units
                                )
                            except (OSError, TypeError, ValueError, KeyError) as exc:
                                accepted = None
                                accepted_issues = [
                                    *accepted_issues,
                                    {"type": "model_confirmation_required", "detail": str(exc)[:1000]},
                                ]
                        budget.ensure_open()

                        automatic_result = None
                        scope = bound_booklet.get("investigation")
                        reviewable = scope and not scope["pending"] and expected is None and isinstance(gateway, Gateway)
                        resume_review = (
                            reviewable and accepted is None and not accepted_issues
                            and not revision_gate
                            and gateway.receipt.exists() and confirmations.record_path(gateway.store, bound_task).is_file()
                        )
                        if (scope and scope["automatic"] + len(scope["pending"]) == scope["total"]
                                and (not scope["pending"] or scope["extractable"])
                                and not accepted_issues
                                and (checkpointer is None or await checkpointer.aget_tuple(
                                    {"configurable": {"thread_id": thread_id}}) is None)):
                            if accepted is None and not gateway.revision and not gateway.receipt.exists():
                                progress("running", {"phase": "automatic_extraction"})
                                automatic_result = await gateway.extract_automatically()
                                budget.ensure_open()
                                accepted = None if revision_gate else gateway.delivery
                                audit.record("runtime", "automatic_extraction", delivered=accepted is not None,
                                             pending=len(scope["pending"]),
                                             status="error" if "error" in automatic_result else automatic_result["status"])
                            if accepted is not None and not revision_gate:
                                return await finish_accepted(accepted)

                        if settings.booklet_runtime == "pi":
                            from .pi_booklet import investigate

                            if accepted is not None:
                                return await finish_accepted(accepted)
                            conclusion = await investigate(
                                gateway, budget, source, references, automatic_result,
                                [_confirm_booklet_tool(gateway),
                                 _request_delivery_tool(gateway, revision_finding=settings.revision_finding)], audit,
                            )
                            if gateway.delivery is not None:
                                return await finish_accepted(gateway.delivery)
                            status = "incomplete"
                            gaps = _cleaned_problems(gateway.gaps) or [
                                {"type": "incomplete", "reason": "delivery_not_requested", "detail": conclusion[:1000]}]
                            _record_run_end(audit, status=status, delivery=None, problems=len(gaps),
                                            seconds=round(monotonic() - started, 3))
                            return Review(problems=gaps)

                        skill_files, skill_warnings = load_skill_files(settings)
                        audit.record("runtime", "skills_loaded", count=len(skill_files), warnings=len(skill_warnings))
                        callbacks, langfuse_client = _telemetry(settings, audit)
                        model_audit = next(
                            callback for callback in callbacks
                            if isinstance(callback, _ModelAuditCallback)
                        )
                        active_model = model or build_model(settings)
                        batch_review = None
                        if (
                            not revision_gate
                            and reviewable
                            and (resume_review or automatic_result and automatic_result.get("strings"))
                        ):
                            batch_review = BookletReview(gateway, active_model, callbacks, budget)
                            try:
                                if resume_review:
                                    await batch_review.resume()
                                elif automatic_result is not None:
                                    await batch_review.review(reverse_complete=(
                                        automatic_result["membership_supported"]
                                        == automatic_result["label_bindings_supported"] == automatic_result["strings"]
                                    ))
                            except Exception as exc:
                                if not is_retryable_model_error(exc):
                                    raise
                                audit.record("runtime", "batch_review_interrupted", error=type(exc).__name__)
                            if gateway.delivery is not None:
                                return await finish_accepted(gateway.delivery)
                            if batch_review.latest is not None and automatic_result is not None:
                                if "error" in batch_review.latest:
                                    automatic_result = batch_review.latest
                                else:
                                    automatic_result.update(
                                        status=batch_review.latest["status"],
                                        review=review_context.review_summary(batch_review.latest["review"]))
                        agent = build_booklet_agent(
                            root,
                            gateway,
                            settings,
                            checkpointer,
                            batch_review=batch_review,
                            model=active_model,
                            callbacks=callbacks,
                            skill_files=skill_files,
                            budget=budget,
                            audit=audit,
                        )
                        config = _run_config(thread_id, settings, bound_task, callbacks)

                        snapshot = await agent.aget_state(config) if checkpointer is not None else None
                        messages = snapshot.values.get("messages", []) if snapshot is not None and snapshot.values else []
                        pending = bool(snapshot is not None and snapshot.next)
                        resumed = pending or bool(messages)
                        state_issues = _recovery_issues(snapshot, root, bound_task)
                        recovery_issues = [*state_issues, *accepted_issues]
                        if (
                            not revision_gate
                            and accepted is not None
                            and pending
                            and not accepted_issues
                            and all(
                                item.get("type") == "workspace_revision_mismatch"
                                for item in state_issues
                            )
                            and _pending_accepted_delivery(snapshot, accepted.version)
                        ):
                            gateway.delivery = accepted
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

                        if not revision_gate and accepted is not None and not recovery_issues and not pending:
                            return await finish_accepted(accepted)

                        model_failure: dict[str, Any] | None = None
                        result: Any = None
                        current_input: dict[str, Any] | None = None

                        async def invoke_agent(value: Any) -> Any:
                            try:
                                return await agent.ainvoke(value, config)
                            except GraphRecursionError:
                                if gateway.delivery is None:
                                    raise
                                budget.ensure_open()
                                if checkpointer is None:
                                    return None
                                resumed = await agent.ainvoke(None, config)
                                budget.ensure_open()
                                return resumed

                        start_prompt = _start_prompt(source, references, expected)
                        if batch_review and batch_review.finding:
                            start_prompt += "批量复核尚未完成，检查当前工作稿和以下原图观察。" + json.dumps(
                                batch_review.finding, ensure_ascii=False)
                        if settings.revision_finding:
                            start_prompt += _revision_prompt(
                                settings.revision_finding, workspace_units=gateway.units
                            )
                        if scope and scope["pending"]:
                            if automatic_result is not None and "error" in automatic_result:
                                start_prompt += "局部提取失败，完成分类后核对错误并重新提取。" + automatic_result["error"]
                            elif gateway.receipt.exists():
                                start_prompt += "程序已保存局部工作稿，暂不交付。未变区域可复用测量。"
                            start_prompt += _investigation_prompt(scope)
                        elif automatic_result is not None:
                            if "error" in automatic_result:
                                start_prompt += "自动提取失败，请根据错误核对原图和参数。"
                            else:
                                start_prompt += "全册已自动分类，程序已完成提取。核对以下疑点，修订后再复算。"
                                if automatic_result["review"].get("focus"):
                                    start_prompt += "按 review.focus 各项的 groups 调 review_evidence。"
                            start_prompt += json.dumps(automatic_result, ensure_ascii=False, separators=(",", ":"))
                        elif scope:
                            start_prompt += _investigation_prompt(scope)
                        start_prompt += "本任务使用统一契约 2.0。跨页同名点可通过 registration_controls 提交，提供两页原图引用、对应点、误差容限和依据，最后一对点独立检验。"
                        if recovery_issues:
                            if pending:
                                model_audit.reset_main_call()
                                result = await invoke_agent(None)
                                if model_audit.last_main_error is not None:
                                    model_failure = model_failure_problem(model_audit.last_main_error)
                            if gateway.delivery is None:
                                prompt = _recovery_prompt(recovery_issues)
                                if not resumed:
                                    prompt = f"{start_prompt}\n{prompt}"
                                current_input = {
                                    "messages": [HumanMessage(content=prompt)]
                                }
                                if not resumed:
                                    current_input["files"] = skill_files
                        elif pending:
                            if gateway.delivery is not None:
                                result = await invoke_agent(None)
                            else:
                                current_input = None
                        elif resumed:
                            current_input = {"messages": [HumanMessage(content=CONTINUE_PROMPT)]}
                        else:
                            current_input = {
                                "messages": [HumanMessage(content=start_prompt)],
                                "files": skill_files,
                            }

                        max_continuations = 3
                        continuations = 0
                        previous_truncated = False
                        while model_failure is None and gateway.delivery is None:
                            before = budget.snapshot()
                            model_audit.reset_main_call()
                            budget.ensure_open()
                            result = await invoke_agent(current_input)
                            budget.ensure_open()
                            after = budget.snapshot()
                            delivery = gateway.delivery
                            if delivery is not None:
                                break
                            if model_audit.last_main_error is not None:
                                model_failure = model_failure_problem(model_audit.last_main_error)
                                break
                            main_call = model_audit.last_main_call
                            finish_reason = main_call["finish_reason"] if main_call else None
                            output_tokens = main_call["output_tokens"] if main_call else None

                            truncated = finish_reason == "length" or (
                                finish_reason is None
                                and isinstance(output_tokens, int)
                                and output_tokens >= settings.vlm_max_tokens
                            )
                            tool_activity = after["used"]["tool_calls"] > before["used"]["tool_calls"]
                            progressed = after["progress_events"] > before["progress_events"]
                            validation_gaps = bool(gateway.gaps)
                            if (
                                truncated
                                and previous_truncated
                                and not (tool_activity and progressed)
                            ):
                                audit.record(
                                    "runtime",
                                    "continuation_stopped",
                                    agent_kind="main",
                                    agent_role="lead",
                                    reason="no_progress",
                                    attempts=continuations,
                                )
                                break
                            if not (
                                truncated
                                or (finish_reason == "stop" and tool_activity and progressed)
                            ):
                                break
                            if continuations >= max_continuations:
                                audit.record(
                                    "runtime",
                                    "continuation_stopped",
                                    agent_kind="main",
                                    agent_role="lead",
                                    reason="limit",
                                    attempts=continuations,
                                )
                                break

                            continuations += 1
                            previous_truncated = truncated
                            audit.record(
                                "runtime",
                                "continuation_requested",
                                agent_kind="main",
                                agent_role="lead",
                                attempt=continuations,
                                reason="length" if truncated else "stage",
                                finish_reason=finish_reason,
                                output_tokens=output_tokens,
                            )
                            if validation_gaps:
                                feedback = (
                                    "上次输出达到长度上限，且交付校验已有缺口。请直接调用工具"
                                    "分小步修复缺口并重新申请交付；确认无解时简明说明原因后停止，"
                                    "避免长篇分析占满输出。"
                                )
                            elif truncated:
                                feedback = (
                                    "上次输出达到长度上限，尚未申请交付。不要续写长篇分析；"
                                    "直接调用工具继续，分小步调查和提取，把中间结果落到工具或工作产物，"
                                    "具备条件时调用 request_delivery(decision=...)。"
                                )
                            else:
                                feedback = (
                                    "当前尚未申请交付。请直接调用工具分小步继续调查或提取，"
                                    "避免长篇分析占满输出，"
                                    "具备条件时调用 request_delivery(decision=...)。"
                                )
                            feedback_message = HumanMessage(content=feedback)
                            if checkpointer is not None:
                                current_input = {"messages": [feedback_message]}
                            else:
                                current_messages = (
                                    result.get("messages", []) if isinstance(result, dict) else []
                                )
                                prior_messages = (
                                    list(current_messages) if isinstance(current_messages, list) else []
                                )
                                prior_files = result.get("files") if isinstance(result, dict) else None
                                current_input = {
                                    "messages": [*prior_messages, feedback_message],
                                    "files": prior_files if isinstance(prior_files, dict) else skill_files,
                                }

                        budget.ensure_open()
                        if batch_review is not None and model_failure is None:
                            await batch_review.finish_pending()
                        delivery = gateway.delivery
                        budget.ensure_open()
                        if delivery is not None:
                            problems: list[dict[str, Any]] = []
                            status = "delivered"
                            if freeze_after_delivery:
                                await _freeze_delivery(root, bound_task, delivery, audit)
                        else:
                            problems = [*recovery_issues, *_cleaned_problems(gateway.gaps)]
                            if model_failure is not None:
                                problems.append(model_failure)
                            elif not problems:
                                problems = [{
                                    "type": "incomplete",
                                    "reason": "delivery_not_requested",
                                    "detail": _last_ai_text(result)[:1000],
                                }]
                            status = "incomplete"
                        _record_run_end(
                            audit,
                            status=status,
                            delivery=delivery.version if delivery is not None else None,
                            problems=len(problems),
                            seconds=round(monotonic() - started, 3),
                        )
                        return Review(problems=problems, delivery=delivery)

                return await budget.run_until_deadline(execute)
            except TaskBudgetExceeded as exc:
                status = "incomplete"
                problems = [exc.problem()]
                _record_run_end(audit, status=status, delivery=None, problems=1,
                                seconds=round(monotonic() - started, 3))
                return Review(problems=problems, delivery=None)
            except GraphRecursionError:
                problems = [{
                    "type": "budget_exceeded",
                    "reason": "recursion_limit",
                    "limit": settings.recursion_limit,
                }]
                status = "incomplete"
                _record_run_end(audit, status=status, problems=1,
                                seconds=round(monotonic() - started, 3))
                return Review(problems=problems, delivery=None)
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
        try:
            _close_telemetry(langfuse_client, audit)
        finally:
            from pv_topology.extract.sources import clear_source_caches
            from pv_topology.tools.booklet import clear_render_cache

            try:
                clear_source_caches()
            finally:
                try:
                    delivery_module.clear_verified_regions()
                finally:
                    clear_render_cache()
