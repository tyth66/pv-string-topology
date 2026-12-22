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


def _make_engine(url: str) -> Engine:
    if not url.startswith("sqlite"):
        return create_engine(url, pool_pre_ping=True)
    connect_args = {"check_same_thread": False, "timeout": 30}
    if ":memory:" in url or url in {"sqlite://", "sqlite+pysqlite://"}:
        return create_engine(url, connect_args=connect_args, poolclass=StaticPool)
    return create_engine(url, connect_args=connect_args)


@boundary_adapter
def _initialize_schema(engine: Engine) -> None:
    if engine.dialect.name not in {"mysql", "mariadb"}:
        Base.metadata.create_all(engine)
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
            Base.metadata.create_all(connection)
            connection.commit()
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
        return {
            "id": job.id,
            "owner": job.owner,
            "project": job.project,
            "status": job.status,
            "inputs": _json_dict(job.inputs),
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

    def create(self, owner: str, project: str, job_id: str, inputs: dict, expected: int | None) -> None:
        if not owner or not project or not job_id:
            raise ValueError("owner, project, and job_id are required")
        if not isinstance(inputs, Mapping):
            raise TypeError("inputs must be a mapping")
        now = _utcnow()
        with self._guard(), Session(self.engine) as session:
            with session.begin():
                self._ensure_owner_rows(session, owner, project)
                session.add(Job(
                    id=job_id,
                    owner=owner,
                    project=project,
                    status="queued",
                    inputs=dict(inputs),
                    expected=expected,
                    progress={},
                    result_index=None,
                    attempt=None,
                    created_at=now,
                    updated_at=now,
                ))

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

    def commit_recovery(self, job_id, attempt, previous, digest):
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
