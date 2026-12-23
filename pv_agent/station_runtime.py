"""Station-level orchestration over independently reviewed drawing booklets."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
import inspect
import json
from pathlib import Path, PurePosixPath
from typing import Any

from langchain_core.messages import HumanMessage
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, ConfigDict, Field

from pv_topology.contracts import merge_station_snapshots, validate_station_job
from pv_topology.contracts.evidence import EvidenceClass, ResolutionStatus
from pv_topology.contracts.registration import RegistrationBasis, RegistrationJudgment
from pv_topology.contracts.station_job import booklet_inputs, joint_booklet
from pv_topology.contracts.artifacts import fingerprint
from pv_topology.workspace.io import link_drawing, read_json, write_json_atomic
from pv_topology.workspace.store import bind_station, station_inputs

from . import station_confirmations
from .budget import TaskBudgetExceeded, station_shared_budget, task_timeout
from .delivery import AcceptedStation, Review
from .gateway import Gateway, client_for
from .model import build_model
from .runtime import AgentAudit, AgentFactory
from .settings import AgentSettings
from .station_state import StationReviewStateStore


STATION_REVIEW_MAX_CANDIDATES = 4
STATION_REVIEW_MAX_UNITS = 8


class StationRegistrationDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    registration_id: str = Field(min_length=1)
    judgment: RegistrationJudgment
    status: ResolutionStatus
    evidence_class: EvidenceClass
    basis: list[RegistrationBasis] = Field(min_length=1)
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


async def _record_progress(root: Path, state: dict[str, Any], progress, phase: str, booklet_id=None, **detail):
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
    await asyncio.to_thread(
        progress, "running", {"phase": phase, "booklet_id": booklet_id, "booklets": state["booklets"], **detail}
    )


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
            link_drawing(source, destination)


def _station_review_inputs(document: Mapping[str, Any]):
    booklets = document["booklets"]
    references = {}
    source_booklets = {"main": booklets[0]["booklet_id"]}
    for index, booklet in enumerate(booklets[1:], start=1):
        alias = f"ref{index}"
        references[alias] = booklet["source"]
        source_booklets[alias] = booklet["booklet_id"]
    return booklets[0]["source"], references, source_booklets


async def _wiring_booklet(root, document, settings, progress):
    """Reuse the station review inventory to identify an unambiguous joint extraction."""
    review_root = root / "station-review"
    _copy_station_review_inputs(root, review_root, document)
    source, references, owners = _station_review_inputs(document)
    async with client_for(review_root) as client:
        gateway = Gateway(review_root, client, settings, None, progress)
        await gateway.bind(source, references, start_survey=False)
        ledger = gateway.store.read_artifact(gateway._bound_task(), "units")
    roles: dict[str, set[str]] = {owner: set() for owner in owners.values()}
    for unit in ledger["units"]:
        decision = ledger["decisions"].get(unit["unit_id"])
        if not decision:
            return None
        roles[owners[unit["source_ref"]["source_id"]]].update(decision["roles"])
    wiring = [key for key, values in roles.items() if "wiring" in values]
    if len(wiring) != 1:
        return None
    if any(not values.intersection({"access", "system"}) for key, values in roles.items() if key != wiring[0]):
        return None
    return next(row for row in document["booklets"] if row["booklet_id"] == wiring[0])


def _station_review_index(gateway: Gateway, snapshot, source_booklets: Mapping[str, str]):
    task_id = gateway.task
    if task_id is None:
        raise ValueError("Gateway task is not bound")
    ledger_units = [
        row for row in gateway.store.read_artifact(task_id, "units").get("units") or []
        if isinstance(row, Mapping) and isinstance(row.get("unit_id"), str)
    ]
    unit_rows = {row["unit_id"]: row for row in ledger_units}
    main_sources: dict[Any, list[Any]] = {}
    for source in snapshot.evidence.get("sources", []):
        if source.get("role") == "main" and isinstance(source.get("booklet_id"), str):
            main_sources.setdefault(source["booklet_id"], []).append(source.get("uid"))
    station_units_by_key: dict[Any, list[Any]] = {}
    station_units = {}
    for unit in snapshot.evidence.get("units", []):
        booklet_id = unit.get("booklet_id")
        owners = main_sources.get(booklet_id, [])
        station_units[unit["uid"]] = unit
        if len(owners) == 1 and unit.get("source_uid") == owners[0]:
            key = (booklet_id, owners[0], unit.get("page"), unit.get("layout"))
            station_units_by_key.setdefault(key, []).append(unit)
    by_review_unit = {}
    errors = {}
    review_units_by_booklet: dict[Any, list[Any]] = {}
    for review_unit_id, row in unit_rows.items():
        unit_ref = row.get("source_ref") or {}
        source_id = unit_ref.get("source_id", "main")
        source_booklet = source_booklets.get(source_id)
        if source_booklet is None:
            errors[review_unit_id] = f"Station review source does not map to a booklet: {source_id}"
            continue
        owners = main_sources.get(source_booklet, [])
        if len(owners) != 1:
            errors[review_unit_id] = f"Booklet {source_booklet} must have exactly one main source"
            continue
        key = (source_booklet, owners[0], unit_ref.get("page"), unit_ref.get("layout"))
        candidates = station_units_by_key.get(key, [])
        if len(candidates) != 1:
            detail = "no matching page" if not candidates else "multiple matching pages"
            errors[review_unit_id] = (
                f"Station review source does not map to exactly one unit in {source_booklet}: {detail}"
            )
            continue
        by_review_unit[review_unit_id] = candidates[0]
        review_units_by_booklet.setdefault(source_booklet, []).append(review_unit_id)
    station_to_review: dict[Any, list[Any]] = {}
    for review_unit_id, unit in by_review_unit.items():
        station_to_review.setdefault(unit["uid"], []).append(review_unit_id)
    for identifiers in station_to_review.values():
        identifiers.sort()
    for identifiers in review_units_by_booklet.values():
        identifiers.sort()
    return {
        "by_review_unit": by_review_unit,
        "errors": errors,
        "frames": {row["uid"]: row for row in snapshot.topology["coordinate_frames"]},
        "station_to_review": station_to_review,
        "review_units_by_booklet": review_units_by_booklet,
        "evidence_by_uid": {row["uid"]: row for row in snapshot.evidence.get("evidence", [])},
        "station_units": station_units,
    }


def _map_review_ref(source_ref, review_index, station_id):
    review_unit_id = source_ref.get("unit_id")
    if review_unit_id in review_index["errors"]:
        raise ValueError(review_index["errors"][review_unit_id])
    unit = review_index["by_review_unit"].get(review_unit_id)
    if unit is None:
        raise ValueError(f"Unknown station review unit: {review_unit_id}")
    frame = review_index["frames"][unit["frame_uid"]]
    bbox = source_ref.get("bbox") or frame["bounds"]
    evidence_uid = fingerprint({"station_id": station_id, "source_ref": source_ref})[:32]
    return {
        "uid": f"ev_station_registration_{evidence_uid}",
        "unit_uid": unit["uid"],
        "coordinate_frame_uid": frame["uid"],
        "bbox": list(bbox),
        "description": "模型确认跨册匹配所查看的原图证据",
    }


def _registration_review_units(registration, review_index):
    review_unit_ids = []

    def add(identifiers):
        for identifier in identifiers:
            if identifier not in review_unit_ids:
                review_unit_ids.append(identifier)

    for side in ("left", "right"):
        endpoint = registration.get(side)
        if not isinstance(endpoint, Mapping):
            continue
        mapped = review_index["station_to_review"].get(endpoint.get("unit_uid"), [])
        if mapped:
            add(mapped)
        else:
            fallback = review_index["review_units_by_booklet"].get(endpoint.get("booklet_id"), [])
            add(fallback[:1])
    if not review_unit_ids:
        for evidence_uid in registration.get("evidence_uids") or []:
            evidence = review_index["evidence_by_uid"].get(evidence_uid) or {}
            mapped = review_index["station_to_review"].get(evidence.get("unit_uid"), [])
            if mapped:
                add(mapped)
                break
    if not review_unit_ids and review_index["by_review_unit"]:
        add([min(review_index["by_review_unit"])])
    return review_unit_ids[:STATION_REVIEW_MAX_UNITS]


def _next_station_review_batch(registrations, units_by_registration):
    selected: list[Any] = []
    selected_units: list[Any] = []
    for registration in registrations:
        registration_units = units_by_registration.get(registration["uid"], [])
        combined = list(dict.fromkeys([*selected_units, *registration_units]))
        if selected and (
            len(selected) >= STATION_REVIEW_MAX_CANDIDATES
            or len(combined) > STATION_REVIEW_MAX_UNITS
        ):
            break
        selected.append(registration)
        selected_units = combined
        if len(selected) >= STATION_REVIEW_MAX_CANDIDATES or len(selected_units) >= STATION_REVIEW_MAX_UNITS:
            break
    return selected, selected_units


def _apply_registration_decisions(snapshot, document, review_index, station_id):
    decisions: dict[Any, Any] = {}
    evidence_by_registration: dict[Any, dict[Any, Any]] = {}
    for batch in document["batches"]:
        refs = [_map_review_ref(source_ref, review_index, station_id) for source_ref in batch["source_refs"]]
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
    evidence_rows: dict[Any, Any] = {}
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


def _station_timeout_problem(settings) -> dict[str, Any] | None:
    if not isinstance(settings, AgentSettings):
        return None
    exceeded = task_timeout(settings)
    return exceeded.problem() if exceeded is not None else None


def _confirmed_registration_ids(document):
    return {
        decision["registration_id"]
        for batch in document.get("batches", [])
        for decision in batch.get("decisions", [])
    }


async def _review_station_registrations(
    root,
    document,
    snapshot,
    settings,
    model,
    progress,
    checkpointer,
    station_thread_id,
    topology_digest,
):
    if not snapshot.topology.get("cross_file_registrations"):
        return [], [], None
    timeout = _station_timeout_problem(settings)
    if timeout is not None:
        return [], [], timeout
    review_root = root / "station-review"
    _copy_station_review_inputs(root, review_root, document)
    source, references, source_booklets = _station_review_inputs(document)
    async with client_for(review_root) as client:
        gateway = Gateway(review_root, client, settings, None, progress)
        await gateway.bind(source, references, start_survey=False)
        expected_ids = _registration_targets(snapshot)
        review_index = _station_review_index(gateway, snapshot, source_booklets)
        document_record = None
        submitted_ids: set[Any] = set()
        review_registrations = snapshot.topology["cross_file_registrations"]
        units_by_registration = {
            row["uid"]: _registration_review_units(row, review_index)
            for row in review_registrations
        }

        if station_confirmations.record_path(review_root).is_file():
            try:
                document_record = station_confirmations._load_document(review_root)
                document_record, summary = station_confirmations.validate_complete(
                    gateway.store,
                    review_root,
                    gateway.task,
                    expected_ids,
                    topology_digest=topology_digest,
                )
            except ValueError as exc:
                missing_detail = str(exc)
                if "topology digest mismatch" in missing_detail:
                    document_record = station_confirmations.reset_for_topology(
                        review_root, topology_digest
                    )
                    submitted_ids = set()
                elif "missing registrations" not in missing_detail:
                    return [], [], {
                        "type": "station_model_confirmation_required",
                        "detail": missing_detail[:1000],
                    }
            except (OSError, TypeError, KeyError) as exc:
                return [], [], {
                    "type": "station_model_confirmation_required",
                    "detail": str(exc)[:1000],
                }
            else:
                registrations, evidence_rows = _apply_registration_decisions(
                    snapshot, document_record, review_index, document["job_id"]
                )
                return registrations, evidence_rows, {"summary": summary, "document": document_record}
            if not submitted_ids:
                submitted_ids = _confirmed_registration_ids(document_record)

        pending_registration_ids = set(expected_ids) - submitted_ids
        audit = AgentAudit(review_root)
        factory = AgentFactory(
            review_root,
            gateway,
            settings,
            model,
            checkpointer=checkpointer,
            audit=audit,
        )
        booklet_units = {
            row["unit_id"]: row
            for row in (gateway.booklet or {}).get("units") or []
            if isinstance(row, Mapping) and isinstance(row.get("unit_id"), str)
        }
        while pending_registration_ids:
            timeout = _station_timeout_problem(settings)
            if timeout is not None:
                return [], [], timeout
            pending_rows = [
                row for row in review_registrations
                if row["uid"] in pending_registration_ids
            ]
            batch_registrations, batch_unit_ids = _next_station_review_batch(
                pending_rows, units_by_registration
            )
            if not batch_registrations:
                return [], [], {
                    "type": "station_model_confirmation_required",
                    "detail": "Station review has pending registrations without a schedulable batch",
                }
            batch_registration_ids = {row["uid"] for row in batch_registrations}
            batch_unit_set = set(batch_unit_ids)

            async def confirm_station_registration(
                unit_ids, source_refs, observation, decisions
            ):
                if set(unit_ids) != batch_unit_set:
                    raise ValueError("station confirmation must cover the current review batch units")
                decision_ids = {item.registration_id for item in decisions}
                if not decision_ids <= batch_registration_ids:
                    raise ValueError("station confirmation contains registrations outside the current review batch")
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
                    topology_digest=topology_digest,
                )
                await gateway._commit_workspace(status="running", detail={
                    "phase": "station_registration_review",
                    "confirmation_id": batch["confirmation_id"],
                    "confirmed_units": len(batch["unit_ids"]),
                    "confirmed_registrations": len(batch["decisions"]),
                    "confirmation_batches": batch["summary"]["batch_count"],
                })
                return json.dumps(batch, ensure_ascii=False)

            confirm_tool = StructuredTool.from_function(
                coroutine=confirm_station_registration,
                name="confirm_station_registration",
                description=(
                    "提交当前批次跨册注册判断。先使用 view_unit 查看本批每个相关原图单元，再为本批每个 "
                    "registration_id 逐项提交 matched、not_matched 或 uncertain，区分 confirmed、inferred、"
                    "unresolved，并列出 title、number、geometry 证据类别。"
                ),
                args_schema=ConfirmStationRegistrationInput,
            )
            prompt = (
                "这是一个电站多册图纸的跨文件匹配复核。你只能通过原图工具观察，程序负责最终编译。\n"
                "必须查看本批候选涉及的原图单元，再调用 confirm_station_registration。每个 registration_id 只能提交一次，"
                "所有本批 registration_id 都必须覆盖。直接证据用 confirmed/direct，高可信推断用 inferred/inferred，"
                "无法确定用 unresolved/unresolved。\n"
                "跨册关系候选如下：\n"
                + json.dumps(batch_registrations, ensure_ascii=False)
                + "\n站级原图单元如下：\n"
                + json.dumps([booklet_units.get(unit_id, {"unit_id": unit_id}) for unit_id in batch_unit_ids], ensure_ascii=False)
            )
            batch_number = len(document_record["batches"]) + 1 if document_record is not None else 1
            thread_id = (
                station_thread_id
                if batch_number == 1
                else f"{station_thread_id}:batch-{batch_number}"
            )
            audit.record(
                "runtime",
                "run_start",
                agent_role="station-reviewer",
                thread_id=thread_id,
                checkpointer=type(checkpointer).__name__ if checkpointer is not None else None,
            )
            agent = factory.build(
                role="station-reviewer",
                tools=[*gateway.available("reviewer"), confirm_tool],
                system_prompt=(
                    "你是站级跨册注册复核智能体。只根据本次任务的原图和候选关系判断，"
                    "不得直接修改拓扑。完成本批关系判断后调用 confirm_station_registration。"
                ),
                name="pv-station-registration-reviewer",
            )
            try:
                await agent.ainvoke(
                    {"messages": [HumanMessage(content=prompt)]},
                    config={
                        "configurable": {"thread_id": thread_id},
                        "recursion_limit": settings.recursion_limit,
                        "metadata": {
                            "pv_task_id": document["job_id"],
                            "pv_agent_kind": "main",
                            "pv_agent_role": "station-reviewer",
                        },
                    },
                )
            except TaskBudgetExceeded as exc:
                return [], [], exc.problem()
            previous_ids = set(submitted_ids)
            validation_detail = "Station review produced no new registration confirmation"
            try:
                next_document, summary = station_confirmations.validate_complete(
                    gateway.store,
                    review_root,
                    gateway.task,
                    expected_ids,
                    topology_digest=topology_digest,
                )
            except ValueError as exc:
                validation_detail = str(exc)
                if "missing registrations" not in str(exc):
                    return [], [], {
                        "type": "station_model_confirmation_required",
                        "detail": validation_detail[:1000],
                    }
                try:
                    document_record = station_confirmations._load_document(review_root)
                except (OSError, TypeError, ValueError, KeyError) as load_exc:
                    return [], [], {
                        "type": "station_model_confirmation_required",
                        "detail": str(load_exc)[:1000],
                    }
            except (OSError, TypeError, KeyError) as exc:
                return [], [], {
                    "type": "station_model_confirmation_required",
                    "detail": str(exc)[:1000],
                }
            else:
                document_record = next_document
                break
            submitted_ids = _confirmed_registration_ids(document_record)
            if not submitted_ids - previous_ids:
                return [], [], {
                    "type": "station_model_confirmation_required",
                    "detail": validation_detail[:1000],
                }
            pending_registration_ids = set(expected_ids) - submitted_ids

        document_record, summary = station_confirmations.validate_complete(
            gateway.store,
            review_root,
            gateway.task,
            expected_ids,
            topology_digest=topology_digest,
        )
        registrations, evidence_rows = _apply_registration_decisions(
            snapshot, document_record, review_index, document["job_id"]
        )
        return registrations, evidence_rows, {"summary": summary, "document": document_record}


def _copy_booklet_inputs(root: Path, booklet_root: Path, booklet: Mapping[str, Any]) -> None:
    for name in (booklet["source"], *booklet["references"]):
        source = root.joinpath(*PurePosixPath(name).parts)
        if not source.is_file():
            raise FileNotFoundError(f"Booklet input is missing: {name}")
        destination = booklet_root.joinpath(*PurePosixPath(name).parts)
        destination.parent.mkdir(parents=True, exist_ok=True)
        link_drawing(source, destination)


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
    with station_shared_budget(root):
        try:
            return await _run_station(
                root,
                station_job,
                settings,
                expected,
                thread_id,
                checkpointer,
                progress,
                booklet_runtime=booklet_runtime,
                freeze_after_delivery=freeze_after_delivery,
                model=model,
            )
        finally:
            from pv_topology.extract.sources import clear_source_caches
            from pv_topology.tools.booklet import clear_render_cache

            try:
                clear_source_caches()
            finally:
                clear_render_cache()


async def _run_station(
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
    root = Path(root).resolve()
    document = validate_station_job(station_job)
    input_path = root / ".station-inputs.json"
    if input_path.is_file():
        inputs = read_json(input_path)
        if not isinstance(inputs, dict) or inputs.get("job_id") != document["job_id"]:
            raise ValueError("Station input contract does not belong to this job")
        has_input_contract = True
    else:
        inputs = {
            "job_id": document["job_id"],
            "project": document["project"],
            "expected": document["expected"],
            "created_at": "1970-01-01T00:00:00+00:00",
            "files": {},
        }
        has_input_contract = False
    if document["job_id"] != thread_id and not thread_id.startswith(document["job_id"] + ":"):
        raise ValueError("station runtime thread_id does not belong to the station job")
    if booklet_runtime is None:
        from .runtime import run_booklet

        booklet_runtime = run_booklet

    booklet_ids = [booklet["booklet_id"] for booklet in document["booklets"]]
    station_state = _load_station_progress(root, booklet_ids)
    StationReviewStateStore(root, booklet_ids).load()
    StationReviewStateStore(root, booklet_ids).transition(phase="booklet_processing")
    accepted: list[Any] = []
    problems: list[dict[str, Any]] = []
    booklet_expected = expected if len(document["booklets"]) == 1 else None
    groups = document["booklets"]
    primary = None
    if (len(groups) > 1 and has_input_contract and isinstance(settings, AgentSettings)
            and _station_timeout_problem(settings) is None):
        primary = await _wiring_booklet(root, document, settings, progress)
        if primary is not None:
            groups = [joint_booklet(groups, primary)]
    for booklet in groups:
        timeout_problem = _station_timeout_problem(settings)
        if timeout_problem is not None:
            await _record_progress(root, station_state, progress, "failed", detail=timeout_problem)
            return Review([*problems, timeout_problem])
        booklet_id = booklet["booklet_id"]
        booklet_root = root / "booklets" / booklet_id
        booklet_root.mkdir(parents=True, exist_ok=True)
        _copy_booklet_inputs(root, booklet_root, booklet)
        if has_input_contract:
            bind_station(booklet_root, document["job_id"], booklet_inputs(
                inputs, booklet, expected=booklet_expected
            ))
        timeout_problem = _station_timeout_problem(settings)
        if timeout_problem is not None:
            await _record_progress(root, station_state, progress, "failed", booklet_id,
                                   problem_count=1, detail=timeout_problem)
            problems.append(_booklet_problem(booklet_id, timeout_problem))
            await _record_progress(root, station_state, progress, "failed", problem_count=len(problems))
            return Review(problems)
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
            timeout_problem = _station_timeout_problem(settings)
            if timeout_problem is not None:
                await _record_progress(root, station_state, progress, "failed", booklet_id,
                                       problem_count=1, detail=timeout_problem)
                problems.append(_booklet_problem(booklet_id, timeout_problem))
                await _record_progress(root, station_state, progress, "failed", problem_count=len(problems))
                return Review(problems)
            await _record_progress(root, station_state, progress, "running", booklet_id)
            kwargs = {"freeze_after_delivery": freeze_after_delivery}
            if model is not None:
                kwargs["model"] = model
            def booklet_progress(status, detail, current=booklet_id):
                progress(status, {**detail, "booklet_id": current})
            try:
                result = booklet_runtime(
                    booklet_root,
                    booklet["source"],
                    references,
                    settings,
                    booklet_expected,
                    f"{thread_id}:{booklet_id}",
                    checkpointer,
                    booklet_progress,
                    **kwargs,
                )
                if inspect.isawaitable(result):
                    result = await result
            except TaskBudgetExceeded as exc:
                result = Review([exc.problem()])
            delivery = result.delivery
            booklet_problems = list(result.problems)
        if delivery is None:
            await _record_progress(root, station_state, progress, "failed", booklet_id,
                                   problem_count=len(booklet_problems))
            problems.extend(_booklet_problem(booklet_id, problem) for problem in booklet_problems)
            if not booklet_problems:
                problems.append(_booklet_problem(booklet_id, "Booklet did not produce an accepted delivery"))
            if any(
                isinstance(problem, Mapping)
                and problem.get("type") in {"budget_exceeded", "task_timeout"}
                for problem in booklet_problems
            ):
                await _record_progress(root, station_state, progress, "failed", problem_count=len(problems))
                return Review(problems)
            continue
        confirmation = delivery.snapshot.evidence.get("model_confirmation")
        if not isinstance(confirmation, dict) or not isinstance(confirmation.get("batches"), list):
            problem = {
                "booklet_id": booklet_id,
                "type": "model_confirmation_required",
                "detail": "Accepted booklet snapshot has no complete model confirmation record",
            }
            await _record_progress(root, station_state, progress, "failed", booklet_id, problem_count=1)
            problems.append(problem)
            continue
        for member in booklet_ids if primary else [booklet_id]:
            await _record_progress(root, station_state, progress, "completed", member,
                                   version=delivery.version)
        accepted.append((booklet_id, delivery.snapshot))

    if problems:
        await _record_progress(root, station_state, progress, "failed", problem_count=len(problems))
        return Review(problems)
    await _record_progress(root, station_state, progress, "booklet_barrier")
    await _record_progress(root, station_state, progress, "candidate_generation")
    await _record_progress(root, station_state, progress, "merging")
    snapshot = merge_station_snapshots(
        document["job_id"], document["project"], accepted, expected=document["expected"],
    )
    station_confirmation = None
    registration_evidence = []
    registrations = []
    active_model = model
    if active_model is None and isinstance(settings, AgentSettings):
        active_model = build_model(settings)
    review_topology_digest = fingerprint(snapshot.topology)
    if active_model is not None and snapshot.topology.get("cross_file_registrations"):
        timeout_problem = _station_timeout_problem(settings)
        if timeout_problem is not None:
            await _record_progress(root, station_state, progress, "failed", detail=timeout_problem)
            return Review([timeout_problem])
        await _record_progress(root, station_state, progress, "station_registration_review")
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
            review_topology_digest,
        )
        if isinstance(review, dict) and review.get("type"):
            await _record_progress(root, station_state, progress, "failed", detail=review)
            return Review([review])
        if primary and any(
            (row["judgment"] != "matched" or row["status"] == "unresolved") and primary["booklet_id"] in {
                row["left"]["booklet_id"], row["right"]["booklet_id"]
            } for row in registrations
        ):
            problem = {"type": "joint_booklet_match_required",
                       "detail": "辅助图册与接线图的对应关系尚未确认，请复核原图。"}
            await _record_progress(root, station_state, progress, "failed", detail=problem)
            return Review([problem])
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
        await _record_progress(root, station_state, progress, "failed", detail={
            "type": "station_model_confirmation_required",
            "detail": "Multiple booklets require station-level model confirmation before delivery",
        })
        return Review([{
            "type": "station_model_confirmation_required",
            "detail": "Multiple booklets require station-level model confirmation before delivery",
        }])
    normalized_inputs = station_inputs(document["job_id"], inputs)
    version = snapshot.version(document["job_id"], inputs["created_at"])
    await _record_progress(
        root,
        station_state,
        progress,
        "merged",
        booklet_count=len(booklet_ids),
        topology_digest=fingerprint(snapshot.topology),
        confirmation_topology_digest=(station_confirmation or {}).get("document", {}).get(
            "topology_digest", review_topology_digest
        ),
        confirmation_digest=(station_confirmation or {}).get("document", {}).get("digest", "none"),
        version=version,
    )
    return Review([], AcceptedStation(
        inputs_digest=fingerprint(normalized_inputs),
        version=version,
        status=snapshot.report["status"],
        input_hashes={name: row["sha256"] for name, row in inputs["files"].items()},
        result={"task_id": document["job_id"], "source": "station"},
        decision="已完成各册原图复核并合并站级快照，跨册未决关系已显式登记。",
        provenance={
            "tool": "run_station",
            "booklets": booklet_ids,
            "evidence_summary": snapshot.report["evidence_summary"],
            "station_confirmation": station_confirmation["summary"] if station_confirmation else None,
        },
        snapshot=snapshot,
    ))
