"""Relational task ledger and publication index for the extraction service."""

from __future__ import annotations
from pv_topology.contracts.boundary import boundary_adapter

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import logging
import threading
from typing import Any, cast

from sqlalchemy import DateTime, Integer, JSON, String, create_engine, select, text, update
from sqlalchemy.engine import CursorResult, Engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column
from sqlalchemy.pool import StaticPool

from .association import AssociationIdempotencyConflict, DrawingPlantMismatch, canonical_plant_id
from .errors import JobIdempotencyConflict


def _rowcount(result: Any) -> int:
    return int(cast(CursorResult[Any], result).rowcount or 0)


logger = logging.getLogger(__name__)


TERMINAL_STATUSES = frozenset({"completed", "completed_with_unresolved", "incomplete", "failed", "cancelled"})
SUCCESS_STATUSES = frozenset({"completed", "completed_with_unresolved"})
FINISH_STATUSES = frozenset({"completed", "completed_with_unresolved", "incomplete", "failed"})


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _json_dict(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _drawing_inputs(files: Mapping[str, Any], plant_id: str | None, policy: dict | None) -> dict:
    if plant_id is None and policy is None:
        return dict(files)
    plant = canonical_plant_id(plant_id) if plant_id is not None else None
    if plant_id is not None and (not plant or len(plant) > 128):
        raise ValueError("Invalid drawing plant ID")
    return {"kind": "drawing", "plant_id": plant, "files": dict(files), "call_policy": policy}


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    username: Mapped[str] = mapped_column(String(128), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class Project(Base):
    __tablename__ = "projects"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class ProjectPermission(Base):
    __tablename__ = "project_permissions"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    project: Mapped[str] = mapped_column(String(255), primary_key=True)
    username: Mapped[str] = mapped_column(String(128), primary_key=True)
    role: Mapped[str] = mapped_column(String(32), default="owner", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class RecoveryPoint(Base):
    __tablename__ = "job_recovery_points"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)


class CallBudget(Base):
    __tablename__ = "job_call_budgets"

    job_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    role_calls: Mapped[dict] = mapped_column(JSON, nullable=False)


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    project: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="queued", index=True)
    inputs: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    expected: Mapped[int | None] = mapped_column(Integer, nullable=True)
    progress: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    result_index: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    attempt: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


def _require_drawing_plant(drawing: Job | None, owner: str, plant_id: str) -> None:
    if (drawing is None or drawing.owner != owner or drawing.inputs.get("kind") != "drawing"
            or drawing.inputs["plant_id"] != plant_id):
        raise DrawingPlantMismatch("Drawing is not bound to this plant")


class AssociationMapping(Base):
    __tablename__ = "association_mappings"

    mapping_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    plant_id: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    drawing_job_id: Mapped[str] = mapped_column(String(64), nullable=False)
    drawing_version: Mapped[str] = mapped_column(String(128), nullable=False)
    device_version: Mapped[str] = mapped_column(String(128), nullable=False)
    drawing_index: Mapped[dict] = mapped_column(JSON, nullable=False)
    device_payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    component_ids: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class AssociationIdempotency(Base):
    __tablename__ = "association_idempotency"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    plant_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    operation: Mapped[str] = mapped_column(String(32), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class JobIdempotency(Base):
    __tablename__ = "job_idempotency"

    owner: Mapped[str] = mapped_column(String(128), primary_key=True)
    operation: Mapped[str] = mapped_column(String(32), primary_key=True)
    idempotency_key: Mapped[str] = mapped_column(String(255), primary_key=True)
    request_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


class AssociationDeviceSnapshot(Base):
    __tablename__ = "association_device_snapshots"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner: Mapped[str] = mapped_column(String(128), nullable=False, index=True)
    plant_id: Mapped[str] = mapped_column(String(128), nullable=False)
    payload: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utcnow, nullable=False)


def _make_engine(url: str) -> Engine:
    if not url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True)
    connect_args = {"check_same_thread": False, "timeout": 30}
    if ":memory:" in url or url in {"sqlite://", "sqlite+pysqlite://"}:
        return create_engine(url, connect_args=connect_args, poolclass=StaticPool)
    return create_engine(url, connect_args=connect_args)


