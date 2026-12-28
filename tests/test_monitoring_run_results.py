"""Tests for interactive monitoring run persistence, summary counts, redaction, email failure resilience, and duplicate-run prevention."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Generator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringRun,
    MonitoringStatus,
    PublicationType,
    SchedulerState,
    Source,
    UpdateFrequency,
)
from services.comparison_service import ComparisonResult
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestingSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    session = TestingSession()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)
        engine.dispose()


@pytest.fixture
def client(db_session: Session) -> Generator[TestClient, None, None]:
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as tc:
        yield tc
    app.dependency_overrides.clear()


def _seed_tables(db: Session) -> tuple[Source, list[HBSTable]]:
    src = Source(
        source_name="RBI DBIE",
        organization="Reserve Bank of India",
        publication_name="Handbook of Statistics",
        source_url="https://data.rbi.org.in",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db.add(src)
    db.flush()

    prev_dt = datetime.now(timezone.utc) - timedelta(days=1)
    t1 = HBSTable(
        table_number="001",
        table_name="Monetary Aggregates",
        source_id=src.id,
        organization="Reserve Bank of India",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        active=True,
        last_checked_at=prev_dt,
    )
    t2 = HBSTable(
        table_number="002",
        table_name="Reserve Money",
        source_id=src.id,
        organization="Reserve Bank of India",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        active=True,
        last_checked_at=prev_dt,
    )
    t3 = HBSTable(
        table_number="003",
        table_name="Liquidity Operations",
        source_id=src.id,
        organization="Reserve Bank of India",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.DAILY,
        active=True,
        last_checked_at=prev_dt,
    )
    db.add_all([t1, t2, t3])
    db.commit()
    return src, [t1, t2, t3]


def test_selective_run_persists_results_without_sha_and_sanitizes_errors(client: TestClient, db_session: Session):
    src, tables = _seed_tables(db_session)
    t1, t2, t3 = tables

    def fake_monitor_hbs_table(self, hbs_table, source, **kwargs):
        now_dt = datetime.now(timezone.utc)
        hbs_table.last_checked_at = now_dt
        if hbs_table.table_number == "001":
            return MonitorResult(
                source=source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.UPDATED,
                    changed_fields=["hash"],
                    old_values={},
                    new_values={},
                    summary="Data changed",
                    timestamp=now_dt,
                ),
                notification_sent=False,
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
                latest_publication_title="Monetary Aggregates Dec 2026",
                reporting_period="Dec 2026",
                hash_value="a" * 64,
            )
        if hbs_table.table_number == "002":
            return MonitorResult(
                source=source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.NO_NEW_DATA,
                    changed_fields=[],
                    old_values={},
                    new_values={},
                    summary="No change",
                    timestamp=now_dt,
                ),
                notification_sent=False,
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
                latest_publication_title="Reserve Money Bulletin",
                hash_value="b" * 64,
            )
        return MonitorResult(
            source=source,
            monitoring_history=None,
            comparison_result=ComparisonResult(
                status=MonitoringStatus.ERROR,
                changed_fields=[],
                old_values={},
                new_values={},
                summary="Error",
                timestamp=now_dt,
            ),
            notification_sent=False,
            error_message='Traceback (most recent call last):\nFile "D:\\secret\\app.py", line 10\nRuntimeError: Bearer ya29.secret_token_123 timed out',
            table_id=hbs_table.id,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
        )

    mock_notif = MagicMock(spec=NotificationService)
    # Simulate email dispatch raising an unexpected error — dashboard results must still succeed
    mock_notif.enqueue_consolidated_outbox.side_effect = RuntimeError("SMTP/Gmail network failure")

    svc = MonitorService(session=db_session, notification_service=mock_notif)
    with patch.object(MonitorService, "monitor_hbs_table", fake_monitor_hbs_table), patch(
        "application.initialize_services", return_value=svc
    ):
        resp = client.post(
            "/api/monitoring/run",
            json={"force_all": False, "table_ids": [t1.id, t2.id, t3.id], "background": False},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["selected_count"] == 3
    assert data["successfully_checked_tables"] == 2
    assert data["new_data_detected_count"] == 1
    assert data["no_new_data_count"] == 1
    assert data["failed_checks_count"] == 1
    assert data["notification_delivery_status"] == "FAILED"
    assert data["run_id"]
    assert data["started_at"]
    assert data["completed_at"]

    # Verify failed check reason is sanitized (no traceback, no file path, no token)
    # and classified as FAILED with distinguishable failure_category (never No New Data)
    failed_items = [r for r in data["results"] if r["table_number"] == "003"]
    assert len(failed_items) == 1
    assert failed_items[0]["display_status"] == "FAILED"
    assert failed_items[0]["failure_category"] == "SOURCE_UNAVAILABLE"
    assert "ya29.secret_token_123" not in (failed_items[0]["error_message"] or "")
    assert "Traceback" not in (failed_items[0]["error_message"] or "")

    unchanged_items = [r for r in data["results"] if r["table_number"] == "002"]
    assert unchanged_items[0]["display_status"] == "No New Data"
    changed_items = [r for r in data["results"] if r["table_number"] == "001"]
    assert changed_items[0]["display_status"] == "New Data Detected"

    # Verify MonitoringRun persisted without SHA-256 values
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == data["run_id"]))
    assert m_run is not None
    assert m_run.status == "COMPLETED"
    assert m_run.results_summary_json is not None
    persisted = json.loads(m_run.results_summary_json)
    assert len(persisted) == 3
    for entry in persisted:
        assert "sha256" not in entry
        assert "hash_value" not in entry

    # Simulate browser refresh: fetch runs list and run detail
    list_resp = client.get("/api/monitoring/runs")
    assert list_resp.status_code == 200
    runs_payload = list_resp.json()
    assert runs_payload["total"] >= 1
    assert runs_payload["items"][0]["run_id"] == data["run_id"]

    detail_resp = client.get(f"/api/monitoring/runs/{data['run_id']}")
    assert detail_resp.status_code == 200
    detail_payload = detail_resp.json()
    assert detail_payload["run_id"] == data["run_id"]
    assert detail_payload["new_data_detected_count"] == 1
    assert detail_payload["no_new_data_count"] == 1
    assert detail_payload["failed_checks_count"] == 1
    assert len(detail_payload["results"]) == 3


def test_duplicate_run_prevention_returns_409(client: TestClient, db_session: Session):
    from services.scheduler_status_service import SchedulerStatusService

    active_run = SchedulerStatusService.start_monitoring_run(
        db_session, schedule_type="MANUAL_SELECTIVE", tables_total=1, tables_due=1
    )
    SchedulerStatusService.acquire_run_lock(db_session, owner="pid_123_abc")
    db_session.commit()

    resp = client.post("/api/monitoring/run", json={"force_all": False, "table_ids": [1]})
    assert resp.status_code == 409
    detail = resp.json()["detail"]
    assert "already in progress" in detail["message"].lower()
    assert detail["active_run_id"] == active_run.run_id


def test_403_and_invalid_artifact_classified_as_failed_and_baseline_retained(client: TestClient, db_session: Session):
    src, tables = _seed_tables(db_session)
    t1, t2, t3 = tables
    t1.current_hash = "1" * 64
    db_session.commit()

    def fake_monitor(self, hbs_table, source, **kwargs):
        now_dt = datetime.now(timezone.utc)
        if hbs_table.table_number == "001":
            # 403 must be FAILED with ACCESS_RESTRICTED and retain previous hash
            return MonitorResult(
                source=source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.SOURCE_UNAVAILABLE,
                    changed_fields=[],
                    old_values={},
                    new_values={},
                    summary="Access denied (HTTP 403 Forbidden)",
                    timestamp=now_dt,
                ),
                notification_sent=False,
                error_message="SOURCE_UNAVAILABLE/ACCESS_DENIED: Access denied (HTTP 403 Forbidden)",
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
            )
        if hbs_table.table_number == "002":
            # INVALID_ARTIFACT even with error_message=None must still be FAILED, never No New Data
            return MonitorResult(
                source=source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.INVALID_ARTIFACT,
                    changed_fields=[],
                    old_values={},
                    new_values={},
                    summary="Invalid HTML page",
                    timestamp=now_dt,
                ),
                notification_sent=False,
                error_message=None,
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
            )
        # Table 003 still runs and succeeds despite Table 001 and 002 failing
        return MonitorResult(
            source=source,
            monitoring_history=None,
            comparison_result=ComparisonResult(
                status=MonitoringStatus.NO_NEW_DATA,
                changed_fields=[],
                old_values={},
                new_values={},
                summary="No change",
                timestamp=now_dt,
            ),
            notification_sent=False,
            table_id=hbs_table.id,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
        )

    svc = MonitorService(session=db_session, notification_service=MagicMock(spec=NotificationService))
    with patch.object(MonitorService, "monitor_hbs_table", fake_monitor), patch(
        "application.initialize_services", return_value=svc
    ):
        resp = client.post(
            "/api/monitoring/run",
            json={"force_all": False, "table_ids": [t1.id, t2.id, t3.id], "background": False},
        )

    assert resp.status_code == 200
    data = resp.json()
    assert data["failed_checks_count"] == 2
    assert data["no_new_data_count"] == 1
    by_num = {r["table_number"]: r for r in data["results"]}
    assert by_num["001"]["display_status"] == "FAILED"
    assert by_num["001"]["failure_category"] == "ACCESS_RESTRICTED"
    assert by_num["002"]["display_status"] == "FAILED"
    assert by_num["002"]["failure_category"] == "INVALID_ARTIFACT"
    assert by_num["003"]["display_status"] == "No New Data"
    # Baseline retained on failed table 001
    db_session.refresh(t1)
    assert t1.current_hash == "1" * 64


def test_503_and_timeout_classified_as_failed_and_survive_backend_restart(tmp_path):
    from pathlib import Path
    db_path = tmp_path / "persisted_restart.db"
    db_url = f"sqlite:///{db_path.as_posix()}"

    engine1 = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine1)
    Session1 = sessionmaker(bind=engine1, autoflush=False, autocommit=False)
    s1 = Session1()
    _, tables = _seed_tables(s1)
    t1, t2, _ = tables

    def fake_503_timeout(self, hbs_table, source, **kwargs):
        now_dt = datetime.now(timezone.utc)
        if hbs_table.table_number == "001":
            return MonitorResult(
                source=source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.SOURCE_UNAVAILABLE,
                    changed_fields=[],
                    old_values={},
                    new_values={},
                    summary="HTTP 503 Service Unavailable",
                    timestamp=now_dt,
                ),
                notification_sent=False,
                error_message="SOURCE_UNAVAILABLE: HTTP 503 Service Unavailable",
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
            )
        return MonitorResult(
            source=source,
            monitoring_history=None,
            comparison_result=ComparisonResult(
                status=MonitoringStatus.SOURCE_UNAVAILABLE,
                changed_fields=[],
                old_values={},
                new_values={},
                summary="ReadTimeout",
                timestamp=now_dt,
            ),
            notification_sent=False,
            error_message="HTTPSConnectionPool: Read timed out. (read timeout=30)",
            table_id=hbs_table.id,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
        )

    svc = MonitorService(session=s1, notification_service=MagicMock(spec=NotificationService))
    app.dependency_overrides[get_db] = lambda: s1
    try:
        with TestClient(app) as tc1, patch.object(MonitorService, "monitor_hbs_table", fake_503_timeout), patch(
            "application.initialize_services", return_value=svc
        ):
            resp = tc1.post(
                "/api/monitoring/run",
                json={"force_all": False, "table_ids": [t1.id, t2.id], "background": False},
            )
            assert resp.status_code == 200
            run_id = resp.json()["run_id"]
            by_num = {r["table_number"]: r for r in resp.json()["results"]}
            assert by_num["001"]["display_status"] == "FAILED"
            assert by_num["001"]["failure_category"] == "SOURCE_UNAVAILABLE"
            assert by_num["002"]["display_status"] == "FAILED"
            assert by_num["002"]["failure_category"] == "SOURCE_UNAVAILABLE"
    finally:
        app.dependency_overrides.clear()
        s1.close()
        engine1.dispose()

    # Simulate backend restart: fresh engine & session against same SQLite file
    engine2 = create_engine(db_url, connect_args={"check_same_thread": False})
    Session2 = sessionmaker(bind=engine2, autoflush=False, autocommit=False)
    s2 = Session2()
    app.dependency_overrides[get_db] = lambda: s2
    try:
        with TestClient(app) as tc2:
            detail_resp = tc2.get(f"/api/monitoring/runs/{run_id}")
            assert detail_resp.status_code == 200
            payload = detail_resp.json()
            assert payload["run_id"] == run_id
            assert payload["failed_checks_count"] == 2
            assert len(payload["results"]) == 2
            assert all(r["display_status"] == "FAILED" for r in payload["results"])
    finally:
        app.dependency_overrides.clear()
        s2.close()
        engine2.dispose()


def test_background_run_cancellation_preserves_completed_and_marks_not_run(tmp_path):
    import threading
    import time
    from services.monitoring_job_manager import MonitoringJobManager
    from services.scheduler_status_service import SchedulerStatusService

    db_path = tmp_path / "bg_cancel.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    s_init = TestSession()
    _, tables = _seed_tables(s_init)
    t1, t2, t3 = tables
    t2.current_hash = "2" * 64
    t3.current_hash = "3" * 64
    s_init.commit()

    first_started = threading.Event()
    allow_first_finish = threading.Event()
    mock_notif = MagicMock(spec=NotificationService)

    def fake_monitor(self, hbs_table, source, **kwargs):
        now_dt = datetime.now(timezone.utc)
        if hbs_table.table_number == "001":
            first_started.set()
            allow_first_finish.wait(timeout=5.0)
            return MonitorResult(
                source=source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.UPDATED,
                    changed_fields=["hash"],
                    old_values={},
                    new_values={},
                    summary="Data changed",
                    timestamp=now_dt,
                ),
                notification_sent=False,
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
            )
        raise AssertionError(f"Unprocessed table {hbs_table.table_number} should not have started after cancellation!")

    from contextlib import contextmanager

    @contextmanager
    def _bg_session_ctx():
        sess = TestSession()
        try:
            yield sess
        finally:
            sess.close()

    with patch("services.monitoring_job_manager.get_session", _bg_session_ctx), patch.object(
        MonitorService, "monitor_hbs_table", fake_monitor
    ):
        start_payload = MonitoringJobManager.start_background_run(
            s_init,
            force_all=False,
            table_ids=[t1.id, t2.id, t3.id],
            service_factory=lambda bg_db: MonitorService(session=bg_db, notification_service=mock_notif),
        )
        run_id = start_payload["run_id"]
        assert start_payload["status"] == "RUNNING"
        assert first_started.wait(timeout=5.0)

        # Request cancellation while Table 001 is still running
        cancel_res1 = MonitoringJobManager.request_cancellation(s_init, run_id)
        assert cancel_res1 is not None and cancel_res1["cancel_requested"] is True
        # Duplicate cancellation request is safe and idempotent
        cancel_res2 = MonitoringJobManager.request_cancellation(s_init, run_id)
        assert cancel_res2 is not None and cancel_res2["cancel_requested"] is True

        allow_first_finish.set()
        for _ in range(50):
            s_init.expire_all()
            m_run = s_init.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
            if m_run and m_run.status not in ("RUNNING", "CANCELLING"):
                break
            time.sleep(0.05)

        assert m_run is not None
        assert m_run.status == "CANCELLED"
        persisted = json.loads(m_run.results_summary_json)
        by_num = {r["table_number"]: r for r in persisted}
        assert by_num["001"]["display_status"] == "NEW DATA DETECTED"
        assert by_num["002"]["status"] == "NOT_RUN"
        assert by_num["002"]["display_status"] == "NOT RUN"
        assert by_num["003"]["status"] == "NOT_RUN"
        assert by_num["003"]["display_status"] == "NOT RUN"

        # Consolidated email must NOT be sent for cancelled run
        mock_notif.enqueue_consolidated_outbox.assert_not_called()

        # Baselines preserved for unprocessed/interrupted tables
        s_init.refresh(t2)
        s_init.refresh(t3)
        assert t2.current_hash == "2" * 64
        assert t3.current_hash == "3" * 64

        # Run lock is released
        st = SchedulerStatusService.get_or_create_state(s_init)
        assert st.run_lock_owner is None

    s_init.close()
    engine.dispose()


def test_backend_restart_recovery_marks_running_job_failed_and_pending_not_run(db_session: Session):
    from services.scheduler_status_service import SchedulerStatusService

    _, tables = _seed_tables(db_session)
    t1, t2, _ = tables
    t2.current_hash = "9" * 64

    m_run = SchedulerStatusService.start_monitoring_run(
        db_session, schedule_type="MANUAL_SELECTIVE", tables_total=2, tables_due=2
    )
    m_run.results_summary_json = json.dumps([
        {"table_id": t1.id, "table_number": "001", "table_name": t1.table_name, "status": "NO_NEW_DATA", "display_status": "No New Data"},
        {"table_id": t2.id, "table_number": "002", "table_name": t2.table_name, "status": "PENDING", "display_status": "PENDING"},
    ])
    SchedulerStatusService.acquire_run_lock(db_session, owner="old_pid_999")
    db_session.commit()

    recovered = SchedulerStatusService.recover_interrupted_runs(db_session)
    assert recovered == 1

    db_session.refresh(m_run)
    assert m_run.status == "FAILED"
    items = json.loads(m_run.results_summary_json)
    assert items[0]["display_status"] == "No New Data"
    assert items[1]["status"] == "NOT_RUN"
    assert items[1]["display_status"] == "NOT RUN"

    db_session.refresh(t2)
    assert t2.current_hash == "9" * 64
    st = SchedulerStatusService.get_or_create_state(db_session)
    assert st.run_lock_owner is None
    assert st.current_run_status == "IDLE"


def test_live_stage_progress_and_stale_lock_recovery_with_active_409(tmp_path):
    import threading
    import time
    from contextlib import contextmanager
    from services.monitoring_job_manager import MonitoringJobManager
    from services.scheduler_status_service import SchedulerStatusService

    db_path = tmp_path / "live_stage.db"
    db_url = f"sqlite:///{db_path.as_posix()}"
    engine = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    s_init = TestSession()
    _, tables = _seed_tables(s_init)
    t1, t2, _ = tables

    # Seed a genuinely stale lock from 2 hours ago (dead process) -> must auto-reconcile
    st_stale = SchedulerStatusService.get_or_create_state(s_init)
    st_stale.run_lock_owner = "dead_pid_99999"
    st_stale.run_lock_acquired_at = datetime.now(timezone.utc) - timedelta(hours=2)
    st_stale.current_run_status = "CHECKING"
    s_init.commit()

    assert MonitoringJobManager.reconcile_stale_lock(s_init) is None
    s_init.refresh(st_stale)
    assert st_stale.run_lock_owner is None

    t1_in_progress = threading.Event()
    allow_t1_finish = threading.Event()

    def fake_monitor(self, hbs_table, source, **kwargs):
        now_dt = datetime.now(timezone.utc)
        if hbs_table.table_number == "001":
            self._emit_stage(hbs_table.id, "DISCOVERY_STARTED")
            t1_in_progress.set()
            allow_t1_finish.wait(timeout=5.0)
            return MonitorResult(
                source=source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.UPDATED,
                    changed_fields=["hash"],
                    old_values={},
                    new_values={},
                    summary="Data changed",
                    timestamp=now_dt,
                ),
                notification_sent=False,
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
            )
        return MonitorResult(
            source=source,
            monitoring_history=None,
            comparison_result=ComparisonResult(
                status=MonitoringStatus.NO_NEW_DATA,
                changed_fields=[],
                old_values={},
                new_values={},
                summary="No change",
                timestamp=now_dt,
            ),
            notification_sent=False,
            table_id=hbs_table.id,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
        )

    @contextmanager
    def _bg_ctx():
        sess = TestSession()
        try:
            yield sess
        finally:
            sess.close()

    with patch("services.monitoring_job_manager.get_session", _bg_ctx), patch.object(
        MonitorService, "monitor_hbs_table", fake_monitor
    ):
        start_res = MonitoringJobManager.start_background_run(
            s_init,
            force_all=False,
            table_ids=[t1.id, t2.id],
            service_factory=lambda bg_db: MonitorService(
                session=bg_db, notification_service=MagicMock(spec=NotificationService)
            ),
        )
        run_id = start_res["run_id"]
        assert t1_in_progress.wait(timeout=5.0)

        # While Table 001 is executing, active lock must return run_id (not clear it)
        assert MonitoringJobManager.reconcile_stale_lock(s_init) == run_id

        app.dependency_overrides[get_db] = lambda: s_init
        try:
            with TestClient(app) as tc:
                # 409 returns active_run_id so UI can reopen it
                dup_resp = tc.post("/api/monitoring/run", json={"force_all": False, "table_ids": [t1.id]})
                assert dup_resp.status_code == 409
                assert dup_resp.json()["detail"]["active_run_id"] == run_id

                # Live progress endpoint shows Table 001 PROCESSING at DISCOVERY_STARTED and Table 002 NOT STARTED
                s_init.expire_all()
                prog_resp = tc.get(f"/api/monitoring/runs/{run_id}")
                assert prog_resp.status_code == 200
                prog = prog_resp.json()
                assert prog["status"] == "RUNNING"
                assert prog["current_table_number"] == "001"
                assert prog["current_stage"] == "DISCOVERY_STARTED"
                by_num = {r["table_number"]: r for r in prog["results"]}
                assert by_num["001"]["display_status"] == "PROCESSING"
                assert by_num["002"]["display_status"] == "NOT STARTED"
        finally:
            app.dependency_overrides.clear()

        allow_t1_finish.set()
        for _ in range(50):
            s_init.expire_all()
            m_run = s_init.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
            if m_run and m_run.status == "COMPLETED":
                break
            time.sleep(0.05)
        assert m_run is not None and m_run.status == "COMPLETED"
        assert m_run.tables_updated == 1
        assert m_run.tables_no_new_data == 1

    s_init.close()
    engine.dispose()
