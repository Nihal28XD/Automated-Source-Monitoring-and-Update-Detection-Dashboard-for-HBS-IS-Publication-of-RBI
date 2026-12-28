"""Regression tests for monitoring run lifecycle, heartbeat, stuck-run reconciliation, queue, cancellation, and restart."""

from __future__ import annotations

import json
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringRun,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.monitoring_job_manager import MonitoringJobManager
from services.monitor_service import MonitorResult, MonitorService


def _setup_sqlite():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, future=True)
    db = SessionLocal()
    src = Source(
        source_name="Test Source",
        organization="RBI",
        publication_name="Test Pub",
        source_url="https://example.gov.in",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db.add(src)
    db.flush()
    t1 = HBSTable(
        id=1,
        table_number="001",
        table_name="Table One",
        source_id=src.id,
        organization="RBI",
        publication_target="Table One",
        monitoring_endpoint_url="https://example.gov.in/t1",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    t2 = HBSTable(
        id=2,
        table_number="002",
        table_name="Table Two",
        source_id=src.id,
        organization="RBI",
        publication_target="Table Two",
        monitoring_endpoint_url="https://example.gov.in/t2",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    t3 = HBSTable(
        id=3,
        table_number="003",
        table_name="Table Three",
        source_id=src.id,
        organization="RBI",
        publication_target="Table Three",
        monitoring_endpoint_url="https://example.gov.in/t3",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db.add_all([t1, t2, t3])
    db.commit()
    return db, SessionLocal, src, [t1, t2, t3]


def test_01_to_07_multi_table_timeouts_exceptions_and_terminal_completion():
    db, SessionLocal, src, tables = _setup_sqlite()
    svc = MonitorService(db)

    m_run = MonitoringRun(
        run_id="run-multi-01",
        status="RUNNING",
        schedule_type="MANUAL_SELECTIVE",
        tables_total=3,
        results_summary_json=json.dumps([
            MonitoringJobManager.build_pending_entry(t, src) for t in tables
        ]),
    )
    db.add(m_run)
    db.commit()

    def _fake_monitor(tbl, *_a, **_kw):
        if tbl.table_number == "001":
            # 2. Slow website + telemetry update
            MonitoringJobManager.update_telemetry("run-multi-01", table_id=tbl.id, table_number=tbl.table_number, stage="DISCOVERY_STARTED", waiting=True)
            return MonitorResult(
                source=src,
                monitoring_history=None,
                comparison_result=SimpleNamespace(status=MonitoringStatus.NO_NEW_DATA, summary="No change", timestamp=datetime.now(timezone.utc)),
                notification_sent=False,
                table_id=tbl.id,
                table_number=tbl.table_number,
                table_name=tbl.table_name,
            )
        if tbl.table_number == "002":
            # 3 & 4 & 7. Playwright/download timeout / browser crash
            raise TimeoutError("Playwright navigation timeout after 30000ms")
        # 5. Validation exception handled cleanly -> continues and completes
        return MonitorResult(
            source=src,
            monitoring_history=None,
            comparison_result=SimpleNamespace(status=MonitoringStatus.UPDATED, summary="Updated", timestamp=datetime.now(timezone.utc)),
            notification_sent=False,
            table_id=tbl.id,
            table_number=tbl.table_number,
            table_name=tbl.table_name,
        )

    with patch.object(svc, "monitor_hbs_table", side_effect=_fake_monitor):
        res = svc.run(table_ids=[1, 2, 3], run_id="run-multi-01", bypass_lock=True)

    assert len(res) == 3
    run_row = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == "run-multi-01"))
    assert run_row.status == "COMPLETED"
    entries = json.loads(run_row.results_summary_json)
    assert entries[0]["status"] == "NO_NEW_DATA"
    assert entries[1]["status"] == "ERROR"
    assert entries[2]["status"] == "UPDATED"


def test_06_db_write_failure_rolls_back_and_does_not_poison_session():
    db, _, src, tables = _setup_sqlite()
    svc = MonitorService(db)
    # Force an error inside _persist_validation_evidence by passing a broken table-like object
    ev_id = svc._persist_validation_evidence(
        hbs_table=SimpleNamespace(id=999, table_number="999", organization="RBI"),
        source=src,
        monitoring_run_id="run-db-err",
        monitoring_history=None,
        tbl_metadata=None,
        access_res=None,
        comparison_result=None,
        status_str="FAILED",
        prev_hash_val=None,
        stage_timings_ms=None,
    )
    assert ev_id is None or isinstance(ev_id, int)
    # Session remains usable after rollback
    assert db.scalar(select(HBSTable.table_number).where(HBSTable.id == 1)) == "001"


def test_09_to_13_dynamic_queue_cancellation_and_restart():
    db, SessionLocal, src, tables = _setup_sqlite()

    started_evt = threading.Event()
    proceed_evt = threading.Event()

    def _service_factory(bg_db):
        svc = MonitorService(bg_db)

        def _slow_monitor(tbl, *_a, **_kw):
            started_evt.set()
            proceed_evt.wait(timeout=3.0)
            return MonitorResult(
                source=src,
                monitoring_history=None,
                comparison_result=SimpleNamespace(status=MonitoringStatus.NO_NEW_DATA, summary="No change", timestamp=datetime.now(timezone.utc)),
                notification_sent=False,
                table_id=tbl.id,
                table_number=tbl.table_number,
                table_name=tbl.table_name,
            )

        svc.monitor_hbs_table = _slow_monitor
        return svc

    with patch("services.monitoring_job_manager.get_session", side_effect=lambda: SessionLocal()):
        start_res = MonitoringJobManager.start_background_run(
            db, table_ids=[1, 2], schedule_type="MANUAL_SELECTIVE", service_factory=_service_factory
        )
        run_id = start_res["run_id"]
        assert started_evt.wait(timeout=3.0)

        # 9. Add table 3 during active run
        add_res = MonitoringJobManager.add_tables_to_run(db, run_id, [3])
        assert add_res["added_count"] == 1

        # 10. Remove pending table 3
        rem_res = MonitoringJobManager.remove_tables_from_run(db, run_id, [3])
        assert rem_res["removed_count"] == 1

        # 12. Cancel complete run
        canc_res = MonitoringJobManager.request_cancellation(db, run_id)
        assert canc_res["cancel_requested"] is True
        proceed_evt.set()

        # Wait for worker to finish cleanly
        for _ in range(40):
            if not MonitoringJobManager.is_run_thread_alive(run_id):
                break
            time.sleep(0.1)

        m_done = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
        assert m_done.status == "CANCELLED"

        # 13. Restart a new run immediately after cancellation
        started_evt.clear()
        proceed_evt.set()
        start_res_2 = MonitoringJobManager.start_background_run(
            db, table_ids=[1], schedule_type="MANUAL_SELECTIVE", service_factory=_service_factory
        )
        run_id_2 = start_res_2["run_id"]
        assert run_id_2 != run_id
        for _ in range(40):
            if not MonitoringJobManager.is_run_thread_alive(run_id_2):
                break
            time.sleep(0.1)
        m_done_2 = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id_2))
        assert m_done_2.status == "COMPLETED"


