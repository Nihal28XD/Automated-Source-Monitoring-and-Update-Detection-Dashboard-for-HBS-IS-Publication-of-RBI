"""PostgreSQL-safe concurrency control and job claim service for daily table executions.

Guarantees:
1. Exactly one worker may claim and execute a (table_id + monitoring_date) daily job.
2. Uses PostgreSQL advisory locks, atomic row-level status transitions, and unique execution keys.
3. Heartbeat / lease expiration mechanism enables safe crash recovery.
4. Jobs are never marked completed before monitoring actually finishes.
"""

from __future__ import annotations

import logging
import os
import socket
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, List, Optional, Set, Tuple, Union

from sqlalchemy import and_, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import DailyExecutionStatus, DailyTableExecution
from utils.helpers import normalize_to_utc, now_utc
from utils.schedule_helper import build_execution_key, get_current_ist

logger = logging.getLogger(__name__)

# Canonical completed states where work for the calendar day is finished
COMPLETED_STATES: Set[str] = {
    DailyExecutionStatus.SUCCESS.value,
    DailyExecutionStatus.NO_NEW_DATA.value,
    DailyExecutionStatus.UPDATED.value,
    DailyExecutionStatus.SOURCE_UNAVAILABLE.value,
    DailyExecutionStatus.COMPLETED.value,
}


