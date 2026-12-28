"""Scheduler status service and run-level state management.

Provides persistence and query APIs for:
1. Scheduler state and heartbeat tracking.
2. MonitoringRun creation, real-time progress, duration, and completion.
3. Safe run locking to prevent duplicate concurrent runs.
4. Observable status metrics for Dashboard and CLI diagnostics.
"""

from __future__ import annotations

import logging
import os
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import desc, func, select
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import HBSTable, MonitoringRun, MonitoringStatus, SchedulerState, Source
from utils.helpers import normalize_to_utc, now_utc

IST = timezone(timedelta(hours=5, minutes=30))

def _get_current_ist(dt: Optional[datetime] = None) -> datetime:
    norm = normalize_to_utc(dt) or now_utc()
    return norm.astimezone(IST)

logger = logging.getLogger(__name__)


class SchedulerStatusService:
    """Service managing scheduler state, run-level tracking, locks, and progress."""

    @staticmethod
    def get_or_create_state(session: Session) -> SchedulerState:
        """Get or initialize singleton SchedulerState record."""
        state = session.get(SchedulerState, 1)
        if state is None:
            now = now_utc()
            state = SchedulerState(
                id=1,
                scheduler_enabled=False,
                schedule_frequency="ON_DEMAND",
                schedule_time="",
                schedule_timezone=settings.scheduler_timezone,
                is_scheduler_running=False,
                current_run_status="IDLE",
                next_run_at=None,
                updated_at=now,
            )
            session.add(state)
            session.flush()
        else:
            state.scheduler_enabled = False
            state.is_scheduler_running = False
            state.schedule_frequency = "ON_DEMAND"
            state.next_run_at = None
        return state

    @staticmethod
    def update_heartbeat(session: Session, is_running: bool = False) -> None:
        """Update run-state heartbeat timestamp (scheduler disabled in on-demand mode)."""
        try:
            state = SchedulerStatusService.get_or_create_state(session)
            state.last_heartbeat_at = now_utc()
            state.is_scheduler_running = False
            state.scheduler_enabled = False
            state.next_run_at = None
            session.commit()
        except Exception as exc:
            logger.debug("Failed to update heartbeat: %s", exc)
            session.rollback()

    @staticmethod
    def set_scheduler_stopped(session: Session) -> None:
        """Mark scheduler as stopped."""
        try:
            state = SchedulerStatusService.get_or_create_state(session)
            state.is_scheduler_running = False
            session.commit()
        except Exception as exc:
            logger.debug("Failed to update scheduler stopped state: %s", exc)
            session.rollback()

    @staticmethod
    def acquire_run_lock(session: Session, owner: Optional[str] = None, timeout_seconds: int = 3600) -> bool:
        """Attempt to acquire run lock to prevent duplicate runs.

        Returns True if lock acquired; False if already locked by an active run.
        """
        now = now_utc()
        owner_str = owner or f"pid_{os.getpid()}_{uuid.uuid4().hex[:6]}"
        state = SchedulerStatusService.get_or_create_state(session)

        if state.run_lock_owner and state.run_lock_acquired_at:
            elapsed = (now - normalize_to_utc(state.run_lock_acquired_at)).total_seconds()
            if elapsed < timeout_seconds and state.current_run_status in ("RUNNING", "CHECKING"):
                logger.warning(
                    "Monitoring run already in progress (Locked by '%s' %d seconds ago).",
                    state.run_lock_owner,
                    int(elapsed),
                )
                return False
            else:
                logger.warning("Overriding stale monitoring run lock from '%s' (%d sec old).", state.run_lock_owner, int(elapsed))

        state.run_lock_owner = owner_str
        state.run_lock_acquired_at = now
        session.commit()
        return True

    @staticmethod
    def release_run_lock(session: Session) -> None:
        """Release the run lock."""
        try:
            state = SchedulerStatusService.get_or_create_state(session)
            state.run_lock_owner = None
            state.run_lock_acquired_at = None
            session.commit()
        except Exception as exc:
            logger.debug("Failed to release run lock: %s", exc)
            session.rollback()

    @staticmethod
    def start_monitoring_run(
        session: Session,
        schedule_type: str = "DAILY",
        tables_total: int = 0,
        tables_due: int = 0,
        run_id: Optional[str] = None,
    ) -> MonitoringRun:
        """Create and persist a new MonitoringRun record and update live state."""
        import uuid
        now = now_utc()
        ist_now = _get_current_ist(now)
        actual_run_id = run_id or f"{ist_now.strftime('%Y-%m-%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"

        monitoring_run = MonitoringRun(
            run_id=actual_run_id,
            started_at=now,
            schedule_type=schedule_type,
            status="RUNNING",
            tables_total=tables_total,
            tables_checked=0,
            tables_updated=0,
            tables_no_new_data=0,
            tables_unavailable=0,
            tables_failed=0,
            emails_sent=0,
            emails_failed=0,
        )
        session.add(monitoring_run)

        # Update SchedulerState
        state = SchedulerStatusService.get_or_create_state(session)
        state.current_run_id = actual_run_id
        state.current_run_status = "RUNNING"
        state.last_run_started_at = now
        state.tables_total = tables_total
        state.tables_due = tables_due
        state.tables_checked = 0
        state.tables_updated = 0
        state.tables_no_new_data = 0
        state.tables_unavailable = 0
        state.tables_failed = 0
        state.emails_sent = 0
        state.emails_failed = 0
        state.last_error = None
        state.current_table_id = None
        state.current_table_number = None
        state.current_table_name = None
        state.current_source = None
        state.current_endpoint = None

        session.commit()
        logger.info("==================================================")
        logger.info("RUN: Started | Run ID: %s | Schedule: %s | Expected Tables: %d", actual_run_id, schedule_type, tables_due)
        return monitoring_run

    @staticmethod
    def update_table_checking(
        session: Session,
        run_id: str,
        table_id: int,
        table_number: str,
        table_name: str,
        source_name: str,
        endpoint: str,
    ) -> None:
        """Update live status to indicate a specific table is currently being evaluated."""
        SchedulerStatusService.record_table_started(
            session=session,
            table_id=table_id,
            table_number=table_number,
            table_name=table_name,
            source_name=source_name,
            endpoint=endpoint,
            active_checks_count=1,
            active_table_numbers=table_number,
            run_id=run_id,
        )

    @staticmethod
    def record_table_started(
        session: Session,
        table_id: int,
        table_number: str,
        table_name: str,
        source_name: str,
        endpoint: str,
        active_checks_count: int = 1,
        active_table_numbers: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> None:
        """Update live status to indicate table check has started."""
        try:
            state = SchedulerStatusService.get_or_create_state(session)
            state.current_run_status = "CHECKING"
            state.current_table_id = table_id
            state.current_table_number = table_number
            state.current_table_name = table_name
            state.current_source = source_name
            state.current_endpoint = endpoint
            state.active_checks_count = max(1, active_checks_count)
            if active_table_numbers:
                state.active_table_numbers = active_table_numbers
            elif not state.active_table_numbers:
                state.active_table_numbers = table_number
            if not state.last_run_started_at:
                state.last_run_started_at = now_utc()
            session.commit()
        except Exception as exc:
            logger.debug("Failed to record table started in db: %s", exc)
            session.rollback()

    @staticmethod
    def record_table_result(
        session: Session,
        run_id: str,
        status: MonitoringStatus,
        notification_sent: bool = False,
        notification_error: Optional[str] = None,
    ) -> None:
        """Increment progress counters on MonitoringRun and SchedulerState."""
        SchedulerStatusService.record_table_completed(
            session=session,
            table_id=0,
            table_number="",
            status=status,
            notification_sent=notification_sent,
            notification_error=notification_error,
            active_checks_count=0,
            run_id=run_id,
        )

    @staticmethod
    def record_table_completed(
        session: Session,
        table_id: int,
        table_number: str,
        status: MonitoringStatus,
        notification_sent: bool = False,
        notification_error: Optional[str] = None,
        active_checks_count: int = 0,
        active_table_numbers: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> None:
        """Increment progress counters and update active check state on table completion."""
        try:
            m_run = session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id)) if run_id else None
            state = SchedulerStatusService.get_or_create_state(session)

            is_upd = bool(
                getattr(status, "is_updated", False)
                or status in (MonitoringStatus.UPDATED, MonitoringStatus.NEW_DATA_DETECTED)
            )
            is_nnd = bool(
                getattr(status, "is_no_change", False)
                or status in (MonitoringStatus.NO_NEW_DATA, MonitoringStatus.BASELINE_ESTABLISHED)
            )
            is_unav = status == MonitoringStatus.SOURCE_UNAVAILABLE
            is_err = bool(
                not is_unav
                and (
                    getattr(status, "is_failure", False)
                    or status in (MonitoringStatus.ERROR, MonitoringStatus.PUBLICATION_DELAYED)
                )
            )

            if m_run:
                m_run.tables_checked += 1
                if is_upd:
                    m_run.tables_updated += 1
                elif is_nnd:
                    m_run.tables_no_new_data += 1
                elif is_unav:
                    m_run.tables_unavailable += 1
                elif is_err:
                    m_run.tables_failed += 1

                if notification_sent:
                    m_run.emails_sent += 1
                if notification_error:
                    m_run.emails_failed += 1

            state.tables_checked += 1
            if is_upd:
                state.tables_updated += 1
            elif is_nnd:
                state.tables_no_new_data += 1
            elif is_unav:
                state.tables_unavailable += 1
            elif is_err:
                state.tables_failed += 1

            if notification_sent:
                state.emails_sent += 1
            if notification_error:
                state.emails_failed += 1

            state.active_checks_count = max(0, active_checks_count)
            state.active_table_numbers = active_table_numbers
            if active_checks_count <= 0:
                state.current_run_status = "IDLE"
                state.current_table_id = None
                state.current_table_number = None
                state.current_table_name = None
                state.current_source = None
                state.current_endpoint = None

            state.last_run_completed_at = now_utc()
            session.commit()
        except Exception as exc:
            logger.debug("Failed to record table result in run tracker: %s", exc)
            session.rollback()

    @staticmethod
    def complete_monitoring_run(
        session: Session,
        run_id: str,
        status: str = "COMPLETED",
        error_message: Optional[str] = None,
        results_summary_json: Optional[str] = None,
    ) -> Optional[MonitoringRun]:
        """Mark monitoring run complete, calculate duration, and update state."""
        now = now_utc()
        m_run = session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
        duration = 0.0

        if m_run:
            if getattr(m_run, "cancel_requested", False):
                status = "CANCELLED"
            m_run.completed_at = now
            m_run.status = status
            m_run.error_message = error_message
            if results_summary_json is not None:
                m_run.results_summary_json = results_summary_json
            if m_run.started_at:
                start_norm = normalize_to_utc(m_run.started_at)
                duration = round((now - start_norm).total_seconds(), 2)
                m_run.duration_seconds = duration

        state = SchedulerStatusService.get_or_create_state(session)
        state.last_run_completed_at = now
        state.current_run_status = status
        state.next_run_at = None
        state.last_error = error_message
        state.current_table_id = None
        state.current_table_number = None
        state.current_table_name = None
        state.current_source = None
        state.current_endpoint = None

        # Release lock
        state.run_lock_owner = None
        state.run_lock_acquired_at = None

        session.commit()

        checked = m_run.tables_checked if m_run else state.tables_checked
        updated = m_run.tables_updated if m_run else state.tables_updated
        nnd = m_run.tables_no_new_data if m_run else state.tables_no_new_data
        unav = m_run.tables_unavailable if m_run else state.tables_unavailable
        fail = m_run.tables_failed if m_run else state.tables_failed
        sent = m_run.emails_sent if m_run else state.emails_sent
        mail_fail = m_run.emails_failed if m_run else state.emails_failed

        logger.info("==================================================")
        logger.info("RUN: Completed | Status: %s | Duration: %.2fs", status, duration)
        logger.info(
            "Summary: Checked=%d | Updated=%d | NoNewData=%d | Unavailable=%d | Errors=%d | EmailsSent=%d | EmailsFailed=%d",
            checked, updated, nnd, unav, fail, sent, mail_fail
        )
        logger.info("==================================================")
        return m_run

    @staticmethod
    def recover_interrupted_runs(session: Session) -> int:
        """Recover any MonitoringRun rows left RUNNING/CANCELLING after a backend restart.

        Preserves already-completed table results, marks pending/in-progress tables as NOT_RUN,
        releases the run lock, and never marks interrupted runs as COMPLETED or No New Data.
        """
        import json as _json

        now = now_utc()
        interrupted_runs = session.scalars(
            select(MonitoringRun).where(MonitoringRun.status.in_(["RUNNING", "CANCELLING"]))
        ).all()
        recovered = 0
        for m_run in interrupted_runs:
            if m_run.results_summary_json:
                try:
                    items = _json.loads(m_run.results_summary_json)
                    if isinstance(items, list):
                        for item in items:
                            if isinstance(item, dict) and item.get("status") in ("PENDING", "RUNNING", "CHECKING"):
                                item["status"] = "NOT_RUN"
                                item["display_status"] = "NOT RUN"
                                item["summary"] = "Interrupted by backend restart before completion."
                                item["error_message"] = "Interrupted by backend restart before completion."
                        m_run.results_summary_json = _json.dumps(items)
                except (ValueError, TypeError):
                    pass

            m_run.status = "CANCELLED" if getattr(m_run, "cancel_requested", False) else "FAILED"
            m_run.completed_at = now
            m_run.error_message = (
                "Monitoring run was cancelled before backend restart."
                if m_run.status == "CANCELLED"
                else "Monitoring run was interrupted by backend restart."
            )
            if m_run.started_at:
                start_norm = normalize_to_utc(m_run.started_at)
                m_run.duration_seconds = round((now - start_norm).total_seconds(), 2)
            recovered += 1

        state = SchedulerStatusService.get_or_create_state(session)
        if state.current_run_status in ("RUNNING", "CHECKING", "CANCELLING") or state.run_lock_owner:
            state.current_run_status = "IDLE"
            state.run_lock_owner = None
            state.run_lock_acquired_at = None
            state.active_checks_count = 0
            state.active_table_numbers = None
            state.current_table_id = None
            state.current_table_number = None
            state.current_table_name = None
            state.current_source = None
            state.current_endpoint = None

        session.commit()
        if recovered:
            logger.warning("Recovered %d interrupted monitoring run(s) on backend startup.", recovered)
        return recovered

    HEARTBEAT_TIMEOUT_SECONDS: int = 90

    @staticmethod
    def is_scheduler_live(session: Session, timeout_seconds: int = 90) -> bool:
        """Determine if a backend scheduler/worker process is currently active and reporting fresh heartbeats."""
        state = session.get(SchedulerState, 1)
        if not state or not state.is_scheduler_running or not state.last_heartbeat_at:
            return False
        hb_utc = normalize_to_utc(state.last_heartbeat_at)
        elapsed = (now_utc() - hb_utc).total_seconds()
        return elapsed <= timeout_seconds

    @staticmethod
    def get_status_summary(session: Session) -> Dict[str, Any]:
        """Return comprehensive on-demand monitoring status dictionary."""
        state = SchedulerStatusService.get_or_create_state(session)

        # Determine true live execution state from active run state
        is_live_run = state.current_run_status in ("RUNNING", "CHECKING")
        status_label = "RUNNING" if is_live_run else "ON_DEMAND"
        if state.last_error and not is_live_run:
            status_label = "ERROR"

        live_run_status = state.current_run_status if is_live_run else "IDLE"
        live_table_number = state.current_table_number if is_live_run else None
        live_table_name = state.current_table_name if is_live_run else None
        live_source = state.current_source if is_live_run else None
        live_endpoint = state.current_endpoint if is_live_run else None

        total_active_tables = state.tables_total
        if total_active_tables == 0:
            total_active_tables = session.scalar(select(func.count(HBSTable.id)).where(HBSTable.active.is_(True))) or 0

        live_checked = state.tables_checked if is_live_run else 0
        live_pending = max(0, total_active_tables - live_checked) if is_live_run else 0

        # Latest completed / historical run stats
        latest_run_stmt = select(MonitoringRun).order_by(desc(MonitoringRun.started_at)).limit(1)
        latest_run = session.scalar(latest_run_stmt)

        last_start_ist = (
            normalize_to_utc(state.last_run_started_at).astimezone(IST).strftime("%d-%b-%Y %H:%M:%S IST")
            if state.last_run_started_at else "Never"
        )
        last_comp_ist = (
            normalize_to_utc(state.last_run_completed_at).astimezone(IST).strftime("%d-%b-%Y %H:%M:%S IST")
            if state.last_run_completed_at else "Never"
        )
        last_run_time_str = last_comp_ist if last_comp_ist != "Never" else last_start_ist

        # Find last table checked
        last_tbl = session.scalar(
            select(HBSTable).where(HBSTable.last_checked_at.is_not(None)).order_by(desc(HBSTable.last_checked_at)).limit(1)
        )
        last_tbl_str = "None"
        if last_tbl and last_tbl.last_checked_at:
            last_checked_ist = normalize_to_utc(last_tbl.last_checked_at).astimezone(IST).strftime("%d-%b-%Y %H:%M:%S IST")
            last_tbl_str = f"Table {last_tbl.table_number} — {last_tbl.table_name} ({last_checked_ist})"

        active_count = getattr(state, "active_checks_count", 0) if is_live_run else 0
        active_numbers = getattr(state, "active_table_numbers", None) if is_live_run else None

        return {
            "scheduler_status": status_label,
            "is_scheduler_running": False,
            "is_live_run": is_live_run,
            "current_run_status": live_run_status,
            "current_run_id": (state.current_run_id or "—") if is_live_run else "—",
            "current_table_id": state.current_table_id if is_live_run else None,
            "current_table_number": live_table_number or "—",
            "current_table_name": live_table_name or "—",
            "current_source": live_source or "—",
            "current_endpoint": live_endpoint or "—",
            "active_checks_count": active_count,
            "active_table_numbers": active_numbers or ("—" if not is_live_run else (live_table_number or "—")),
            "tables_total": total_active_tables,
            "tables_scheduled_today": 0,
            "tables_due": total_active_tables,
            "queue_pending_count": state.tables_due if is_live_run else 0,
            "tables_checked": live_checked,
            "tables_pending": live_pending,
            "tables_updated": state.tables_updated if is_live_run else 0,
            "tables_no_new_data": state.tables_no_new_data if is_live_run else 0,
            "tables_unavailable": state.tables_unavailable if is_live_run else 0,
            "tables_failed": state.tables_failed if is_live_run else 0,
            "emails_sent": state.emails_sent if is_live_run else 0,
            "emails_failed": state.emails_failed if is_live_run else 0,
            "scheduler_enabled": False,
            "schedule_frequency": "ON_DEMAND",
            "schedule_mode": "ON_DEMAND",
            "schedule_time": "On-Demand",
            "schedule_timezone": settings.scheduler_timezone,
            "monitoring_window": "24/7 On-Demand (No Restrictions)",
            "window_start": "00:00",
            "window_end": "23:59",
            "jitter": "None",
            "jitter_minutes": 0,
            "min_source_interval": f"{settings.scheduler_min_source_interval_seconds} seconds",
            "min_source_interval_seconds": settings.scheduler_min_source_interval_seconds,
            "max_concurrency": settings.scheduler_max_concurrent_requests,
            "max_concurrent_requests_per_source": settings.scheduler_max_concurrent_requests_per_source,
            "last_run_started_at": last_start_ist,
            "last_run_completed_at": last_comp_ist,
            "last_run_time": last_run_time_str,
            "next_run_at": "On-Demand",
            "last_table_checked_str": last_tbl_str,
            "next_table_str": "On-Demand",
            "last_error": state.last_error,
            # Last completed run summary
            "latest_run_id": latest_run.run_id if latest_run else None,
            "latest_run_status": latest_run.status if latest_run else "IDLE",
            "latest_run_duration": latest_run.duration_seconds if latest_run else None,
            "last_run_tables_checked": latest_run.tables_checked if latest_run else 0,
            "last_run_tables_updated": latest_run.tables_updated if latest_run else 0,
            "last_run_tables_no_new_data": latest_run.tables_no_new_data if latest_run else 0,
            "last_run_tables_unavailable": latest_run.tables_unavailable if latest_run else 0,
            "last_run_tables_failed": latest_run.tables_failed if latest_run else 0,
            "last_run_emails_sent": latest_run.emails_sent if latest_run else 0,
            "last_run_emails_failed": latest_run.emails_failed if latest_run else 0,
        }