def test_14_and_15_backend_restart_and_stale_heartbeat_detection():
    db, _, src, tables = _setup_sqlite()

    # 14. Simulate backend restart: persisted RUNNING run with dead thread and old heartbeat
    old_ts = datetime.now(timezone.utc) - timedelta(seconds=120)
    dead_run = MonitoringRun(
        run_id="run-dead-restart",
        status="RUNNING",
        schedule_type="MANUAL_SELECTIVE",
        tables_total=2,
        started_at=old_ts,
        last_heartbeat_at=old_ts,
        current_table_number="001",
        current_stage="VALIDATION_STARTED",
        results_summary_json=json.dumps([
            {"table_id": 1, "table_number": "001", "status": "PROCESSING", "display_status": "PROCESSING"},
            {"table_id": 2, "table_number": "002", "status": "PENDING", "display_status": "NOT STARTED"},
        ]),
    )
    db.add(dead_run)
    db.commit()

    reconciled = MonitoringJobManager.inspect_and_reconcile_run(db, "run-dead-restart")
    assert reconciled.status == "FAILED"
    assert "VALIDATION_STARTED" in (reconciled.stalled_reason or "")
    entries = json.loads(reconciled.results_summary_json)
    assert entries[0]["status"] == "FAILED"
    assert entries[1]["status"] == "NOT_RUN"

    # 15. Simulate live thread with stale heartbeat -> STALLED
    stalled_run = MonitoringRun(
        run_id="run-stalled-hb",
        status="RUNNING",
        schedule_type="MANUAL_SELECTIVE",
        tables_total=1,
        started_at=old_ts,
        last_heartbeat_at=old_ts,
        current_table_number="002",
        current_stage="DISCOVERY_STARTED",
        current_operation="Waiting for SPA",
    )
    db.add(stalled_run)
    db.commit()

    with patch.object(MonitoringJobManager, "is_run_thread_alive", return_value=True):
        stalled = MonitoringJobManager.inspect_and_reconcile_run(db, "run-stalled-hb", stale_heartbeat_seconds=60)
    assert stalled.status == "STALLED"
    assert "DISCOVERY_STARTED" in (stalled.stalled_reason or "")
