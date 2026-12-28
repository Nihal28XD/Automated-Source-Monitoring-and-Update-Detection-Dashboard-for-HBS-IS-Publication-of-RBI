"""Background monitoring job manager with cooperative cancellation and lock safety."""

from __future__ import annotations

import json
import logging
import threading
from typing import Any, Callable, Dict, List, Optional, Tuple, Union

from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import false as sql_false

from database.database import get_session
from database.models import HBSTable, MonitoringRun, Source
from services.scheduler_status_service import SchedulerStatusService
from utils.helpers import normalize_to_utc, now_utc

logger = logging.getLogger(__name__)


class MonitoringJobConflictError(RuntimeError):
    """Raised when a monitoring run is already active."""


class MonitoringJobManager:
    """Singleton manager for background monitoring runs and cooperative cancellation."""

    _lock = threading.Lock()
    _cancel_events: Dict[str, threading.Event] = {}
    _table_cancel_events: Dict[str, threading.Event] = {}
    _queue_locks: Dict[str, threading.RLock] = {}
    _active_threads: Dict[str, threading.Thread] = {}
    _run_telemetry: Dict[str, Dict[str, Any]] = {}

    @classmethod
    def update_telemetry(
        cls,
        run_id: Optional[str],
        *,
        table_id: Optional[int] = None,
        table_number: Optional[str] = None,
        stage: Optional[str] = None,
        operation: Optional[str] = None,
        retry_count: Optional[int] = None,
        waiting: Optional[bool] = None,
    ) -> None:
        if not run_id:
            return
        now = now_utc()
        with cls._lock:
            tel = cls._run_telemetry.setdefault(run_id, {})
            if table_id is not None:
                tel["table_id"] = table_id
            if table_number is not None:
                tel["table_number"] = table_number
            if stage is not None and stage != tel.get("stage"):
                tel["stage"] = stage
                tel["stage_started_at"] = now
            if operation is not None:
                tel["operation"] = operation
            if retry_count is not None:
                tel["retry_count"] = retry_count
            if waiting is not None:
                tel["waiting"] = waiting
            tel["last_progress_at"] = now

    @classmethod
    def inspect_and_reconcile_run(
        cls,
        db: Session,
        run_id: str,
        *,
        stale_heartbeat_seconds: int = 90,
    ) -> Optional[MonitoringRun]:
        """Inspect active run health via live thread + heartbeat; mark STALLED or FAILED if stuck/dead."""
        m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
        if m_run is None:
            return None
        if m_run.status not in ("RUNNING", "WAITING", "STALLED", "CANCELLING"):
            return m_run

        now = now_utc()
        ref_dt = (
            normalize_to_utc(m_run.last_heartbeat_at)
            or normalize_to_utc(m_run.last_progress_at)
            or normalize_to_utc(m_run.updated_at)
            or normalize_to_utc(m_run.started_at)
            or now
        )
        age_sec = max(0.0, (now - ref_dt).total_seconds())
        alive = cls.is_run_thread_alive(run_id)

        if not alive and age_sec >= 15.0:
            # Worker thread died or backend restarted -> finalize run cleanly and release lock
            diag_msg = (
                f"Worker thread stopped unexpectedly during stage "
                f"'{m_run.current_stage or 'UNKNOWN'}' on Table {m_run.current_table_number or 'N/A'} "
                f"after {int(age_sec)}s without heartbeat."
            )
            m_run.status = "CANCELLED" if m_run.cancel_requested else "FAILED"
            m_run.completed_at = now
            m_run.stalled_reason = diag_msg
            if not m_run.error_message and not m_run.cancel_requested:
                m_run.error_message = diag_msg
            if m_run.results_summary_json:
                try:
                    entries = json.loads(m_run.results_summary_json)
                    if isinstance(entries, list):
                        for ent in entries:
                            if isinstance(ent, dict):
                                if ent.get("status") == "PROCESSING":
                                    ent["status"] = "CANCELLED" if m_run.cancel_requested else "FAILED"
                                    ent["display_status"] = "CANCELLED" if m_run.cancel_requested else "FAILED"
                                    ent["error_message"] = diag_msg
                                    ent["completed_at"] = now.isoformat()
                                elif ent.get("status") == "PENDING":
                                    ent["status"] = "NOT_RUN"
                                    ent["display_status"] = "NOT RUN"
                                    ent["summary"] = "Stopped due to interrupted/stalled run."
                        m_run.results_summary_json = json.dumps(entries)
                except Exception:
                    pass
            m_run.updated_at = now
            db.commit()
            SchedulerStatusService.release_run_lock(db)
            return m_run

        if alive and age_sec > stale_heartbeat_seconds and m_run.status in ("RUNNING", "WAITING"):
            m_run.status = "STALLED"
            m_run.stalled_reason = (
                f"No heartbeat for {int(age_sec)}s during stage '{m_run.current_stage or 'UNKNOWN'}' "
                f"({m_run.current_operation or 'external wait'}) on Table {m_run.current_table_number or 'N/A'}."
            )
            m_run.updated_at = now
            db.commit()

        return m_run

    @classmethod
    def get_queue_lock(cls, run_id: str) -> threading.RLock:
        with cls._lock:
            ql = cls._queue_locks.get(run_id)
            if ql is None:
                ql = threading.RLock()
                cls._queue_locks[run_id] = ql
            return ql

    @classmethod
    def get_table_cancel_event(cls, run_id: str) -> threading.Event:
        with cls._lock:
            ev = cls._table_cancel_events.get(run_id)
            if ev is None:
                ev = threading.Event()
                cls._table_cancel_events[run_id] = ev
            return ev

    @classmethod
    def clear_table_cancel_event(cls, run_id: str) -> None:
        with cls._lock:
            ev = cls._table_cancel_events.get(run_id)
            if ev is not None:
                ev.clear()

    # Ordered pipeline progress weights for adaptive ETA estimation
    _STAGE_PROGRESS_MAP: Dict[str, float] = {
        "NOT_STARTED": 0.0,
        "TABLE_STARTED": 0.05,
        "INITIAL_DISCOVERY": 0.15,
        "SOURCE_ACCESS": 0.20,
        "STATIC_HTML_DISCOVERY": 0.30,
        "API_DISCOVERY": 0.35,
        "HEADLESS_BROWSER": 0.45,
        "BROWSER_DISCOVERY": 0.50,
        "INTERACTIVE_BROWSER": 0.55,
        "DETAIL_PAGE_INSPECTION": 0.60,
        "DOCUMENT_LINK_FOUND": 0.68,
        "DOCUMENT_ACQUISITION": 0.72,
        "DOWNLOAD": 0.75,
        "ARTIFACT_VALIDATION": 0.85,
        "VALIDATION": 0.85,
        "HASH_GENERATION": 0.92,
        "COMPARISON": 0.96,
        "PERSISTENCE": 0.98,
        "COMPLETED": 1.0,
    }

    @classmethod
    def estimate_stage_progress(cls, stage_name: Optional[str]) -> float:
        """Return an approximate progress fraction [0.0, 1.0] for an active stage."""
        st = (stage_name or "").strip().upper()
        if not st:
            return 0.05
        if st in cls._STAGE_PROGRESS_MAP:
            return cls._STAGE_PROGRESS_MAP[st]
        for key, pct in cls._STAGE_PROGRESS_MAP.items():
            if key in st or st in key:
                return pct
        return 0.30

    @classmethod
    def estimate_remaining_seconds(
        cls,
        *,
        stage_name: Optional[str],
        elapsed_seconds: float,
        stage_timings_history: Optional[List[Dict[str, Any]]] = None,
        queue_stage: str = "FIRST_PASS",
    ) -> Optional[float]:
        """Adaptively estimate remaining processing time from stage, history, and progress.

        Returns None when progress is insufficient to compute a reliable estimate.
        Never imposes a fixed 2-minute countdown in FINAL_PASS.
        """
        progress = cls.estimate_stage_progress(stage_name)
        hist = stage_timings_history or []
        prior_elapsed = sum(float(h.get("elapsed_seconds") or 0.0) for h in hist if isinstance(h, dict))
        total_elapsed = max(0.0, float(elapsed_seconds)) + max(0.0, prior_elapsed)

        if progress <= 0.05:
            return None
        if progress >= 0.98:
            return 1.0
        if total_elapsed >= 1.0:
            projected_total = total_elapsed / progress
            remaining = max(1.0, projected_total - total_elapsed)
            return round(remaining, 1)
        return None

    @classmethod
    def build_pending_entry(cls, tbl: HBSTable, src: Source) -> Dict[str, Any]:
        return {
            "table_id": tbl.id,
            "table_number": tbl.table_number,
            "table_name": tbl.table_name,
            "organization": getattr(tbl, "organization", None) or getattr(src, "organization", None) or "",
            "status": "PENDING",
            "display_status": "NOT STARTED",
            "queue_stage": "FIRST_PASS",
            "attempt_number": 0,
            "stage_timings_history": [],
            "visited_pages": [],
            "candidate_evidence": [],
            "deferral_reason": None,
            "current_stage": "NOT_STARTED",
            "last_successful_operation": None,
            "last_progress_at": None,
            "started_at": None,
            "completed_at": None,
            "elapsed_seconds": None,
            "estimated_remaining_seconds": None,
            "progress_percent": 0,
            "safety_ceiling_seconds": None,
            "stall_timeout_seconds": None,
            "is_stalled": False,
            "stalled_reason": None,
            "stage_timings_ms": None,
            "failure_category": None,
            "change_detected": False,
            "summary": "Waiting to be processed.",
            "notification_sent": False,
            "error_message": None,
            "selected_publication": getattr(tbl, "publication_target", None) or tbl.table_name,
            "reporting_period": getattr(tbl, "reporting_period", None),
            "source_upload_date": getattr(tbl, "uploaded_date", None),
            "previous_checked_at": (
                normalize_to_utc(tbl.last_checked_at).isoformat()
                if getattr(tbl, "last_checked_at", None)
                else None
            ),
            "current_checked_at": None,
        }

    @classmethod
    def get_cancel_event(cls, run_id: str) -> Optional[threading.Event]:
        with cls._lock:
            return cls._cancel_events.get(run_id)

    @classmethod
    def is_run_thread_alive(cls, run_id: Optional[str]) -> bool:
        if not run_id:
            return False
        with cls._lock:
            th = cls._active_threads.get(run_id)
            return bool(th and th.is_alive())

    @classmethod
    def reconcile_stale_lock(cls, db: Session) -> Optional[str]:
        """Verify whether a lock represents a genuinely active run or a stale/interrupted run.

        Returns the active run_id if a real job is currently running; otherwise safely
        reconciles stale/interrupted state and returns None.
        """
        from database.models import SchedulerState

        state = SchedulerStatusService.get_or_create_state(db)
        active_run_id = state.current_run_id

        # 1. Check live in-process background thread
        if active_run_id and cls.is_run_thread_alive(active_run_id):
            return active_run_id

        # 2. Check if any MonitoringRun is RUNNING in DB with a live thread
        running_row = db.scalar(
            select(MonitoringRun)
            .where(MonitoringRun.status.in_(["RUNNING", "CANCELLING"]))
            .order_by(MonitoringRun.started_at.desc())
            .limit(1)
        )
        if running_row and cls.is_run_thread_alive(running_row.run_id):
            return running_row.run_id

        # 3. Check if an external process holds a fresh lock (< 90s since lock acquired or run updated)
        if state.run_lock_owner and state.run_lock_acquired_at and state.current_run_status in ("RUNNING", "CHECKING"):
            now = now_utc()
            ref_dt = (
                normalize_to_utc(running_row.updated_at)
                if running_row and running_row.updated_at
                else normalize_to_utc(state.run_lock_acquired_at)
            )
            if ref_dt and (now - ref_dt).total_seconds() < 90:
                if running_row:
                    return running_row.run_id

        # 4. Otherwise, lock/run state is stale or interrupted -> reconcile safely
        if running_row or state.run_lock_owner or state.current_run_status in ("RUNNING", "CHECKING", "CANCELLING"):
            logger.warning(
                "Reconciling stale monitoring lock/state (lock_owner=%s, current_run_id=%s).",
                state.run_lock_owner,
                active_run_id,
            )
            SchedulerStatusService.recover_interrupted_runs(db)

        return None

    @classmethod
    def start_background_run(
        cls,
        db: Session,
        *,
        force_all: bool = False,
        table_ids: Optional[List[Union[int, str]]] = None,
        schedule_type: str = "MANUAL_SELECTIVE",
        service_factory: Optional[Callable[[Session], Any]] = None,
    ) -> Dict[str, Any]:
        """Acquire run lock, persist initial RUNNING record, spawn background thread, and return immediately."""
        with cls._lock:
            locked = SchedulerStatusService.acquire_run_lock(db)
            if not locked:
                raise MonitoringJobConflictError(
                    "A monitoring run is already in progress. Please wait for it to finish or cancel it first."
                )

            try:
                now_dt = now_utc()
                statement = (
                    select(HBSTable, Source)
                    .join(Source, HBSTable.source_id == Source.id)
                    .order_by(HBSTable.table_number.asc())
                )
                is_selective = table_ids is not None
                if is_selective:
                    int_ids: list[int] = []
                    str_numbers: list[str] = []
                    for tid in (table_ids or []):
                        if isinstance(tid, int):
                            int_ids.append(tid)
                        elif isinstance(tid, str):
                            cleaned = tid.strip()
                            str_numbers.append(cleaned)
                            if cleaned.isdigit():
                                int_ids.append(int(cleaned))
                    conds = []
                    if int_ids:
                        conds.append(HBSTable.id.in_(int_ids))
                    if str_numbers:
                        conds.append(HBSTable.table_number.in_(str_numbers))
                    statement = statement.where(or_(*conds)) if conds else statement.where(sql_false())
                else:
                    statement = statement.where(HBSTable.active.is_(True), Source.active.is_(True))

                items = db.execute(statement).all()
                due_items = list(items)

                m_run = SchedulerStatusService.start_monitoring_run(
                    session=db,
                    schedule_type=schedule_type,
                    tables_total=len(items),
                    tables_due=len(due_items),
                )
                run_id = m_run.run_id
                m_run.last_heartbeat_at = now_dt
                m_run.last_progress_at = now_dt
                m_run.current_stage = "RUN_STARTED"
                m_run.current_operation = "Initializing monitoring queue"
                m_run.stage_started_at = now_dt

                pending_entries = [cls.build_pending_entry(tbl, src) for tbl, src in due_items]
                m_run.results_summary_json = json.dumps(pending_entries)
                db.commit()

                cancel_event = threading.Event()
                cls._cancel_events[run_id] = cancel_event
                cls._table_cancel_events[run_id] = threading.Event()
                cls._queue_locks[run_id] = threading.RLock()
            except Exception:
                SchedulerStatusService.release_run_lock(db)
                raise

        def _heartbeat_loop(stop_ev: threading.Event) -> None:
            while not stop_ev.wait(5.0):
                try:
                    with cls._lock:
                        tel = dict(cls._run_telemetry.get(run_id) or {})
                    with get_session() as hb_db:
                        m_hb = hb_db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
                        if m_hb is None or m_hb.status in ("COMPLETED", "FAILED", "CANCELLED"):
                            break
                        now_hb = now_utc()
                        m_hb.last_heartbeat_at = now_hb
                        if tel.get("last_progress_at"):
                            m_hb.last_progress_at = tel["last_progress_at"]
                        if tel.get("table_id") is not None:
                            m_hb.current_table_id = tel["table_id"]
                        if tel.get("table_number") is not None:
                            m_hb.current_table_number = tel["table_number"]
                        if tel.get("stage") is not None:
                            m_hb.current_stage = tel["stage"]
                        if tel.get("operation") is not None:
                            m_hb.current_operation = tel["operation"]
                        if tel.get("stage_started_at") is not None:
                            m_hb.stage_started_at = tel["stage_started_at"]
                        if tel.get("retry_count") is not None:
                            m_hb.retry_count = int(tel["retry_count"])
                        if m_hb.status not in ("CANCELLING", "CANCELLED", "COMPLETED", "FAILED"):
                            m_hb.status = "WAITING" if tel.get("waiting") else "RUNNING"
                        m_hb.updated_at = now_hb
                        hb_db.commit()
                except Exception:
                    pass

        def _worker() -> None:
            from utils.cancellation import set_current_cancel_event

            prev_ev = set_current_cancel_event(cancel_event)
            hb_stop = threading.Event()
            hb_thread = threading.Thread(
                target=_heartbeat_loop, args=(hb_stop,), name=f"monitor-hb-{run_id}", daemon=True
            )
            hb_thread.start()
            try:
                with get_session() as bg_db:
                    if service_factory is not None:
                        svc = service_factory(bg_db)
                    else:
                        from application import initialize_services
                        svc = initialize_services(bg_db)

                    try:
                        svc.run(
                            force_all=force_all,
                            table_ids=table_ids,
                            schedule_type=schedule_type,
                            run_id=run_id,
                            bypass_lock=True,
                            cancel_event=cancel_event,
                        )
                    except Exception as run_exc:
                        logger.exception("Background monitoring run %s failed: %s", run_id, run_exc)
                        try:
                            bg_db.rollback()
                        except Exception:
                            pass
                        SchedulerStatusService.complete_monitoring_run(
                            session=bg_db,
                            run_id=run_id,
                            status="CANCELLED" if cancel_event.is_set() else "FAILED",
                            error_message=None if cancel_event.is_set() else f"Monitoring run encountered an error: {run_exc}",
                        )
                    finally:
                        try:
                            m_check = bg_db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
                            if m_check is not None and m_check.status in ("RUNNING", "WAITING", "STALLED", "CANCELLING"):
                                SchedulerStatusService.complete_monitoring_run(
                                    session=bg_db,
                                    run_id=run_id,
                                    status="CANCELLED" if (cancel_event.is_set() or m_check.cancel_requested) else "FAILED",
                                )
                        except Exception:
                            pass
                        SchedulerStatusService.release_run_lock(bg_db)
            except Exception as outer_exc:
                logger.exception("Background worker outer error for run %s: %s", run_id, outer_exc)
            finally:
                hb_stop.set()
                hb_thread.join(timeout=2.0)
                set_current_cancel_event(prev_ev)
                with cls._lock:
                    cls._cancel_events.pop(run_id, None)
                    cls._table_cancel_events.pop(run_id, None)
                    cls._queue_locks.pop(run_id, None)
                    cls._active_threads.pop(run_id, None)
                    cls._run_telemetry.pop(run_id, None)

        thread = threading.Thread(target=_worker, name=f"monitor-run-{run_id}", daemon=True)
        with cls._lock:
            cls._active_threads[run_id] = thread
        thread.start()

        return {
            "evaluated_count": 0,
            "message": f"Monitoring run {run_id} started in background for {len(due_items)} table(s).",
            "timestamp": now_utc().isoformat(),
            "run_id": run_id,
            "status": "RUNNING",
            "started_at": normalize_to_utc(m_run.started_at).isoformat() if m_run.started_at else now_utc().isoformat(),
            "completed_at": None,
            "duration_seconds": None,
            "total_configured_tables": len(due_items),
            "successfully_checked_tables": 0,
            "new_data_detected_count": 0,
            "no_new_data_count": 0,
            "failed_checks_count": 0,
            "not_run_count": len(due_items),
            "remaining_count": len(due_items),
            "current_table_number": due_items[0][0].table_number if due_items else None,
            "current_table_name": due_items[0][0].table_name if due_items else None,
            "current_organization": (
                getattr(due_items[0][0], "organization", None) or getattr(due_items[0][1], "organization", None)
                if due_items else None
            ),
            "current_stage": "RUN_STARTED",
            "notification_delivery_status": "NOT_REQUIRED",
            "selected_count": len(due_items),
            "successful_count": 0,
            "changed_count": 0,
            "failed_count": 0,
            "cancel_requested": False,
            "results": pending_entries,
        }

    @classmethod
    def request_cancellation(cls, db: Session, run_id: str) -> Optional[Dict[str, Any]]:
        """Idempotently request cooperative cancellation of an active monitoring run."""
        m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
        if m_run is None:
            return None

        if m_run.status in ("COMPLETED", "FAILED", "CANCELLED"):
            return {
                "run_id": m_run.run_id,
                "status": m_run.status,
                "cancel_requested": bool(m_run.cancel_requested),
                "message": f"Monitoring run {m_run.run_id} is already {m_run.status}.",
            }

        m_run.cancel_requested = True
        if m_run.status == "RUNNING":
            m_run.status = "CANCELLING"
        state = SchedulerStatusService.get_or_create_state(db)
        if state.current_run_id == run_id and state.current_run_status in ("RUNNING", "CHECKING"):
            state.current_run_status = "CANCELLING"
        db.commit()

        ev = cls.get_cancel_event(run_id)
        if ev is not None:
            ev.set()

        return {
            "run_id": m_run.run_id,
            "status": m_run.status,
            "cancel_requested": True,
            "message": "Cancellation requested. Stopping active check and skipping remaining tables.",
        }

    @classmethod
    def _resolve_tables(cls, db: Session, table_ids: List[Union[int, str]]) -> List[Tuple[HBSTable, Source]]:
        int_ids: List[int] = []
        str_numbers: List[str] = []
        for tid in (table_ids or []):
            if isinstance(tid, int):
                int_ids.append(tid)
            elif isinstance(tid, str):
                cleaned = tid.strip()
                if cleaned:
                    str_numbers.append(cleaned)
                    if cleaned.isdigit():
                        int_ids.append(int(cleaned))
        conds = []
        if int_ids:
            conds.append(HBSTable.id.in_(int_ids))
        if str_numbers:
            conds.append(HBSTable.table_number.in_(str_numbers))
        if not conds:
            return []
        stmt = (
            select(HBSTable, Source)
            .join(Source, HBSTable.source_id == Source.id)
            .where(or_(*conds))
            .order_by(HBSTable.table_number.asc())
        )
        return list(db.execute(stmt).all())

    @classmethod
    def pop_next_pending_table(cls, db: Session, run_id: str) -> Optional[Tuple[HBSTable, Source]]:
        """Thread-safely pop the next PENDING table from MonitoringRun.results_summary_json."""
        qlock = cls.get_queue_lock(run_id)
        with qlock:
            m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id).execution_options(populate_existing=True))
            if m_run is None or not m_run.results_summary_json:
                return None
            try:
                entries = json.loads(m_run.results_summary_json)
            except Exception:
                return None
            if not isinstance(entries, list):
                return None

            # Guard: never allow two workers to process the same table simultaneously
            active_processing_ids = {
                e.get("table_id")
                for e in entries
                if isinstance(e, dict) and e.get("status") == "PROCESSING" and e.get("table_id") is not None
            }

            next_idx = None
            # Stage 1: Normal first-pass pending tables (every table gets its 60s first attempt first)
            for idx, item in enumerate(entries):
                if (
                    isinstance(item, dict)
                    and item.get("status") == "PENDING"
                    and item.get("table_id") not in active_processing_ids
                ):
                    next_idx = idx
                    break
            # Stage 2: Final deferred-table processing directly (no separate 2-minute retry stage)
            if next_idx is None:
                for idx, item in enumerate(entries):
                    if (
                        isinstance(item, dict)
                        and item.get("status") == "DEFERRED"
                        and item.get("table_id") not in active_processing_ids
                    ):
                        next_idx = idx
                        break
            if next_idx is None:
                return None

            target_entry = entries[next_idx]
            target_tid = target_entry.get("table_id")
            target_tnum = target_entry.get("table_number")
            row = None
            if target_tid is not None:
                row = db.execute(
                    select(HBSTable, Source)
                    .join(Source, HBSTable.source_id == Source.id)
                    .where(HBSTable.id == int(target_tid))
                ).first()
            if row is None and target_tnum:
                row = db.execute(
                    select(HBSTable, Source)
                    .join(Source, HBSTable.source_id == Source.id)
                    .where(HBSTable.table_number == str(target_tnum))
                ).first()
            if row is None:
                entries[next_idx]["status"] = "FAILED"
                entries[next_idx]["display_status"] = "FAILED"
                entries[next_idx]["error_message"] = "Table configuration no longer exists."
                m_run.results_summary_json = json.dumps(entries)
                db.commit()
                return cls.pop_next_pending_table(db, run_id)

            from datetime import timedelta
            from config.settings import settings
            raw_prev_stage = str(target_entry.get("queue_stage") or "").upper()
            was_deferred = target_entry.get("status") == "DEFERRED" or raw_prev_stage == "FINAL_PASS"
            next_q_stage = "FINAL_PASS" if was_deferred else "FIRST_PASS"
            prev_attempt = int(target_entry.get("attempt_number") or 0)
            next_attempt = max(1, prev_attempt + 1)

            _first_pass_sec = int(
                getattr(
                    settings,
                    "table_first_pass_timeout_seconds",
                    getattr(settings, "table_execution_timeout_seconds", 60),
                )
            )
            _safety_ceiling_sec = int(getattr(settings, "table_final_pass_max_timeout_seconds", 600))
            _stall_sec = int(getattr(settings, "table_final_pass_stall_seconds", 90))

            if target_entry.get("original_position") is None:
                entries[next_idx]["original_position"] = next_idx
            entries[next_idx]["status"] = "PROCESSING"
            entries[next_idx]["display_status"] = "PROCESSING"
            entries[next_idx]["queue_stage"] = next_q_stage
            entries[next_idx]["attempt_number"] = next_attempt
            entries[next_idx]["current_stage"] = "TABLE_STARTED"
            entries[next_idx]["cancellation_requested"] = False
            entries[next_idx]["is_stalled"] = False
            entries[next_idx]["stalled_reason"] = None
            _st_now = now_utc()
            entries[next_idx]["task_id"] = f"{run_id}:{target_entry.get('table_id')}"
            entries[next_idx]["started_at"] = _st_now.isoformat()
            entries[next_idx]["last_progress_at"] = _st_now.isoformat()
            if next_q_stage == "FIRST_PASS":
                entries[next_idx]["timeout_seconds"] = _first_pass_sec
                entries[next_idx]["deadline_at"] = (_st_now + timedelta(seconds=_first_pass_sec)).isoformat()
                entries[next_idx]["safety_ceiling_seconds"] = _first_pass_sec
                entries[next_idx]["stall_timeout_seconds"] = None
                entries[next_idx]["estimated_remaining_seconds"] = float(_first_pass_sec)
            else:
                # Stage 2 (FINAL_PASS): no fixed 2-minute timer; adaptive ETA + configurable safety ceiling + stall detection
                entries[next_idx]["timeout_seconds"] = None
                entries[next_idx]["deadline_at"] = None
                entries[next_idx]["safety_ceiling_seconds"] = _safety_ceiling_sec
                entries[next_idx]["stall_timeout_seconds"] = _stall_sec
                entries[next_idx]["estimated_remaining_seconds"] = cls.estimate_remaining_seconds(
                    stage_name=target_entry.get("last_discovery_stage") or target_entry.get("current_stage"),
                    elapsed_seconds=0.0,
                    stage_timings_history=target_entry.get("stage_timings_history"),
                    queue_stage="FINAL_PASS",
                )
            entries[next_idx]["progress_percent"] = int(
                round(cls.estimate_stage_progress(target_entry.get("last_discovery_stage") or "TABLE_STARTED") * 100)
            )
            m_run.results_summary_json = json.dumps(entries)
            if m_run.status == "STALLED":
                m_run.status = "RUNNING"
                m_run.stalled_reason = None
            m_run.updated_at = now_utc()
            db.commit()
            return (row[0], row[1])

    @classmethod
    def add_tables_to_run(cls, db: Session, run_id: str, table_ids: List[Union[int, str]]) -> Dict[str, Any]:
        """Transactionally append unique tables to an active monitoring run queue."""
        qlock = cls.get_queue_lock(run_id)
        with qlock:
            m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id).execution_options(populate_existing=True))
            if m_run is None:
                raise ValueError(f"Monitoring run {run_id} not found.")
            if m_run.status != "RUNNING" or m_run.cancel_requested:
                raise RuntimeError(f"Cannot add tables when monitoring run is {m_run.status}.")

            try:
                entries = json.loads(m_run.results_summary_json) if m_run.results_summary_json else []
            except Exception:
                entries = []
            if not isinstance(entries, list):
                entries = []

            existing_ids = {int(e["table_id"]) for e in entries if isinstance(e, dict) and e.get("table_id") is not None}
            existing_nums = {str(e["table_number"]).strip() for e in entries if isinstance(e, dict) and e.get("table_number")}

            resolved = cls._resolve_tables(db, table_ids)
            added = 0
            already_present = 0
            for tbl, src in resolved:
                if tbl.id in existing_ids or str(tbl.table_number).strip() in existing_nums:
                    already_present += 1
                    continue
                entries.append(cls.build_pending_entry(tbl, src))
                existing_ids.add(tbl.id)
                existing_nums.add(str(tbl.table_number).strip())
                added += 1

            if added > 0:
                m_run.results_summary_json = json.dumps(entries)
                m_run.tables_total = len(entries)
                m_run.updated_at = now_utc()
                db.commit()

            msg = f"Added {added} table(s) to active queue."
            if already_present > 0:
                msg += f" {already_present} already in queue or completed."
            return {
                "run_id": run_id,
                "added_count": added,
                "already_present_count": already_present,
                "message": msg,
            }

    @classmethod
    def remove_tables_from_run(cls, db: Session, run_id: str, table_ids: List[Union[int, str]]) -> Dict[str, Any]:
        """Transactionally remove PENDING tables from an active monitoring run queue."""
        qlock = cls.get_queue_lock(run_id)
        with qlock:
            m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id).execution_options(populate_existing=True))
            if m_run is None:
                raise ValueError(f"Monitoring run {run_id} not found.")
            if m_run.status in ("COMPLETED", "FAILED", "CANCELLED"):
                raise RuntimeError(f"Cannot modify queue when monitoring run is {m_run.status}.")

            try:
                entries = json.loads(m_run.results_summary_json) if m_run.results_summary_json else []
            except Exception:
                entries = []
            if not isinstance(entries, list):
                entries = []

            target_int_ids = {int(t) for t in table_ids if isinstance(t, int) or (isinstance(t, str) and t.strip().isdigit())}
            target_strs = {str(t).strip() for t in table_ids if str(t).strip()}

            new_entries: List[Dict[str, Any]] = []
            removed = 0
            skipped_non_pending = 0
            for e in entries:
                if not isinstance(e, dict):
                    continue
                tid = e.get("table_id")
                tnum = str(e.get("table_number") or "").strip()
                matches = (tid is not None and int(tid) in target_int_ids) or (tnum in target_strs)
                if matches:
                    if e.get("status") == "PENDING":
                        removed += 1
                        continue
                    skipped_non_pending += 1
                new_entries.append(e)

            if removed > 0:
                m_run.results_summary_json = json.dumps(new_entries)
                m_run.tables_total = len(new_entries)
                m_run.updated_at = now_utc()
                db.commit()

            msg = f"Removed {removed} pending table(s) from queue."
            if skipped_non_pending > 0:
                msg += f" {skipped_non_pending} non-pending table(s) were preserved."
            return {
                "run_id": run_id,
                "removed_count": removed,
                "skipped_count": skipped_non_pending,
                "message": msg,
            }

    @classmethod
    def cancel_current_table(cls, db: Session, run_id: str, table_id: Optional[Union[int, str]] = None) -> Dict[str, Any]:
        """Cooperatively cancel/skip only the currently running table without cancelling the whole run."""
        qlock = cls.get_queue_lock(run_id)
        with qlock:
            m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id).execution_options(populate_existing=True))
            if m_run is None:
                raise ValueError(f"Monitoring run {run_id} not found.")
            if m_run.status not in ("RUNNING", "WAITING", "STALLED"):
                raise RuntimeError(f"Cannot cancel current table when run status is {m_run.status}.")

            try:
                entries = json.loads(m_run.results_summary_json) if m_run.results_summary_json else []
            except Exception:
                entries = []

            active_entry = None
            for e in entries:
                if isinstance(e, dict) and e.get("status") == "PROCESSING":
                    active_entry = e
                    break

            if active_entry is None:
                return {
                    "run_id": run_id,
                    "skipped_count": 0,
                    "message": "No table is currently processing.",
                }

            if table_id is not None:
                matches = (
                    (active_entry.get("table_id") is not None and str(active_entry.get("table_id")) == str(table_id).strip())
                    or str(active_entry.get("table_number") or "").strip() == str(table_id).strip()
                )
                if not matches:
                    return {
                        "run_id": run_id,
                        "skipped_count": 0,
                        "message": f"Table {table_id} is not the currently processing table.",
                    }

            if active_entry.get("cancellation_requested"):
                return {
                    "run_id": run_id,
                    "skipped_count": 0,
                    "message": f"Cancellation already requested for Table {active_entry.get('table_number')}.",
                }

            active_entry["current_stage"] = "CANCELLATION_REQUESTED"
            active_entry["cancellation_requested"] = True
            active_entry["cancellation_reason"] = "USER_SKIPPED"
            active_entry["summary"] = "Skip requested by user (USER_SKIPPED)..."
            active_entry["last_progress_at"] = now_utc().isoformat()
            m_run.results_summary_json = json.dumps(entries)
            m_run.updated_at = now_utc()
            db.commit()

            tev = cls.get_table_cancel_event(run_id)
            tev.set()
            try:
                from services.interactive_browser_service import InteractiveBrowserManager
                InteractiveBrowserManager.get_instance().close_sessions_for_table(
                    table_id=active_entry.get("table_id"),
                    table_number=active_entry.get("table_number"),
                    execution_id=run_id,
                    reason="USER_SKIPPED",
                )
            except Exception:
                pass
            return {
                "run_id": run_id,
                "skipped_count": 1,
                "message": f"Skip requested for Table {active_entry.get('table_number')} (USER_SKIPPED).",
            }
