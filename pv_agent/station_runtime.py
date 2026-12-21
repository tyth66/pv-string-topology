"""Station-level orchestration over independently reviewed drawing booklets."""

from __future__ import annotations

from collections.abc import Callable, Mapping
import inspect
import json
from pathlib import Path, PurePosixPath
import shutil
from typing import Any

from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field
from typing import Literal

from pv_topology.contracts import merge_station_snapshots, validate_station_job
from pv_topology.extract.region_extraction import fingerprint
from pv_topology.workspace.io import read_json, write_json_atomic
from pv_topology.workspace.store import station_inputs

from . import station_confirmations
from .delivery import AcceptedStation, Review
from .gateway import Gateway, client_for
from .model import build_model
from .runtime import AgentAudit, AgentFactory
from .settings import AgentSettings
from .station_state import StationReviewStateStore


class StationRegistrationDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registration_id: str = Field(min_length=1)
    judgment: Literal["matched", "not_matched", "uncertain"]
    status: Literal["confirmed", "inferred", "unresolved"]
    evidence_class: Literal["direct", "inferred", "unresolved"]
    basis: list[Literal["title", "number", "geometry"]] = Field(min_length=1)
    reason: str = Field(min_length=1)


class ConfirmStationRegistrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    unit_ids: list[str] = Field(min_length=1)
    source_refs: list[dict[str, Any]] = Field(min_length=1)
    observation: str = Field(min_length=1)
    decisions: list[StationRegistrationDecisionInput] = Field(min_length=1)


def _station_progress_path(root: Path) -> Path:
    return root / "station_progress.json"


def _save_station_progress(root: Path, progress: Mapping[str, Any]) -> None:
    write_json_atomic(_station_progress_path(root), dict(progress))


def _load_station_progress(root: Path, booklet_ids: list[str]) -> dict[str, Any]:
    path = _station_progress_path(root)
    if not path.is_file():
        return {"booklets": {booklet_id: {"status": "pending"} for booklet_id in booklet_ids},
                "phase": "booklets"}
    progress = read_json(path)
    if not isinstance(progress, dict) or set(progress) != {"booklets", "phase"}:
        raise ValueError("Station progress has an invalid shape")
    rows = progress["booklets"]
    if not isinstance(rows, dict) or set(rows) != set(booklet_ids):
        raise ValueError("Station progress does not match the station job")
    return progress


def _record_progress(root: Path, state: dict[str, Any], progress, phase: str, booklet_id=None, **detail):
    state["phase"] = phase
    if booklet_id is not None:
        state["booklets"][booklet_id] = {"status": phase, **detail}
    _save_station_progress(root, state)
    state_phase = {
        "merging": "compiling",
        "station_registration_review": "station_review",
        "merged": "ready_to_publish",
    }.get(phase, phase)
    StationReviewStateStore(root, list(state["booklets"])).transition(
        phase=state_phase,
        booklet_id=booklet_id,
        detail=detail,
    )
    progress("running", {"phase": phase, "booklet_id": booklet_id, "booklets": state["booklets"], **detail})


def _registration_targets(snapshot):
    return [row["uid"] for row in snapshot.topology.get("cross_file_registrations", [])]


def _station_review_thread_id(station_id: str) -> str:
    return f"{station_id}:station-review"


def _copy_station_review_inputs(root: Path, review_root: Path, document: Mapping[str, Any]) -> None:
    review_root.mkdir(parents=True, exist_ok=True)
    for booklet in document["booklets"]:
        for name in (booklet["source"], *booklet["references"]):
            source = root.joinpath(*PurePosixPath(name).parts)
            destination = review_root.joinpath(*PurePosixPath(name).parts)
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, destination)


def _station_review_source_refs(gateway: Gateway) -> dict[str, dict[str, Any]]:
    return {
        entry["unit_id"]: entry["source_ref"]
        for entry in gateway.store.read_artifact(gateway.task, "units")["units"]
    }


