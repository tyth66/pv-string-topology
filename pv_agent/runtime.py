"""Coordinate one Pi station investigation, its budget and the deterministic delivery gate."""

from __future__ import annotations
from pv_topology.contracts.boundary import DELIVERY_BOUNDARY_ERRORS, boundary_adapter
import asyncio
from collections.abc import Mapping
from contextlib import nullcontext
import json
from pathlib import Path, PurePosixPath
import threading
from time import monotonic
from typing import Any

from langchain_core.tools import StructuredTool
from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode
from pydantic import BaseModel, ConfigDict, Field
from pv_topology import tools
from pv_topology.contracts.drawing import uid as drawing_unit_uid
from pv_topology.tools.candidate_versions import freeze_candidate_selection

from . import delivery as delivery_module
from .budget import TaskBudget, TaskBudgetExceeded
from .delivery import DeliveryReceipt, Review
from pv_topology.interfaces.compute import calculate, calculation_session

from .gateway import Gateway, WRITE_TOOLS, client_for
from .model_errors import PiModelError
from .pi_review import ReviewTools, review_originals
from .review_json import parse_review
from .settings import AgentSettings


TRACER = trace.get_tracer(__name__)
SKILLS_ROOT = Path(__file__).resolve().parent / "skills"
SKILL_SOURCE = "/skills/"


LEAD_PROMPT = """你是电站主 Agent。目标是全册不漏接线，核对逆变器、MPPT、组串、组件归属与接入顺序。无需判定串内正负方向，不为此补图或改稿。保留方向缺口。
新任务第一步只调用 drawing_facts 的 prepare。它生成 facts.json，独立验算并在无阻断时逐幅复核所有 PDF 和 CAD 原图。已有稿先核对剩余疑点。source_coverage 未完成时用 survey 补齐，再按疑点用 view 查看细节。需要高级工具再用 run_engine。
observations 是独立审图员逐幅查看原件的记录。排查漏页，对照独立识别的 source_counts（每个视图中直接识别的走线、成员和表行，详图和总图可能重叠）、草稿 draft 和逐字段 verification_counts（含跨图核实的关系）。图上未列逐串 MPPT 时保留缺口，发布后另由实际设备提供。无外部预期且未改判时无需另登记数量。禁止用草稿反填原图计数。改判需独立原图复核和差异依据。
全册原图和独立验算一致、没有阻断且认可 prepare 原稿时，只调用 drawing_facts 的 approve，传 action 和 basis（简述原图、数量和差异依据），工具会复核并提交。无需读取 inventory、重算脚本或重复看图。仅对可能漏页、归属或数量冲突等具体疑点查局部原图或图元。
原件索引在 /inputs/inventory.json，main 和 ref 是文件别名，不代表用途。文字与图面冲突时保留两者及位置，成员顺序缺证时保留缺口，不补造证据。可自由编程、读取原件或调用视觉与专业工具。/opt/pv 中的 pv_topology.engineering 提供 workspace.page、wiring.observe、access.observe、facts.new 和 compose.from_pages。
只有改稿后才要再 validate、复跑采纳的程序计算。引擎计算由服务复跑。其他稿件用 review，传末次 facts_digest、最新 coverage_id 和复核依据 basis，原样提交返回的 submission。无法唯一确认的关系保留未决并说明依据。"""

ENGINE_GUIDANCE = """有工作稿（含 needs_correction）就立即用 drawing_facts 的 from_engine。首次成稿用 bash 执行 cp -n <返回的file> facts.json，紧接着 validate。PDF 连续调用 survey 逐幅核查原图直至 complete=true。CAD 用 view、coverage。
按 by_primary_unit 核对全册页别和遗漏。membership_counts 和 membership_examples 是草稿与接入表的对照线索。独立验算看 verification_counts、阻断和未决示例。用原图核对数量、inferred_labels、reasoned_fields 和可疑位置，必要时放大。无需判定串内正负方向，保留 undirected_paths 无向相邻候选和方向缺口。
服务自动复算引擎证明。仅围绕具体疑点读取文件或查询局部图元。无阻断且原图一致时不必再打印索引、用脚本重算全站统计或重复 validate。修订稿须重新验算。
全册预期组串数依据设计说明、接入表和图面路径自主提出，冲突用 review_evidence 核查，以实际绘线为准。无外部或先前预期且有明确原图依据时，首个自主值直接用 record_string_count(count, unit_id, source_ref, basis)，source_ref 来自 can_cite=true 的非叠加 view_unit。另有疑点时可用 independent_review。改动外部 expected 或先前记录值须填写 difference_basis 并附独立复核返回且数量一致的 independent_review_id。
补看原图会更新 coverage_id。使用末次 validate 的 facts_digest、最新 coverage_id 和原图依据 basis 调用 review，缺最新值时用 coverage 查询。通过后原样提交 submission，纯引擎稿只传 action=submit、review_id。"""

