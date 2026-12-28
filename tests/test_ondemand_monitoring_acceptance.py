"""Acceptance tests for 100% on-demand monitoring (scheduler & daytime restriction removed)."""

from __future__ import annotations

import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from backend.app import _app_lifespan, app
from database.models import (
    HBSTable,
    MonitoringRun,
    MonitoringStatus,
    PublicationType,
    SchedulerState,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.monitoring_job_manager import MonitoringJobManager
from services.notification_service import NotificationService
from services.scheduler_status_service import SchedulerStatusService


def _make_sample_tables(db: Session, count: int = 10, with_baseline: bool = False) -> list[HBSTable]:
    suffix = uuid.uuid4().hex[:6]
    src = Source(
        source_name=f"OnDemandSource_{suffix}",
        publication_name="RBI Bulletin",
        organization="Reserve Bank of India",
        source_url="https://www.rbi.org.in/",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db.add(src)
    db.flush()

    tables: list[HBSTable] = []
    valid_sha = "a" * 64
    for i in range(1, count + 1):
        tbl = HBSTable(
            table_number=f"OD_{suffix}_{i:02d}",
            table_name=f"On-Demand Test Table {i}",
            organization="Reserve Bank of India",
            website_url="https://www.rbi.org.in/",
            publication_title="RBI Bulletin",
            publication_name="RBI Bulletin",
            publication_type=PublicationType.HTML,
            frequency=UpdateFrequency.DAILY,
            active=True,
            source_id=src.id,
            current_hash=valid_sha if with_baseline else None,
            next_check_at=datetime(2026, 12, 13, 14, 0, tzinfo=timezone.utc),
        )
        db.add(tbl)
        tables.append(tbl)
    db.commit()
    for t in tables:
        db.refresh(t)
    return tables


def _make_stub_monitor_service(
    db: Session,
    *,
    fail_mode: bool = False,
    delay_seconds: float = 0.0,
) -> MonitorService:
    svc = MonitorService(
        session=db,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(spec=NotificationService),
    )

    def _stub_monitor_hbs_table(hbs_table, source=None, source_cache=None, force_check=False, defer_notification=False, monitoring_run_id=None, **kwargs):
        if delay_seconds > 0:
            time.sleep(delay_seconds)
        now = datetime.now(timezone.utc)
        hbs_table.next_check_at = None
        hbs_table.last_checked_at = now
        if source is not None:
            source.next_check_at = None
            source.last_checked_at = now
        if fail_mode:
            return MonitorResult(
                source=source or hbs_table.source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.SOURCE_UNAVAILABLE,
                    changed_fields=[],
                    old_values={},
                    new_values={},
                    summary="Simulated outage",
                    timestamp=now,
                ),
                notification_sent=False,
                error_message="Simulated website outage",
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
            )
        return MonitorResult(
            source=source or hbs_table.source,
            monitoring_history=None,
            comparison_result=ComparisonResult(
                status=MonitoringStatus.NO_NEW_DATA,
                changed_fields=[],
                old_values={},
                new_values={},
                summary="No change",
                timestamp=now,
            ),
            notification_sent=False,
            table_id=hbs_table.id,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
            hash_value="b" * 64,
        )

    svc.monitor_hbs_table = _stub_monitor_hbs_table  # type: ignore[method-assign]
    return svc


def test_1_and_2_monitoring_executes_immediately_at_10pm_and_midnight_without_deferral(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Tests 1, 2, 4, 5, 6: Running at 22:00 IST or 00:00 IST executes immediately with no DEFERRED or next_check_at."""
    tables = _make_sample_tables(db_session, count=2)
    ids = [t.id for t in tables]

    for hour_ist in (22, 0):
        # 22:00 IST = 16:30 UTC; 00:00 IST = 18:30 UTC
        utc_hour = 16 if hour_ist == 22 else 18
        fixed_utc = datetime(2026, 12, 12, utc_hour, 30, 0, tzinfo=timezone.utc)
        monkeypatch.setattr("services.monitor_service.now_utc", lambda dt=fixed_utc: dt)

        svc = _make_stub_monitor_service(db_session)
        results = svc.run(force_all=False, table_ids=ids, bypass_lock=True)
        assert len(results) == 2
        for res in results:
            st = res.comparison_result.status.value
            assert st != "DEFERRED"
            assert st == "NO_NEW_DATA"

        for t in tables:
            db_session.refresh(t)
            assert t.next_check_at is None


def test_3_select_10_tables_all_10_processed(db_session: Session) -> None:
    """Test 3: Selecting 10 tables processes all 10 without skipping or deferring."""
    tables = _make_sample_tables(db_session, count=10)
    ids = [t.id for t in tables]

    svc = _make_stub_monitor_service(db_session)
    results = svc.run(force_all=False, table_ids=ids, bypass_lock=True)
    assert len(results) == 10
    assert {r.table_id for r in results} == set(ids)


def test_7_and_8_background_job_and_cancellation(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests 7 & 8: Background job runs independently and supports cooperative cancellation."""
    from sqlalchemy.orm import sessionmaker

    SessionLocal = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr("services.monitoring_job_manager.get_session", lambda: SessionLocal())

    tables = _make_sample_tables(db_session, count=4)
    ids = [t.id for t in tables]

    res = MonitoringJobManager.start_background_run(
        db_session,
        force_all=False,
        table_ids=ids,
        schedule_type="MANUAL_SELECTIVE",
        service_factory=lambda bg_db: _make_stub_monitor_service(bg_db, delay_seconds=0.15),
    )
    run_id = res["run_id"]
    assert res["status"] == "RUNNING"
    assert res["selected_count"] == 4

    # Request cancellation mid-run
    time.sleep(0.05)
    cancel_res = MonitoringJobManager.request_cancellation(db_session, run_id)
    assert cancel_res is not None
    assert cancel_res["cancel_requested"] is True

    # Wait for background thread to finish cleanly
    deadline = time.time() + 10
    while MonitoringJobManager.is_run_thread_alive(run_id) and time.time() < deadline:
        time.sleep(0.05)

    db_session.commit()
    db_session.expire_all()
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    assert m_run.status == "CANCELLED"


def test_9_failed_table_retains_existing_sha256_baseline(db_session: Session) -> None:
    """Test 9: A failed table check retains its existing SHA-256 baseline."""
    tables = _make_sample_tables(db_session, count=1, with_baseline=True)
    tbl = tables[0]
    original_hash = tbl.current_hash
    assert original_hash == "a" * 64

    svc = _make_stub_monitor_service(db_session, fail_mode=True)
    results = svc.run(force_all=False, table_ids=[tbl.id], bypass_lock=True)
    assert len(results) == 1
    assert results[0].comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE

    db_session.refresh(tbl)
    assert tbl.current_hash == original_hash
    assert tbl.next_check_at is None


def test_12_and_13_no_scheduler_starts_on_backend_startup_or_restart(db_session: Session) -> None:
    """Tests 12 & 13: Backend startup/restart recovers stale locks and never starts an automatic scheduler."""
    with TestClient(app) as client:
        resp = client.get("/api/scheduler/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["scheduler_status"] == "ON_DEMAND"
        assert data["is_live_run"] is False

    state = SchedulerStatusService.get_or_create_state(db_session)
    assert state.scheduler_enabled is False
    assert state.is_scheduler_running is False
    assert state.next_run_at is None