def _map_review_ref(source_ref, gateway, snapshot, station_id):
    unit_ref = _station_review_source_refs(gateway).get(source_ref["unit_id"])
    if unit_ref is None:
        raise ValueError(f"Unknown station review unit: {source_ref.get('unit_id')}")
    source_id = unit_ref.get("source_id", "main")
    booklet_ids = [row["booklet_id"] for row in snapshot.topology.get("booklets", [])]
    source_booklet = booklet_ids[0] if source_id == "main" else source_id
    if source_booklet not in booklet_ids:
        raise ValueError(f"Station review source does not map to a booklet: {source_id}")
    main_sources = [
        row for row in snapshot.evidence.get("sources", [])
        if row.get("booklet_id") == source_booklet and row.get("role") == "main"
    ]
    if len(main_sources) != 1:
        raise ValueError(f"Booklet {source_booklet} must have exactly one main source")
    main_source_uid = main_sources[0]["uid"]
    candidates = [
        row for row in snapshot.evidence.get("units", [])
        if row.get("booklet_id") == source_booklet
        and row.get("source_uid") == main_source_uid
        and row.get("page") == unit_ref.get("page")
        and row.get("layout") == unit_ref.get("layout")
    ]
    if len(candidates) != 1:
        detail = "no matching page" if not candidates else "multiple matching pages"
        raise ValueError(f"Station review source does not map to exactly one unit in {source_booklet}: {detail}")
    unit = candidates[0]
    frame = next(row for row in snapshot.topology["coordinate_frames"] if row["uid"] == unit["frame_uid"])
    bbox = source_ref.get("bbox") or frame["bounds"]
    evidence_uid = fingerprint({"station_id": station_id, "source_ref": source_ref})[:32]
    return {
        "uid": f"ev_station_registration_{evidence_uid}",
        "unit_uid": unit["uid"],
        "coordinate_frame_uid": frame["uid"],
        "bbox": list(bbox),
        "description": "模型确认跨册匹配所查看的原图证据",
    }


def _apply_registration_decisions(snapshot, document, gateway, station_id):
    decisions = {}
    evidence_by_registration = {}
    for batch in document["batches"]:
        refs = [_map_review_ref(source_ref, gateway, snapshot, station_id) for source_ref in batch["source_refs"]]
        for decision in batch["decisions"]:
            registration_id = decision["registration_id"]
            if registration_id in decisions and decisions[registration_id] != decision:
                raise ValueError(f"Station registration has conflicting decisions: {registration_id}")
            decisions[registration_id] = decision
            rows = evidence_by_registration.setdefault(registration_id, {})
            for ref in refs:
                rows[ref["uid"]] = ref
    missing = sorted(set(_registration_targets(snapshot)) - decisions.keys())
    if missing:
        raise ValueError(f"Station registration confirmation is missing registrations: {missing[:20]}")
    registrations = []
    evidence_rows = {}
    for registration in snapshot.topology["cross_file_registrations"]:
        decision = decisions[registration["uid"]]
        refs = list(evidence_by_registration[registration["uid"]].values())
        evidence_rows.update(evidence_by_registration[registration["uid"]])
        evidence_uids = [row["uid"] for row in refs]
        basis = {
            field: evidence_uids if field in decision["basis"] else []
            for field in ("title", "number", "geometry")
        }
        registrations.append({
            **registration,
            "judgment": decision["judgment"],
            "status": decision["status"],
            "evidence_class": decision["evidence_class"],
            "basis": basis,
            "evidence_uids": evidence_uids,
            "reason": decision["reason"],
        })
    return registrations, list(evidence_rows.values())