@boundary_adapter
def _initialize_schema(engine: Engine) -> None:
    from .schema import upgrade_schema

    if engine.dialect.name not in {"mysql", "mariadb"}:
        with engine.connect() as connection:
            upgrade_schema(connection)
        return

    database = engine.url.database or ""
    lock_digest = hashlib.sha256(database.encode("utf-8")).hexdigest()[:32]
    lock_name = f"pv_service_schema:{lock_digest}"
    with engine.connect() as connection:
        acquired = connection.execute(
            text("SELECT GET_LOCK(:name, :timeout)"),
            {"name": lock_name, "timeout": 30},
        ).scalar()
        connection.commit()
        if acquired != 1:
            raise TimeoutError("Timed out waiting for the MySQL schema initialization lock")
        try:
            upgrade_schema(connection)
        finally:
            try:
                connection.rollback()
                connection.execute(text("SELECT RELEASE_LOCK(:name)"), {"name": lock_name})
                connection.commit()
            except (SQLAlchemyError, OSError):
                # Closing the DBAPI connection also releases its session-level advisory lock.
                connection.invalidate()


class Repository:
    """Synchronous SQLAlchemy ledger with transactional ownership and publish guards."""

    def __init__(self, settings: Any) -> None:
        from .settings import ServiceSettings

        self._call_policy = settings.model_dump(include={
            "max_model_calls", "max_tool_calls", "task_timeout_seconds", "recovery_max_attempts"
        }) if isinstance(settings, ServiceSettings) else None
        self.database_url = str(settings.database_url)
        self.engine = _make_engine(self.database_url)
        self._sqlite_lock = threading.RLock() if self.database_url.startswith("sqlite") else None
        try:
            _initialize_schema(self.engine)
        except (SQLAlchemyError, OSError):
            self.engine.dispose()
            raise

    def close(self) -> None:
        self.engine.dispose()

    @contextmanager
    def _guard(self) -> Iterator[None]:
        if self._sqlite_lock is None:
            yield
            return
        with self._sqlite_lock:
            yield

    @staticmethod
    def _job_dict(job: Job) -> dict[str, Any]:
        inputs = _json_dict(job.inputs)
        bound = inputs.get("kind") == "drawing"
        return {
            "id": job.id,
            "owner": job.owner,
            "project": job.project,
            "status": job.status,
            "inputs": inputs["files"] if bound else inputs,
            **({"plant_id": inputs["plant_id"]} if bound and inputs["plant_id"] else {}),
            **({"call_policy": inputs["call_policy"]} if bound and inputs.get("call_policy") else {}),
            "expected": job.expected,
            "progress": _json_dict(job.progress),
            "index": dict(job.result_index) if isinstance(job.result_index, Mapping) else None,
            "attempt": job.attempt,
            "created_at": _iso(job.created_at),
            "updated_at": _iso(job.updated_at),
        }

    @staticmethod
    def _ensure_owner_rows(session: Session, owner: str, project: str) -> None:
        if session.get(User, owner) is None:
            try:
                with session.begin_nested():
                    session.add(User(username=owner, created_at=_utcnow()))
                    session.flush()
            except IntegrityError as error:
                logger.debug("Concurrent user insert for %s: %s", owner, type(error).__name__)
        project_row = session.get(Project, (owner, project))
        if project_row is None:
            try:
                with session.begin_nested():
                    session.add(Project(owner=owner, name=project, created_at=_utcnow()))
                    session.flush()
            except IntegrityError as error:
                logger.debug("Concurrent project insert for %s/%s: %s", owner, project, type(error).__name__)
        permission = session.get(ProjectPermission, (owner, project, owner))
        if permission is None:
            try:
                with session.begin_nested():
                    session.add(ProjectPermission(
                        owner=owner,
                        project=project,
                        username=owner,
                        role="owner",
                        created_at=_utcnow(),
                    ))
                    session.flush()
            except IntegrityError as error:
                logger.debug("Concurrent permission insert for %s/%s: %s", owner, project, type(error).__name__)

    def get_job_request(self, owner: str, operation: str, idempotency_key: str) -> dict[str, Any] | None:
        with self._guard(), Session(self.engine) as session:
            row = session.get(JobIdempotency, (owner, operation, idempotency_key))
            if row is None:
                return None
            return {
                "job_id": row.job_id,
                "request_digest": row.request_digest,
                "created_at": _iso(row.created_at),
            }

    def create(
        self,
        owner: str,
        project: str,
        job_id: str,
        inputs: dict,
        expected: int | None,
        *,
        plant_id: str | None = None,
        operation: str | None = None,
        idempotency_key: str | None = None,
        request_digest: str | None = None,
    ) -> tuple[str, bool]:
        if not owner or not project or not job_id:
            raise ValueError("owner, project, and job_id are required")
        if not isinstance(inputs, Mapping):
            raise TypeError("inputs must be a mapping")
        if idempotency_key is not None and (not operation or not request_digest):
            raise ValueError("operation and request_digest are required for idempotency")
        attempts = 2 if idempotency_key is not None else 1
        for _attempt in range(attempts):
            try:
                with self._guard(), Session(self.engine) as session:
                    with session.begin():
                        self._ensure_owner_rows(session, owner, project)
                        if idempotency_key is not None:
                            stored = session.get(
                                JobIdempotency, (owner, operation, idempotency_key), with_for_update=True
                            )
                            if stored is not None:
                                if stored.request_digest != request_digest:
                                    raise JobIdempotencyConflict(
                                        "Idempotency-Key was already used for a different request"
                                    )
                                return stored.job_id, False
                        now = _utcnow()
                        session.add(Job(
                            id=job_id,
                            owner=owner,
                            project=project,
                            status="queued",
                            inputs=_drawing_inputs(inputs, plant_id, self._call_policy),
                            expected=expected,
                            progress={},
                            result_index=None,
                            attempt=None,
                            created_at=now,
                            updated_at=now,
                        ))
                        if idempotency_key is not None:
                            session.add(JobIdempotency(
                                owner=owner,
                                operation=str(operation),
                                idempotency_key=idempotency_key,
                                request_digest=str(request_digest),
                                job_id=job_id,
                                created_at=now,
                            ))
                        return job_id, True
            except IntegrityError:
                if idempotency_key is None:
                    raise
        raise JobIdempotencyConflict("Concurrent idempotency request could not be reconciled")

    def get(self, job_id: str, owner: str | None = None) -> dict[str, Any] | None:
        with self._guard(), Session(self.engine) as session:
            query = select(Job).where(Job.id == job_id)
            if owner is not None:
                query = query.where(Job.owner == owner)
            job = session.scalar(query)
            return self._job_dict(job) if job is not None else None

    def cancel_with_claim_state(self, job_id: str, owner: str) -> tuple[bool, bool]:
        """Cancel a nonterminal job and report whether it had ever been claimed."""
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                result = session.execute(
                    update(Job)
                    .where(Job.id == job_id, Job.owner == owner, Job.status.not_in(TERMINAL_STATUSES))
                    .values(status="cancelled", result_index=None, updated_at=_utcnow())
                )
                if not _rowcount(result):
                    return False, False
                job = session.get(Job, job_id)
                if job is None:
                    raise RuntimeError("Job disappeared during cancellation")
                was_claimed = job.attempt is not None
                job.progress = {**_json_dict(job.progress), "cleanup_pending": True}
                job.attempt = None
                return True, was_claimed

    def cancel(self, job_id: str, owner: str) -> bool:
        changed, _was_claimed = self.cancel_with_claim_state(job_id, owner)
        return changed

    def pending_cleanups(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return terminal jobs whose storage/checkpoint cleanup still needs retrying."""
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        with self._guard(), Session(self.engine) as session:
            jobs = session.scalars(
                select(Job)
                .where(
                    Job.status.in_(sorted(TERMINAL_STATUSES)),
                    Job.progress["cleanup_pending"].as_boolean().is_(True),
                )
                .order_by(Job.updated_at)
                .limit(limit)
            )
            return [self._job_dict(job) for job in jobs]

    def stale_queued_jobs(self, stale_before: datetime, limit: int = 50) -> list[dict[str, Any]]:
        """Return queued or waiting-input runs whose dispatch has gone stale."""
        if not isinstance(stale_before, datetime):
            raise ValueError("stale_before must be a datetime")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("limit must be a positive integer")
        if stale_before.tzinfo is None:
            stale_before = stale_before.replace(tzinfo=timezone.utc)
        with self._guard(), Session(self.engine) as session:
            jobs = session.scalars(
                select(Job)
                .where(
                    Job.status.in_(("queued", "waiting_inputs")),
                    Job.updated_at < stale_before,
                )
                .order_by(Job.updated_at)
                .limit(limit)
            )
            rows = []
            for job in jobs:
                inputs = _json_dict(job.inputs)
                rows.append({
                    "id": job.id,
                    "kind": "association" if inputs.get("kind") == "association" else "drawing",
                    "status": job.status,
                    "updated_at": _iso(job.updated_at),
                })
            return rows

    def mark_dispatched(self, job_id: str) -> bool:
        """Record a reconciliation dispatch without changing the job state."""
        with self._guard(), Session(self.engine) as session, session.begin():
            result = session.execute(
                update(Job)
                .where(Job.id == job_id, Job.status.in_(("queued", "waiting_inputs")))
                .values(updated_at=_utcnow())
            )
            return bool(_rowcount(result))

    def defer_cleanup(self, job_id: str) -> bool:
        """Move a repeatedly failing cleanup task behind other pending cleanups."""
        with self._guard(), Session(self.engine) as session, session.begin():
            result = session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status.in_(sorted(TERMINAL_STATUSES)),
                    Job.progress["cleanup_pending"].as_boolean().is_(True),
                )
                .values(updated_at=_utcnow())
            )
            return bool(_rowcount(result))

    def claim(self, job_id: str, attempt: str) -> dict[str, Any] | None:
        if not attempt:
            raise ValueError("attempt is required")
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                result = session.execute(
                    update(Job)
                    .where(Job.id == job_id, Job.status.not_in(TERMINAL_STATUSES))
                    .values(attempt=attempt, status="running", updated_at=_utcnow())
                )
                if not _rowcount(result):
                    return None
                job = session.get(Job, job_id)
                return self._job_dict(job) if job is not None else None

    def recovery_point(self, job_id):
        with self._guard(), Session(self.engine) as session:
            return session.scalar(select(RecoveryPoint.digest).where(RecoveryPoint.job_id == job_id))

    def commit_recovery(self, job_id, attempt, previous, digest, *, publication=None):
        with self._guard(), Session(self.engine) as session, session.begin():
            job = session.get(Job, job_id, with_for_update=True)
            if not job or job.attempt != attempt or job.status in TERMINAL_STATUSES:
                return False
            point = session.get(RecoveryPoint, job_id, with_for_update=True)
            if (point.digest if point else None) != previous:
                return False
            if point:
                point.digest = digest
            else:
                session.add(RecoveryPoint(job_id=job_id, digest=digest))
            if publication is not None:
                job.progress = {**job.progress, "publication": publication}
            return True

    def call_budget(self, job_id, attempt, previous, *, role=None, counter=None):
        """Reconcile a restored snapshot or atomically reserve the next call."""
        with self._guard(), Session(self.engine) as session, session.begin():
            job = session.get(Job, job_id, with_for_update=True)
            if not job or job.attempt != attempt or job.status in TERMINAL_STATUSES:
                return None
            ledger = session.get(CallBudget, job_id, with_for_update=True)
            if ledger is None:
                ledger = CallBudget(job_id=job_id, role_calls=previous)
                session.add(ledger)
            calls = {key: dict(values) for key, values in ledger.role_calls.items()}
            if role is not None:
                if calls != previous:
                    raise RuntimeError("Concurrent task budget reservation")
                calls[role][counter] += 1
                ledger.role_calls = calls
            return calls

    def call_budget_batch(self, job_id, attempt, previous, increments):
        """Apply several per-role call counter increments in one fenced transaction."""
        with self._guard(), Session(self.engine) as session, session.begin():
            job = session.get(Job, job_id, with_for_update=True)
            if not job or job.attempt != attempt or job.status in TERMINAL_STATUSES:
                return None
            ledger = session.get(CallBudget, job_id, with_for_update=True)
            if ledger is None:
                ledger = CallBudget(job_id=job_id, role_calls=previous)
                session.add(ledger)
            calls = {key: dict(values) for key, values in ledger.role_calls.items()}
            if calls != previous:
                raise RuntimeError("Concurrent task budget reservation")
            changed = False
            for role, counters in increments.items():
                if role not in calls:
                    raise ValueError(f"Unknown call budget role: {role}")
                for counter, count in counters.items():
                    if counter not in calls[role]:
                        raise ValueError(f"Unknown call budget counter: {counter}")
                    if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                        raise ValueError("Call budget increments must be nonnegative integers")
                    if count:
                        calls[role][counter] += count
                        changed = True
            if changed:
                ledger.role_calls = calls
            return calls

    def abort_enqueue(self, job_id: str, owner: str, reason: str = "enqueue_failed") -> bool:
        """Fail only a never-claimed queued job after a broker publish error."""
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                result = session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.owner == owner,
                        Job.status == "queued",
                        Job.attempt.is_(None),
                    )
                    .values(
                        status="failed",
                        progress={"error": reason, "cleanup_pending": True},
                        result_index=None,
                        updated_at=_utcnow(),
                    )
                )
                return bool(_rowcount(result))

    def abort_unclaimed(self, job_id: str, reason: str = "worker_claim_failed") -> bool:
        """Fail a queued job whose worker exhausted claim attempts without taking it."""
        with self._guard(), Session(self.engine) as session, session.begin():
            result = session.execute(
                update(Job)
                .where(
                    Job.id == job_id,
                    Job.status == "queued",
                    Job.attempt.is_(None),
                )
                .values(
                    status="failed",
                    progress={"error": reason, "cleanup_pending": True},
                    result_index=None,
                    updated_at=_utcnow(),
                )
            )
            return bool(_rowcount(result))

    def progress(self, job_id: str, attempt: str, status: str, data: dict) -> bool:
        if not status or status in TERMINAL_STATUSES:
            return False
        if not isinstance(data, Mapping):
            raise TypeError("progress data must be a mapping")
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                result = session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.attempt == attempt,
                        Job.status.not_in(TERMINAL_STATUSES),
                    )
                    .values(status=status, progress=dict(data), updated_at=_utcnow())
                )
                return bool(_rowcount(result))

    def cleanup_complete(self, job_id: str, version: str | None) -> None:
        with self._guard(), Session(self.engine) as session, session.begin():
            job = session.get(Job, job_id, with_for_update=True)
            if not job or job.status not in TERMINAL_STATUSES or not job.progress.get("cleanup_pending"):
                return
            if (job.result_index or {}).get("version") != version:
                return
            job.progress = {**job.progress, "cleanup_pending": False}
            point = session.get(RecoveryPoint, job_id)
            if point:
                session.delete(point)

    def finish(
        self,
        job_id: str,
        attempt: str,
        status: str,
        data: dict,
        index: dict | None = None,
    ) -> bool:
        if status not in FINISH_STATUSES:
            return False
        if index is not None and (status not in SUCCESS_STATUSES or not isinstance(index, Mapping)):
            return False
        if not isinstance(data, Mapping):
            raise TypeError("finish data must be a mapping")
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                result = session.execute(
                    update(Job)
                    .where(
                        Job.id == job_id,
                        Job.attempt == attempt,
                        Job.status.not_in(TERMINAL_STATUSES),
                    )
                    .values(
                        status=status,
                        progress=dict(data),
                        result_index=dict(index) if index is not None else None,
                        updated_at=_utcnow(),
                    )
                )
                return bool(_rowcount(result))

    @staticmethod
    def _mapping_dict(row: AssociationMapping) -> dict[str, Any]:
        return {
            "mapping_id": row.mapping_id,
            "owner": row.owner,
            "plant_id": row.plant_id,
            "run_id": row.run_id,
            "drawing_job_id": row.drawing_job_id,
            "drawing_version": row.drawing_version,
            "device_version": row.device_version,
            "drawing_index": _json_dict(row.drawing_index),
            "device_payload": _json_dict(row.device_payload),
            "component_ids": _json_dict(row.component_ids),
            "payload": _json_dict(row.payload),
            "created_at": _iso(row.created_at),
        }

    def finish_association(
        self,
        job_id: str,
        attempt: str,
        status: str,
        data: Mapping[str, Any],
        *,
        mapping: Mapping[str, Any] | None = None,
        index: Mapping[str, Any] | None = None,
    ) -> bool:
        """Commit a mapping and the association run terminal state atomically."""
        if status not in FINISH_STATUSES:
            return False
        if status in SUCCESS_STATUSES and (mapping is None or index is None):
            return False
        if not isinstance(data, Mapping):
            raise TypeError("finish data must be a mapping")
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                job = session.get(Job, job_id, with_for_update=True)
                if job is None or job.attempt != attempt or job.status in TERMINAL_STATUSES:
                    return False
                if mapping is not None:
                    if mapping["owner"] != job.owner:
                        raise ValueError("Mapping owner differs from the association run owner")
                    if (mapping["plant_id"] != job.inputs["plant_id"]
                            or mapping["drawing_job_id"] != job.inputs["drawing_job_id"]
                            or mapping["payload"]["plant_id"] != mapping["plant_id"]):
                        raise DrawingPlantMismatch("Mapping differs from the association inputs")
                    _require_drawing_plant(session.get(Job, mapping["drawing_job_id"]), job.owner, mapping["plant_id"])
                    mapping_id = mapping["mapping_id"]
                    if not isinstance(mapping_id, str) or not mapping_id:
                        raise ValueError("mapping_id is required")
                    values = {
                        "owner": mapping["owner"],
                        "plant_id": mapping["plant_id"],
                        "run_id": job_id,
                        "drawing_job_id": mapping["drawing_job_id"],
                        "drawing_version": mapping["drawing_version"],
                        "device_version": mapping["device_version"],
                        "drawing_index": dict(mapping["drawing_index"]),
                        "device_payload": dict(mapping["device_payload"]),
                        "component_ids": dict(mapping.get("component_ids") or {}),
                        "payload": dict(mapping["payload"]),
                    }
                    stored = session.get(AssociationMapping, mapping_id, with_for_update=True)
                    if stored is None:
                        session.add(AssociationMapping(mapping_id=mapping_id, created_at=_utcnow(), **values))
                    elif (
                        stored.owner != values["owner"]
                        or stored.plant_id != values["plant_id"]
                        or stored.payload != values["payload"]
                    ):
                        raise ValueError("mapping_id already refers to a different mapping")
                checkpoint = (job.progress or {}).get("review_checkpoint", {})
                job.status = status
                job.progress = dict(data)
                if "pi_pending" in checkpoint or "pi_scope" in checkpoint:
                    job.progress["cleanup_pending"] = True
                job.result_index = dict(index) if index is not None else None
                job.updated_at = _utcnow()
                return True

    def get_mapping(self, mapping_id: str, *, owner: str | None = None) -> dict[str, Any] | None:
        with self._guard(), Session(self.engine) as session:
            query = select(AssociationMapping).where(AssociationMapping.mapping_id == mapping_id)
            if owner is not None:
                query = query.where(AssociationMapping.owner == owner)
            row = session.scalar(query)
            return self._mapping_dict(row) if row is not None else None

    def get_association_request(
        self,
        owner: str,
        plant_id: str,
        operation: str,
        idempotency_key: str,
    ) -> dict[str, Any] | None:
        with self._guard(), Session(self.engine) as session:
            row = session.get(AssociationIdempotency, (owner, plant_id, operation, idempotency_key))
            if row is None:
                return None
            return {
                "run_id": row.run_id,
                "request_digest": row.request_digest,
                "created_at": _iso(row.created_at),
            }

    def create_association_run(
        self,
        owner: str,
        project: str,
        run_id: str,
        inputs: Mapping[str, Any],
        *,
        drawing_job: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
        plant_id: str | None = None,
        operation: str | None = None,
        request_digest: str | None = None,
    ) -> tuple[str, bool]:
        """Create a run, optional drawing job, and idempotency binding atomically."""
        if not owner or not project or not run_id:
            raise ValueError("owner, project, and run_id are required")
        if not isinstance(inputs, Mapping):
            raise TypeError("inputs must be a mapping")
        if idempotency_key is not None and (
            not plant_id or not operation or not request_digest
        ):
            raise ValueError("plant_id, operation, and request_digest are required for idempotency")
        plant = inputs["plant_id"]
        if plant_id is not None and plant_id != plant:
            raise DrawingPlantMismatch("Association plant ID differs from its inputs")
        for _attempt in range(2):
            try:
                with self._guard(), Session(self.engine) as session:
                    with session.begin():
                        if drawing_job is None:
                            _require_drawing_plant(session.get(Job, inputs["drawing_job_id"]), owner, plant)
                        elif drawing_job["id"] != inputs["drawing_job_id"]:
                            raise ValueError("Drawing ID differs from the association inputs")
                        if idempotency_key is not None:
                            stored = session.get(
                                AssociationIdempotency,
                                (owner, plant_id, operation, idempotency_key),
                                with_for_update=True,
                            )
                            if stored is not None:
                                if stored.request_digest != request_digest:
                                    raise AssociationIdempotencyConflict(
                                        "Idempotency-Key was already used for a different request"
                                    )
                                return stored.run_id, False
                        now = _utcnow()
                        self._ensure_owner_rows(session, owner, project)
                        if drawing_job is not None:
                            drawing_project = str(drawing_job["project"])
                            if drawing_project != project:
                                raise ValueError("Drawing and association projects must match")
                            session.add(Job(
                                id=str(drawing_job["id"]),
                                owner=owner,
                                project=project,
                                status="queued",
                                inputs=_drawing_inputs(drawing_job["inputs"], plant, self._call_policy),
                                expected=drawing_job.get("expected"),
                                progress={},
                                result_index=None,
                                attempt=None,
                                created_at=now,
                                updated_at=now,
                            ))
                        session.add(Job(
                            id=run_id,
                            owner=owner,
                            project=project,
                            status="queued",
                            inputs=dict(inputs),
                            expected=None,
                            progress={},
                            result_index=None,
                            attempt=None,
                            created_at=now,
                            updated_at=now,
                        ))
                        if idempotency_key is not None:
                            session.add(AssociationIdempotency(
                                owner=owner,
                                plant_id=str(plant_id),
                                operation=str(operation),
                                idempotency_key=idempotency_key,
                                request_digest=str(request_digest),
                                run_id=run_id,
                                created_at=now,
                            ))
                        return run_id, True
            except IntegrityError:
                if idempotency_key is None:
                    raise
        raise AssociationIdempotencyConflict("Concurrent idempotency request could not be reconciled")

    def get_association_devices(self, run_id: str, *, owner: str) -> dict[str, Any] | None:
        with self._guard(), Session(self.engine) as session:
            row = session.get(AssociationDeviceSnapshot, run_id)
            if row is None or row.owner != owner:
                return None
            return _json_dict(row.payload)

    def freeze_association_devices(
        self,
        run_id: str,
        attempt: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        """Persist the first device response for this run, fenced by its attempt."""
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                job = session.get(Job, run_id, with_for_update=True)
                if job is None or job.attempt != attempt or job.status in TERMINAL_STATUSES:
                    return None
                inputs = _json_dict(job.inputs)
                if inputs.get("kind") != "association":
                    raise ValueError("Device snapshot belongs only to association runs")
                plant_id = str(inputs.get("plant_id") or "")
                stored = session.get(AssociationDeviceSnapshot, run_id, with_for_update=True)
                if stored is not None:
                    if stored.owner != job.owner or stored.plant_id != plant_id:
                        raise RuntimeError("Frozen device snapshot ownership mismatch")
                    return _json_dict(stored.payload)
                value = dict(payload)
                session.add(AssociationDeviceSnapshot(
                    run_id=run_id,
                    owner=job.owner,
                    plant_id=plant_id,
                    payload=value,
                    created_at=_utcnow(),
                ))
                return value

    def begin_association_revision(
        self,
        run_id: str,
        attempt: str,
        *,
        owner: str,
        plant_id: str,
        source_drawing_job_id: str,
        source_version: str,
        revision_job_id: str,
        cloned_inputs: Mapping[str, Any],
        finding: Mapping[str, Any],
        depth: int,
        max_revisions: int,
    ) -> dict[str, Any] | None:
        """Create one cloned drawing job and move the same run onto its revision."""
        if depth < 1 or max_revisions < 1:
            raise ValueError("Revision depth and budget must be positive")
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                run = session.get(Job, run_id, with_for_update=True)
                if (
                    run is None
                    or run.owner != owner
                    or run.attempt != attempt
                    or run.status in TERMINAL_STATUSES
                ):
                    return None
                stored_inputs = _json_dict(run.inputs)
                if stored_inputs.get("kind") != "association":
                    raise ValueError("Drawing revisions belong only to association runs")
                if str(stored_inputs.get("plant_id")) != plant_id:
                    raise ValueError("Association revision belongs to a different plant")
                current_drawing = stored_inputs.get("drawing_job_id")
                if current_drawing != source_drawing_job_id:
                    active = session.get(Job, current_drawing, with_for_update=True)
                    active_progress = _json_dict(active.progress) if active is not None else {}
                    lineage = active_progress.get("revision")
                    if (
                        active is not None
                        and active.owner == owner
                        and active.project == run.project
                        and isinstance(lineage, Mapping)
                        and lineage.get("source_run_id") == run_id
                    ):
                        return {
                            "drawing_job_id": current_drawing,
                            "created": False,
                            "revision": dict(lineage),
                        }
                    raise ValueError("Association run already points to another drawing")
                if depth > max_revisions:
                    return {"budget_exhausted": True}

                source = session.get(Job, source_drawing_job_id, with_for_update=True)
                if (
                    source is None
                    or source.owner != owner
                    or source.project != run.project
                    or source.status not in SUCCESS_STATUSES
                ):
                    raise ValueError("Revision source drawing is unavailable for this owner and project")
                _require_drawing_plant(source, owner, plant_id)
                existing = session.get(Job, revision_job_id, with_for_update=True)
                lineage = {
                    "source_run_id": run_id,
                    "source_drawing_job_id": source_drawing_job_id,
                    "source_version": source_version,
                    "depth": depth,
                    "finding": dict(finding),
                }
                if existing is not None:
                    stored_lineage = _json_dict(existing.progress).get("revision")
                    if (
                        existing.owner != owner
                        or existing.project != run.project
                        or stored_lineage != lineage
                    ):
                        raise ValueError("Revision job id already refers to another revision")
                    return {
                        "drawing_job_id": revision_job_id,
                        "created": False,
                        "revision": dict(stored_lineage),
                    }

                now = _utcnow()
                progress = {
                    "phase": "revision_queued",
                    "plant_id": plant_id,
                    "revision_finding": dict(finding),
                    "revision": lineage,
                }
                session.add(Job(
                    id=revision_job_id,
                    owner=owner,
                    project=run.project,
                    status="queued",
                    inputs=_drawing_inputs(cloned_inputs, plant_id, self._call_policy),
                    expected=source.expected,
                    progress=progress,
                    result_index=None,
                    attempt=None,
                    created_at=now,
                    updated_at=now,
                ))
                history = stored_inputs.get("drawing_revisions")
                revisions = list(history) if isinstance(history, list) else []
                original = stored_inputs.get("original_drawing_job_id") or source_drawing_job_id
                revisions.append({
                    "drawing_job_id": revision_job_id,
                    "source_drawing_job_id": source_drawing_job_id,
                    "source_version": source_version,
                    "finding": dict(finding),
                })
                stored_inputs.update(
                    drawing_job_id=revision_job_id,
                    original_drawing_job_id=original,
                    revision_depth=depth,
                    drawing_revisions=revisions,
                )
                run.inputs = stored_inputs
                run.status = "queued"
                run.progress = {
                    **_json_dict(run.progress),
                    "phase": "waiting_inputs",
                    "drawing_job_id": revision_job_id,
                    "drawing_version": source_version,
                    "drawing_revision": dict(finding),
                    "revision": lineage,
                    "revision_enqueued": False,
                }
                run.result_index = None
                run.updated_at = now
                return {
                    "drawing_job_id": revision_job_id,
                    "created": True,
                    "revision": lineage,
                }

    def mark_association_revision_enqueued(
        self, run_id: str, attempt: str, revision_job_id: str
    ) -> bool:
        """Record that the run's current revision drawing job has been queued."""
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                job = session.get(Job, run_id, with_for_update=True)
                if job is None or job.attempt != attempt or job.status in TERMINAL_STATUSES:
                    return False
                inputs = _json_dict(job.inputs)
                if inputs.get("kind") != "association" or inputs.get("drawing_job_id") != revision_job_id:
                    return False
                progress = _json_dict(job.progress)
                if not isinstance(progress.get("revision"), Mapping):
                    return False
                progress["revision_enqueued"] = True
                job.progress = progress
                job.updated_at = _utcnow()
                return True