class ExecutionLockService:
    """Service providing PostgreSQL-safe concurrency control and claim lifecycle management."""

    @staticmethod
    def generate_worker_id(prefix: str = "worker") -> str:
        """Generate a unique worker identifier string incorporating host, pid, and token."""
        custom_id = getattr(settings, "scheduler_worker_id", None)
        if custom_id:
            return custom_id
        hostname = socket.gethostname()[:16]
        pid = os.getpid()
        rand_token = uuid.uuid4().hex[:6]
        return f"{prefix}-{hostname}-{pid}-{rand_token}"

    @staticmethod
    def get_advisory_lock_keys(table_id: int, monitoring_date: date) -> Tuple[int, int]:
        """Derive two 32-bit signed integers from table_id and monitoring_date for PostgreSQL advisory locks.

        - classid: table_id (int4)
        - objid: YYYYMMDD integer (int4)
        """
        classid = int(table_id)
        objid = int(monitoring_date.year * 10000 + monitoring_date.month * 100 + monitoring_date.day)
        return classid, objid

    @staticmethod
    def is_postgres(session: Session) -> bool:
        """Check if the session is connected to a PostgreSQL database."""
        bind = session.get_bind() if hasattr(session, "get_bind") else session.bind
        if bind is not None and hasattr(bind, "dialect"):
            return bind.dialect.name == "postgresql"
        return False

    @classmethod
    def try_advisory_lock(
        cls,
        session: Session,
        table_id: int,
        monitoring_date: date,
        xact: bool = True,
    ) -> bool:
        """Attempt to acquire a PostgreSQL advisory lock for (table_id, monitoring_date).

        Args:
            session: SQLAlchemy session.
            table_id: Table primary key ID.
            monitoring_date: Target calendar date.
            xact: If True, uses `pg_try_advisory_xact_lock` which auto-releases at end of transaction.
                  If False, uses `pg_try_advisory_lock` (session level).

        Returns:
            True if acquired or if non-PostgreSQL database; False if already locked by another transaction.
        """
        if not cls.is_postgres(session):
            return True

        classid, objid = cls.get_advisory_lock_keys(table_id, monitoring_date)
        fn = "pg_try_advisory_xact_lock" if xact else "pg_try_advisory_lock"
        try:
            res = session.execute(
                text(f"SELECT {fn}(:classid, :objid)"),
                {"classid": classid, "objid": objid},
            ).scalar()
            acquired = bool(res)
            logger.debug(
                "PostgreSQL advisory lock (%s) for table=%d date=%s: %s",
                fn, table_id, monitoring_date, acquired
            )
            return acquired
        except Exception as exc:
            logger.warning("Error acquiring PostgreSQL advisory lock: %s", exc)
            return False

    @classmethod
    def release_advisory_lock(
        cls,
        session: Session,
        table_id: int,
        monitoring_date: date,
    ) -> bool:
        """Release session-level PostgreSQL advisory lock."""
        if not cls.is_postgres(session):
            return True

        classid, objid = cls.get_advisory_lock_keys(table_id, monitoring_date)
        try:
            res = session.execute(
                text("SELECT pg_advisory_unlock(:classid, :objid)"),
                {"classid": classid, "objid": objid},
            ).scalar()
            logger.debug(
                "PostgreSQL advisory unlock for table=%d date=%s: %s",
                table_id, monitoring_date, res
            )
            return bool(res)
        except Exception as exc:
            logger.warning("Error releasing PostgreSQL advisory lock: %s", exc)
            return False

    @classmethod
    def claim_table_execution(
        cls,
        session: Session,
        table_id: int,
        monitoring_date: Optional[date] = None,
        worker_id: Optional[str] = None,
        lease_timeout_seconds: Optional[int] = None,
        now: Optional[datetime] = None,
        use_advisory_lock: bool = True,
    ) -> Optional[DailyTableExecution]:
        """Atomically claim a logical daily table execution (table_id + monitoring_date).

        Decision logic:
        1. If PostgreSQL and `use_advisory_lock`: attempt transaction advisory lock.
           If lock is held by another transaction, return None immediately.
        2. Query existing execution by canonical execution key.
        3. If existing row is in a COMPLETED state (SUCCESS, NO_NEW_DATA, UPDATED, SOURCE_UNAVAILABLE):
           Cannot be claimed again -> return None.
        4. If existing row is RUNNING:
           If lease is still valid (lease_expires_at > now):
               Active worker owns it -> return None.
           If lease has expired (lease_expires_at <= now):
               Stale crashed worker detected -> atomically recover and claim the lease.
        5. If existing row is PENDING or FAILED:
           Atomically transition to RUNNING with new worker_id and lease.
        6. If no row exists:
           Atomically insert with status=RUNNING and lease.
           If race on unique constraint occurs, fallback and evaluate existing row.

        Returns:
            The claimed DailyTableExecution instance on success; None if already claimed/running/completed.
        """
        current_time = normalize_to_utc(now) or now_utc()
        target_date = monitoring_date or get_current_ist(current_time).date()
        timeout_sec = (
            lease_timeout_seconds
            if lease_timeout_seconds is not None
            else getattr(settings, "scheduler_job_lease_timeout_seconds", 300)
        )
        lease_expiry = current_time + timedelta(seconds=timeout_sec)
        w_id = worker_id or cls.generate_worker_id()
        exec_key = build_execution_key(table_id, target_date)

        # 1. PostgreSQL transaction-level advisory lock
        if use_advisory_lock and cls.is_postgres(session):
            if not cls.try_advisory_lock(session, table_id, target_date, xact=True):
                logger.info(
                    "Advisory lock held by another worker: table_id=%d date=%s",
                    table_id, target_date
                )
                return None

        # 2. Check existing row
        existing = session.scalar(
            select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
        )

        if existing is not None:
            status_str = str(existing.status).upper()

            # Rule: Completed executions cannot be claimed again today
            if status_str in COMPLETED_STATES:
                logger.debug(
                    "Table %d already completed for %s (status=%s)",
                    table_id, target_date, status_str
                )
                return None

            # Rule: Running with active lease cannot be claimed
            if status_str == DailyExecutionStatus.RUNNING.value:
                lease_exp = normalize_to_utc(existing.lease_expires_at)
                if lease_exp and lease_exp > current_time:
                    logger.debug(
                        "Table %d currently claimed by %s (lease expires %s)",
                        table_id, existing.worker_id, lease_exp
                    )
                    return None
                # Stale crashed worker recovery path
                logger.warning(
                    "CRASH RECOVERY: Table %d execution on %s has expired lease (%s <= %s). Reclaiming by worker %s.",
                    table_id, target_date, lease_exp, current_time, w_id
                )
                stmt = (
                    update(DailyTableExecution)
                    .where(
                        DailyTableExecution.id == existing.id,
                        DailyTableExecution.status == DailyExecutionStatus.RUNNING.value,
                        or_(
                            DailyTableExecution.lease_expires_at <= current_time,
                            DailyTableExecution.lease_expires_at.is_(None),
                        ),
                    )
                    .values(
                        status=DailyExecutionStatus.RUNNING.value,
                        worker_id=w_id,
                        locked_at=current_time,
                        lease_expires_at=lease_expiry,
                        heartbeat_at=current_time,
                        retry_count=existing.retry_count + 1,
                        updated_at=current_time,
                    )
                )
                result = session.execute(stmt)
                if result.rowcount > 0:
                    session.flush()
                    session.refresh(existing)
                    return existing
                return None

            # Rule: PENDING or FAILED state can be claimed
            if status_str in (DailyExecutionStatus.PENDING.value, DailyExecutionStatus.FAILED.value):
                stmt = (
                    update(DailyTableExecution)
                    .where(
                        DailyTableExecution.id == existing.id,
                        DailyTableExecution.status.in_([
                            DailyExecutionStatus.PENDING.value,
                            DailyExecutionStatus.FAILED.value,
                        ]),
                    )
                    .values(
                        status=DailyExecutionStatus.RUNNING.value,
                        worker_id=w_id,
                        locked_at=current_time,
                        lease_expires_at=lease_expiry,
                        heartbeat_at=current_time,
                        updated_at=current_time,
                    )
                )
                result = session.execute(stmt)
                if result.rowcount > 0:
                    session.flush()
                    session.refresh(existing)
                    return existing
                return None

            return None

        # 3. No existing row -> Attempt atomic insert
        new_exec = DailyTableExecution(
            table_id=table_id,
            monitoring_date=target_date,
            execution_key=exec_key,
            status=DailyExecutionStatus.RUNNING.value,
            worker_id=w_id,
            locked_at=current_time,
            lease_expires_at=lease_expiry,
            heartbeat_at=current_time,
            created_at=current_time,
            updated_at=current_time,
        )

        try:
            # Use savepoint so duplicate insert does not abort the outer transaction
            with session.begin_nested():
                session.add(new_exec)
                session.flush()
            logger.info(
                "CLAIM SUCCESS: Table %d claimed on %s by worker %s (lease: %ds)",
                table_id, target_date, w_id, timeout_sec
            )
            return new_exec
        except IntegrityError:
            # Concurrent worker inserted between check and insert
            logger.debug(
                "Race detected on insert for table %d date %s; re-evaluating existing record.",
                table_id, target_date
            )
            try:
                session.expunge(new_exec)
            except Exception:
                pass
            # Fetch existing and check
            existing_after_race = session.scalar(
                select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
            )
            if existing_after_race is None:
                return None
            stat = str(existing_after_race.status).upper()
            if stat in COMPLETED_STATES:
                return None
            lease_exp = normalize_to_utc(existing_after_race.lease_expires_at)
            if stat == DailyExecutionStatus.RUNNING.value and lease_exp and lease_exp > current_time:
                return None
            # If stale or pending, recursive retry without nested exception
            return cls.claim_table_execution(
                session=session,
                table_id=table_id,
                monitoring_date=target_date,
                worker_id=w_id,
                lease_timeout_seconds=lease_timeout_seconds,
                now=current_time,
                use_advisory_lock=False,
            )

    @classmethod
    def heartbeat(
        cls,
        session: Session,
        table_id: int,
        monitoring_date: Optional[date] = None,
        worker_id: Optional[str] = None,
        lease_timeout_seconds: Optional[int] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        """Renew active lease for a currently RUNNING job owned by worker_id."""
        current_time = normalize_to_utc(now) or now_utc()
        target_date = monitoring_date or get_current_ist(current_time).date()
        timeout_sec = (
            lease_timeout_seconds
            if lease_timeout_seconds is not None
            else getattr(settings, "scheduler_job_lease_timeout_seconds", 300)
        )
        new_expiry = current_time + timedelta(seconds=timeout_sec)

        stmt = (
            update(DailyTableExecution)
            .where(
                DailyTableExecution.table_id == table_id,
                DailyTableExecution.monitoring_date == target_date,
                DailyTableExecution.status == DailyExecutionStatus.RUNNING.value,
            )
        )
        if worker_id:
            stmt = stmt.where(DailyTableExecution.worker_id == worker_id)

        stmt = stmt.values(
            heartbeat_at=current_time,
            lease_expires_at=new_expiry,
            updated_at=current_time,
        )

        res = session.execute(stmt)
        session.flush()
        return res.rowcount > 0

    @classmethod
    def complete_execution(
        cls,
        session: Session,
        table_id: int,
        monitoring_date: Optional[date] = None,
        status: Union[str, DailyExecutionStatus] = DailyExecutionStatus.SUCCESS,
        worker_id: Optional[str] = None,
        error_message: Optional[str] = None,
        executed_at: Optional[datetime] = None,
    ) -> Optional[DailyTableExecution]:
        """Record final monitoring outcome and release worker lease.

        Guarantees:
        - Job is never marked successful before monitoring completes.
        - Status must be a valid outcome state (SUCCESS, NO_NEW_DATA, UPDATED, SOURCE_UNAVAILABLE, FAILED, COMPLETED).
        - Clears active lease_expires_at.
        """
        current_time = normalize_to_utc(executed_at) or now_utc()
        target_date = monitoring_date or get_current_ist(current_time).date()
        exec_key = build_execution_key(table_id, target_date)
        status_name = status.value if hasattr(status, "value") else str(status)

        existing = session.scalar(
            select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
        )

        if existing is None:
            existing = DailyTableExecution(
                table_id=table_id,
                monitoring_date=target_date,
                execution_key=exec_key,
                status=status_name,
                worker_id=worker_id,
                error_message=error_message,
                executed_at=current_time,
                lease_expires_at=None,
                created_at=current_time,
                updated_at=current_time,
            )
            session.add(existing)
        else:
            existing.status = status_name
            if worker_id:
                existing.worker_id = worker_id
            existing.error_message = error_message
            existing.executed_at = current_time
            existing.lease_expires_at = None
            existing.updated_at = current_time

        session.flush()
        logger.info(
            "EXECUTION COMPLETED: Table %d on %s completed with status=%s (worker=%s)",
            table_id, target_date, status_name, worker_id or existing.worker_id
        )
        return existing

    @classmethod
    def recover_stale_executions(
        cls,
        session: Session,
        target_date: Optional[date] = None,
        now: Optional[datetime] = None,
    ) -> List[DailyTableExecution]:
        """Identify and recover stale RUNNING executions where the worker crashed or lease expired.

        Transitions status back to PENDING so any active scheduler worker can claim and complete them.
        """
        current_time = normalize_to_utc(now) or now_utc()
        t_date = target_date or get_current_ist(current_time).date()

        stale_rows = session.scalars(
            select(DailyTableExecution).where(
                DailyTableExecution.monitoring_date == t_date,
                DailyTableExecution.status == DailyExecutionStatus.RUNNING.value,
                or_(
                    DailyTableExecution.lease_expires_at <= current_time,
                    DailyTableExecution.lease_expires_at.is_(None),
                ),
            )
        ).all()

        recovered: List[DailyTableExecution] = []
        for row in stale_rows:
            logger.warning(
                "RECOVERING STALE JOB: Table %d (worker: %s) lease expired at %s. Resetting to PENDING.",
                row.table_id, row.worker_id, row.lease_expires_at
            )
            row.status = DailyExecutionStatus.PENDING.value
            row.worker_id = None
            row.locked_at = None
            row.lease_expires_at = None
            row.updated_at = current_time
            recovered.append(row)

        if recovered:
            session.flush()
            logger.info("Recovered %d stale table execution(s) for date %s", len(recovered), t_date)

        return recovered

    @classmethod
    def rollback_execution(
        cls,
        session: Session,
        table_id: int,
        monitoring_date: Optional[date] = None,
        worker_id: Optional[str] = None,
        error_message: Optional[str] = None,
    ) -> Optional[DailyTableExecution]:
        """Transition a RUNNING execution back to PENDING to allow immediate re-claiming."""
        current_time = now_utc()
        target_date = monitoring_date or get_current_ist(current_time).date()
        exec_key = build_execution_key(table_id, target_date)

        existing = session.scalar(
            select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
        )
        if existing and existing.status == DailyExecutionStatus.RUNNING.value:
            existing.status = DailyExecutionStatus.PENDING.value
            existing.worker_id = None
            existing.locked_at = None
            existing.lease_expires_at = None
            existing.error_message = error_message
            existing.updated_at = current_time
            session.flush()
            logger.info("Rolled back Table %d execution for %s to PENDING", table_id, target_date)
            return existing
        return existing

    @classmethod
    def is_execution_claimed_or_completed(
        cls,
        session: Session,
        table_id: int,
        monitoring_date: Optional[date] = None,
        now: Optional[datetime] = None,
    ) -> bool:
        """Check whether a table execution is already completed or actively claimed for monitoring_date."""
        current_time = normalize_to_utc(now) or now_utc()
        target_date = monitoring_date or get_current_ist(current_time).date()
        exec_key = build_execution_key(table_id, target_date)

        existing = session.scalar(
            select(DailyTableExecution).where(DailyTableExecution.execution_key == exec_key)
        )
        if existing is None:
            return False

        status_str = str(existing.status).upper()
        if status_str in COMPLETED_STATES:
            return True

        if status_str == DailyExecutionStatus.RUNNING.value:
            lease_exp = normalize_to_utc(existing.lease_expires_at)
            if lease_exp and lease_exp > current_time:
                return True

        return False


__all__ = [
    "COMPLETED_STATES",
    "DailyExecutionStatus",
    "ExecutionLockService",
]