async def _review_station_registrations(
    root,
    document,
    snapshot,
    settings,
    model,
    progress,
    checkpointer,
    station_thread_id,
):
    if not snapshot.topology.get("cross_file_registrations"):
        return [], [], None
    review_root = root / "station-review"
    _copy_station_review_inputs(root, review_root, document)
    first = document["booklets"][0]
    references = {
        booklet["booklet_id"]: booklet["source"]
        for booklet in document["booklets"][1:]
    }
    async with client_for(review_root) as client:
        gateway = Gateway(review_root, client, settings, None, progress)
        await gateway.bind(first["source"], references)
        expected_ids = _registration_targets(snapshot)
        pending_registration_ids = set(expected_ids)

        if station_confirmations.record_path(review_root).is_file():
            document_record = None
            try:
                document_record = station_confirmations._load_document(review_root)
                document_record, summary = station_confirmations.validate_complete(
                    gateway.store, review_root, gateway.task, expected_ids
                )
            except ValueError as exc:
                if "missing registrations" not in str(exc):
                    return [], [], {
                        "type": "station_model_confirmation_required",
                        "detail": str(exc)[:1000],
                    }
            except (OSError, TypeError, KeyError) as exc:
                return [], [], {
                    "type": "station_model_confirmation_required",
                    "detail": str(exc)[:1000],
                }
            else:
                registrations, evidence_rows = _apply_registration_decisions(
                    snapshot, document_record, gateway, document["job_id"]
                )
                return registrations, evidence_rows, {"summary": summary, "document": document_record}
            pending_registration_ids -= {
                decision["registration_id"]
                for batch in document_record["batches"]
                for decision in batch["decisions"]
            }

        review_registrations = [
            row for row in snapshot.topology["cross_file_registrations"]
            if row["uid"] in pending_registration_ids
        ]

        async def confirm_station_registration(
            unit_ids, source_refs, observation, decisions
        ):
            batch = station_confirmations.record_batch(
                gateway.store,
                review_root,
                gateway.task,
                unit_ids=unit_ids,
                source_refs=source_refs,
                observation=observation,
                decisions=[item.model_dump(mode="json") for item in decisions],
                model=settings.vlm_model,
                expected_ids=expected_ids,
            )
            return json.dumps(batch, ensure_ascii=False)

        confirm_tool = StructuredTool.from_function(
            coroutine=confirm_station_registration,
            name="confirm_station_registration",
            description=(
                "提交跨册注册判断。先使用 view_unit 查看每个相关原图单元，再为传入的 registration_id "
                "逐项提交 matched、not_matched 或 uncertain，区分 confirmed、inferred、unresolved，"
                "并列出 title、number、geometry 证据类别。"
            ),
            args_schema=ConfirmStationRegistrationInput,
        )
        prompt = (
            "这是一个电站多册图纸的跨文件匹配复核。你只能通过原图工具观察，程序负责最终编译。\n"
            "必须查看与判断相关的原图，再调用 confirm_station_registration。每个 registration_id 只能提交一次，"
            "所有 registration_id 都必须覆盖。直接证据用 confirmed/direct，高可信推断用 inferred/inferred，"
            "无法确定用 unresolved/unresolved。\n"
            "跨册关系候选如下：\n"
            + json.dumps(review_registrations, ensure_ascii=False)
            + "\n站级原图单元如下：\n"
            + json.dumps(gateway.booklet["units"], ensure_ascii=False)
        )
        audit = AgentAudit(review_root)
        audit.record(
            "runtime",
            "run_start",
            agent_role="station-reviewer",
            thread_id=station_thread_id,
            checkpointer=type(checkpointer).__name__ if checkpointer is not None else None,
        )
        agent = AgentFactory(
            review_root,
            gateway,
            settings,
            model,
            checkpointer=checkpointer,
            audit=audit,
        ).build(
            role="station-reviewer",
            tools=[*gateway.available("reviewer"), confirm_tool],
            system_prompt=(
                "你是站级跨册注册复核智能体。只根据本次任务的原图和候选关系判断，"
                "不得直接修改拓扑。完成所有关系判断后调用 confirm_station_registration。"
            ),
            name="pv-station-registration-reviewer",
        )
        await agent.ainvoke(
            {"messages": [HumanMessage(content=prompt)]},
            config={
                "configurable": {"thread_id": station_thread_id},
                "recursion_limit": settings.recursion_limit,
                "metadata": {
                    "pv_task_id": document["job_id"],
                    "pv_agent_kind": "main",
                    "pv_agent_role": "station-reviewer",
                },
            },
        )
        try:
            document_record, summary = station_confirmations.validate_complete(
                gateway.store, review_root, gateway.task, expected_ids
            )
        except (OSError, TypeError, ValueError, KeyError) as exc:
            return [], [], {"type": "station_model_confirmation_required", "detail": str(exc)[:1000]}
        registrations, evidence_rows = _apply_registration_decisions(
            snapshot, document_record, gateway, document["job_id"]
        )
        return registrations, evidence_rows, {"summary": summary, "document": document_record}