REVIEWER_PROMPT = """你是独立复核子智能体。只根据本册原图和本次结构化单元范围独立取证。
你没有主智能体的历史、候选、叠加图或预测；不要询问或推测主智能体结论。
先对每个授权单元单独调用 view_unit，unit_id 用一个字符串，PDF 用 scale=1，无 bbox。可在同一轮分别调用。多页合图会因限额缩小。每页都须在本次会话取得 count_view=true 的整幅非叠加原图，再按需裁剪细查。任一页只有缩略图或局部图时，string_count 填 null。
若整幅原图足以独立判断整册可见组串数，最终回答只输出一个完整 JSON 对象，结构固定为：
{"observations":"<直接观察、定位和不确定处>","string_count":{"count":<非负整数>,"basis":"<整图核查理由>"}}
或者仅输出一个只包含该 JSON 对象的完整代码块。不要在 JSON 前后添加解释或示例。
数量只能来自本次原图观察。无法判断整册数量时，将 string_count 设为 null。"""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class IndependentReviewInput(_StrictModel):
    unit_ids: list[str] = Field(min_length=1, description="需要独立查看的结构化单元标识列表")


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
                           and event["tool"] in WRITE_TOOLS]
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
) -> tuple[dict[str, str], list[str]]:
    """Load bundled and verified skill text within the Pi input limits."""
    skill_root = (root or SKILLS_ROOT).resolve()
    files: dict[str, str] = {}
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

        pending: dict[str, str] = {}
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
            pending[f"{SKILL_SOURCE}{file_relative.as_posix()}"] = text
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
        files[virtual_path] = text
        loaded_skills += 1
    return files, warnings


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


def _validated_unit_scope(
    gateway: Gateway,
    settings: AgentSettings,
    unit_ids: list[str],
) -> list[str]:
    if not isinstance(unit_ids, list) or not unit_ids:
        raise ValueError("unit_ids must be a non-empty list")
    if len(unit_ids) > settings.review_max_units:
        raise ValueError(f"At most {settings.review_max_units} unit_ids may be selected at once")
    resolved = [gateway.engine_unit_id(unit_id) for unit_id in unit_ids]
    unknown = [uid for uid, engine in zip(unit_ids, resolved) if engine not in gateway.units]
    if not unknown and len(set(resolved)) != len(unit_ids):
        raise ValueError("unit_ids must not contain duplicates")
    if unknown:
        raise ValueError(f"Unknown or unauthorized unit_ids: {unknown[:8]}")
    return list(unit_ids)


def _booklet_instructions(gateway):
    finding = gateway.settings.revision_finding
    scope = gateway.booklet.get("investigation")
    if parent := gateway.settings._fact_parent:
        guidance = (f"请核查 /inputs/parent.json 中的原组串 {parent.local_id}，保留组串和组件 ID，"
                    f"facts.json 的 parent 填 {parent.version}。回查原图后用 drawing_facts 的 review "
                    "说明 difference_basis，再用 submit 提交修订。父版的引擎证明绑定原任务；"
                    "修订稿须移除旧 computations 或由当前引擎重新导出，改判字段提供新的原图或计算证据。")
    elif finding:
        guidance = _revision_prompt(finding, workspace_units=gateway.units)
    elif gateway.receipt.exists():
        guidance = ("已有局部工作稿，先核对剩余疑点，再重新提取。" if scope and scope["pending"]
                    else "程序已完成提取，可用 review_evidence 核实疑点。")
    else:
        guidance = ""
    return guidance + LEAD_PROMPT


def _booklet_tools(gateway, budget, audit):
    settings = gateway.settings
    available = [_independent_review_tool(gateway, settings, budget, audit)]

    async def run_engine():
        await gateway.prepare_engine(measure=True)
        scope = gateway.booklet["investigation"]
        result = {"instructions": ENGINE_GUIDANCE, "investigation": scope}
        if scope["pending"]:
            result["guidance"] = _investigation_prompt(scope)
        if not scope["pending"] or scope["extractable"]:
            result.update(await gateway.extract_automatically())
        return result

    available.append(StructuredTool.from_function(
        coroutine=run_engine, name="run_engine",
        description="按需运行图纸分类和提取，生成可复核的工作稿，返回待查范围和试算结果。",
    ))
    return available