def _copy_booklet_inputs(root: Path, booklet_root: Path, booklet: Mapping[str, Any]) -> None:
    for name in (booklet["source"], *booklet["references"]):
        source = root.joinpath(*PurePosixPath(name).parts)
        if not source.is_file():
            raise FileNotFoundError(f"Booklet input is missing: {name}")
        destination = booklet_root.joinpath(*PurePosixPath(name).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)


def _booklet_problem(booklet_id: str, problem: Any) -> dict[str, Any]:
    if isinstance(problem, Mapping):
        return {"booklet_id": booklet_id, **dict(problem)}
    return {"booklet_id": booklet_id, "type": "booklet_runtime", "detail": str(problem)}


async def run_station(
    root: Path,
    station_job: Mapping[str, Any],
    settings: Any,
    expected: int | None,
    thread_id: str,
    checkpointer: Any | None,
    progress: Callable[[str, Mapping[str, Any]], Any],
    *,
    booklet_runtime: Callable[..., Any] | None = None,
    freeze_after_delivery: bool = False,
    model: Any | None = None,
) -> Review:
    """Run every booklet, then compile one station snapshot from accepted booklet snapshots."""
    root = Path(root).resolve()
    document = validate_station_job(station_job)
    if document["job_id"] != thread_id and not thread_id.startswith(document["job_id"] + ":"):
        raise ValueError("station runtime thread_id does not belong to the station job")
    if booklet_runtime is None:
        from .runtime import run_booklet

        booklet_runtime = run_booklet

    booklet_ids = [booklet["booklet_id"] for booklet in document["booklets"]]
    station_state = _load_station_progress(root, booklet_ids)
    StationReviewStateStore(root, booklet_ids).load()
    StationReviewStateStore(root, booklet_ids).transition(phase="booklet_processing")
    accepted = []
    problems = []
    booklet_expected = expected if len(document["booklets"]) == 1 else None
    for booklet in document["booklets"]:
        booklet_id = booklet["booklet_id"]
        booklet_root = root / "booklets" / booklet_id
        booklet_root.mkdir(parents=True, exist_ok=True)
        _copy_booklet_inputs(root, booklet_root, booklet)
        references = {f"ref{index}": name for index, name in enumerate(booklet["references"], start=1)}
        delivery = None
        booklet_problems = []
        try:
            booklet_document = read_json(booklet_root / "booklet.json")
            saved_task_id = booklet_document.get("task_id") if isinstance(booklet_document, dict) else None
            if isinstance(saved_task_id, str):
                from .delivery import recover_delivery

                delivery, recovery_problems = recover_delivery(
                    booklet_root, saved_task_id, booklet_expected, settings
                )
                booklet_problems.extend(recovery_problems)
        except (OSError, TypeError, ValueError, KeyError):
            delivery = None
        if delivery is None:
            _record_progress(root, station_state, progress, "running", booklet_id)
            kwargs = {"freeze_after_delivery": freeze_after_delivery}
            if model is not None:
                kwargs["model"] = model
            result = booklet_runtime(
                booklet_root,
                booklet["source"],
                references,
                settings,
                booklet_expected,
                f"{thread_id}:{booklet_id}",
                checkpointer,
                progress,
                **kwargs,
            )
            if inspect.isawaitable(result):
                result = await result
            delivery = result.delivery
            booklet_problems = list(result.problems)
        if delivery is None:
            _record_progress(root, station_state, progress, "failed", booklet_id,
                             problem_count=len(booklet_problems))
            problems.extend(_booklet_problem(booklet_id, problem) for problem in booklet_problems)
            if not booklet_problems:
                problems.append(_booklet_problem(booklet_id, "Booklet did not produce an accepted delivery"))
            continue
        confirmation = delivery.snapshot.evidence.get("model_confirmation")
        if not isinstance(confirmation, dict) or not isinstance(confirmation.get("batches"), list):
            problem = {
                "booklet_id": booklet_id,
                "type": "model_confirmation_required",
                "detail": "Accepted booklet snapshot has no complete model confirmation record",
            }
            _record_progress(root, station_state, progress, "failed", booklet_id, problem_count=1)
            problems.append(problem)
            continue
        _record_progress(root, station_state, progress, "completed", booklet_id,
                         version=delivery.version)
        accepted.append((booklet_id, delivery.snapshot))

    if problems:
        _record_progress(root, station_state, progress, "failed", problem_count=len(problems))
        return Review(problems)
    station_inputs_path = root / ".station-inputs.json"
    inputs = json.loads(station_inputs_path.read_text(encoding="utf-8"))
    if not isinstance(inputs, dict):
        raise ValueError("Station input contract must be an object")
    _record_progress(root, station_state, progress, "booklet_barrier")
    _record_progress(root, station_state, progress, "candidate_generation")
    _record_progress(root, station_state, progress, "merging")
    snapshot = merge_station_snapshots(
        document["job_id"], document["project"], accepted, expected=document["expected"]
    )
    station_confirmation = None
    registration_evidence = []
    registrations = []
    active_model = model
    if active_model is None and isinstance(settings, AgentSettings):
        active_model = build_model(settings)
    if active_model is not None and snapshot.topology.get("cross_file_registrations"):
        _record_progress(root, station_state, progress, "station_registration_review")
        station_thread_id = _station_review_thread_id(document["job_id"])
        registrations, registration_evidence, review = await _review_station_registrations(
            root,
            document,
            snapshot,
            settings,
            active_model,
            progress,
            checkpointer,
            station_thread_id,
        )
        if isinstance(review, dict) and review.get("type"):
            _record_progress(root, station_state, progress, "failed", detail=review)
            return Review([review])
        station_confirmation = review
        snapshot = merge_station_snapshots(
            document["job_id"],
            document["project"],
            accepted,
            registrations=registrations,
            expected=document["expected"],
            registration_evidence=registration_evidence,
            station_confirmation=station_confirmation,
        )
    elif snapshot.topology.get("cross_file_registrations"):
        _record_progress(root, station_state, progress, "failed", detail={
            "type": "station_model_confirmation_required",
            "detail": "Multiple booklets require station-level model confirmation before delivery",
        })
        return Review([{
            "type": "station_model_confirmation_required",
            "detail": "Multiple booklets require station-level model confirmation before delivery",
        }])
    _record_progress(root, station_state, progress, "merged", booklet_count=len(accepted))
    normalized_inputs = station_inputs(document["job_id"], inputs)
    version = snapshot.version(document["job_id"], inputs["created_at"])
    return Review([], AcceptedStation(
        inputs_digest=fingerprint(normalized_inputs),
        version=version,
        status=snapshot.report["status"],
        input_hashes={name: row["sha256"] for name, row in inputs["files"].items()},
        result={"task_id": document["job_id"], "source": "station"},
        decision="已完成各册独立验收并合并站级快照，跨册未决关系已显式登记。",
        provenance={
            "tool": "run_station",
            "booklets": [booklet_id for booklet_id, _ in accepted],
            "evidence_summary": snapshot.report["evidence_summary"],
            "station_confirmation": station_confirmation["summary"] if station_confirmation else None,
        },
        snapshot=snapshot,
    ))