def _independent_review_tool(gateway, settings, budget, audit):
    async def independent_review(unit_ids: list[str]) -> str:
        scope = _validated_unit_scope(gateway, settings, unit_ids)
        with gateway.review_session():
            observations = await review_originals(
                settings, REVIEWER_PROMPT + "\n授权单元 " + json.dumps(scope), role="reviewer",
                tools=ReviewTools(gateway, scope), budget=budget, audit=audit,
            )
            if not observations:
                raise ValueError("Independent reviewer returned no observations; retry the review")
            stripped = observations.strip()
            payload = None
            if not stripped.startswith("```") or stripped.endswith("\n```"):
                try:
                    payload = parse_review(stripped)
                except ValueError:
                    payload = None
            observations_text = observations
            independent_observation = None
            if isinstance(payload, dict) and set(payload) == {"observations", "string_count"}:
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


def _investigation_prompt(scope):
    prefix = (f"全册 {scope['total']} 个单元，程序已分类 {scope['automatic']} 个。"
              "已分类单元无需重报分类，验收时仍须核对原图。")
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
    sections = [prefix, "分类阶段先调查下列疑点。"]
    if whole:
        sections.append("按原因分组整幅查看，每批最多八个单元。" + json.dumps(whole, ensure_ascii=False))
    if frames:
        sections.append("CAD 可按这些候选框局部核对。" + json.dumps(frames))
    if crops:
        sections.append('下列接线页仅需 view_unit(unit_id, bbox) 看编号区。若为图例，提交 decision="extract"、'
                        'roles=["wiring"] 和 reason。若有接入表或范围不清，再看整页划区。' + json.dumps(crops))
    return "".join(sections) + "只为待查单元提交 classify_units。完成后调用 extract，按差异和 review.focus 局部复核。"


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


async def run_station_agent(
    root: Path,
    source: str,
    references: dict[str, str],
    settings: AgentSettings,
    expected: int | None,
    thread_id: str,
    progress: Any,
    *,
    freeze_after_delivery: bool = True,
) -> Review:
    """Run or resume one autonomous station task and return the deterministic delivery review.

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
    audit.record(
        "runtime",
        "run_start",
        model=settings.vlm_model,
        expected=expected,
        runtime="pi",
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
                    nonlocal status
                    budget.ensure_open()
                    progress("running", {"phase": "bind", "model": settings.vlm_model})
                    async with calculation_session(audit), client_for(root) as client:
                        gateway = Gateway(root, client, settings, expected, progress)
                        await gateway.bind(source, references, inventory_only=True)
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

                        accepted, accepted_issues = None, []
                        if (root / "accepted.json").is_file():
                            accepted, accepted_issues = await calculate(
                                "recover_delivery", delivery_module.recover_delivery, root,
                                bound_task, expected, settings,
                            )
                        budget.ensure_open()

                        if accepted is not None:
                            return await finish_accepted(accepted)

                        from .pi_booklet import investigate

                        skills, warnings = load_skill_files(settings)
                        audit.record("runtime", "skills_loaded", count=len(skills), warnings=warnings)
                        progress("running", {"phase": "investigate"})
                        try:
                            conclusion = await investigate(
                                gateway, budget, source, references,
                                _booklet_tools(gateway, budget, audit), audit,
                                instructions=_booklet_instructions(gateway), skills=skills,
                                recovery_issues=accepted_issues,
                            )
                        except PiModelError as exc:
                            gateway.gaps = [*gateway.gaps, exc.problem]
                            conclusion = str(exc)
                        budget.ensure_open()
                        if gateway.delivery is not None:
                            return await finish_accepted(gateway.delivery)
                        status = "incomplete"
                        gaps = _cleaned_problems(gateway.gaps or accepted_issues) or [
                            {"type": "incomplete", "reason": "delivery_not_requested", "detail": conclusion[:1000]}]
                        _record_run_end(audit, status=status, delivery=None, problems=len(gaps),
                                        stop_reason=gaps[0].get("reason") or gaps[0].get("type"),
                                        seconds=round(monotonic() - started, 3))
                        return Review(problems=gaps)

                return await budget.run_until_deadline(execute)
            except TaskBudgetExceeded as exc:
                status = "incomplete"
                problems = [exc.problem()]
                _record_run_end(audit, status=status, delivery=None, problems=1,
                                stop_reason=exc.reason, budget=budget.snapshot(),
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
        from pv_topology.extract.sources import clear_source_caches
        from pv_topology.tools.booklet import clear_render_cache
        try:
            clear_source_caches()
        finally:
            clear_render_cache()
