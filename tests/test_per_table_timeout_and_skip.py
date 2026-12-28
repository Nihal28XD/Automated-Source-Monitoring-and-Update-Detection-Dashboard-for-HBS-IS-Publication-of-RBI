"""Tests for the simplified two-stage monitoring queue (FIRST_PASS -> FINAL_PASS),
adaptive ETA, stall detection, live Skip API, duplicate-worker prevention, and baseline safety.
"""

from __future__ import annotations

import json
import threading
import time
from datetime import timedelta
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringRun,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.comparison_service import ComparisonResult, MonitoringStatus
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)
from services.monitor_service import MonitorResult, MonitorService
from services.monitoring_job_manager import MonitoringJobManager
from utils.helpers import now_utc


@pytest.fixture()
def in_memory_db():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
        future=True,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)
    sess = SessionLocal()
    try:
        yield sess, SessionLocal
    finally:
        sess.close()
        engine.dispose()


def _seed_tables(sess, count=2):
    src = Source(
        source_name="RBI",
        organization="RBI",
        source_url="https://www.rbi.org.in",
        publication_name="RBI Test",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    sess.add(src)
    sess.flush()
    tables = []
    for i in range(count):
        num = f"{16 + i:03d}"
        t = HBSTable(
            table_number=num,
            table_name=f"Test Table {num}",
            organization="RBI",
            website_url="https://www.rbi.org.in",
            monitoring_endpoint_url="https://www.rbi.org.in",
            publication_title=f"Report {num}",
            publication_type=PublicationType.AUTO,
            frequency=UpdateFrequency.DAILY,
            access_method=AccessMethod.AUTO,
            source_id=src.id,
            current_hash=f"baseline_hash_{num}",
            active=True,
        )
        tables.append(t)
    sess.add_all(tables)
    sess.commit()
    return src, tables


def _create_run(sess, run_id, tables, src):
    entries = [MonitoringJobManager.build_pending_entry(t, src) for t in tables]
    m_run = MonitoringRun(
        run_id=run_id,
        started_at=now_utc(),
        schedule_type="MANUAL",
        status="RUNNING",
        tables_total=len(tables),
        results_summary_json=json.dumps(entries),
        last_heartbeat_at=now_utc(),
        last_progress_at=now_utc(),
    )
    sess.add(m_run)
    sess.commit()
    MonitoringJobManager._cancel_events[run_id] = threading.Event()
    MonitoringJobManager._table_cancel_events[run_id] = threading.Event()
    MonitoringJobManager._queue_locks[run_id] = threading.RLock()
    return m_run


def _ok_result(tbl, source):
    return MonitorResult(
        source=source,
        monitoring_history=None,
        comparison_result=ComparisonResult(
            status=MonitoringStatus.NO_CHANGE,
            changed_fields=[],
            old_values={},
            new_values={},
            summary="No change",
            timestamp=now_utc(),
        ),
        notification_sent=False,
        table_id=tbl.id,
        table_number=tbl.table_number,
        table_name=tbl.table_name,
    )


def test_1_table_within_first_pass_finishes_normally(in_memory_db):
    sess, _ = in_memory_db
    src, [t1, t2] = _seed_tables(sess, 2)
    run_id = "run-fast-first-pass"
    _create_run(sess, run_id, [t1, t2], src)

    svc = MonitorService(session=sess)
    svc.stage_timeouts = {"FIRST_PASS": 2.0, "FINAL_PASS": 5.0}
    svc.monitor_hbs_table = lambda tbl, source, **kw: _ok_result(tbl, source)

    with patch("services.monitor_service.SchedulerStatusService.complete_monitoring_run"), patch(
        "services.monitor_service.SchedulerStatusService.update_table_checking"
    ), patch("services.monitor_service.SchedulerStatusService.record_table_result"):
        svc.run(table_ids=[t1.id, t2.id], run_id=run_id, bypass_lock=True)

    m_run = sess.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    by_num = {e["table_number"]: e for e in json.loads(m_run.results_summary_json)}
    assert by_num["016"]["attempt_number"] == 1
    assert by_num["016"]["queue_stage"] == "COMPLETED"
    assert by_num["017"]["attempt_number"] == 1
    assert by_num["017"]["queue_stage"] == "COMPLETED"


def test_2_3_4_two_stage_deferral_goes_directly_to_final_pass_after_all_first_passes(in_memory_db):
    sess, _ = in_memory_db
    src, [t16, t17, t18] = _seed_tables(sess, 3)
    run_id = "run-two-stage"
    _create_run(sess, run_id, [t16, t17, t18], src)

    svc = MonitorService(session=sess)
    svc.stage_timeouts = {"FIRST_PASS": 0.3, "FINAL_PASS": 3.0}
    svc.final_pass_stall_seconds = 5.0
    exec_log = []
    deferred_seen_on_final = {}

    def fake_monitor(tbl, source, **kwargs):
        exec_log.append(tbl.table_number)
        if tbl.table_number == "016" and exec_log.count("016") == 1:
            svc._emit_stage(tbl.id, "STATIC_HTML_DISCOVERY")
            time.sleep(0.8)  # Exceeds FIRST_PASS (0.3s) -> deferred straight to FINAL_PASS
        elif tbl.table_number == "016":
            # Verify reusable discovery context is preserved (no browser objects)
            deferred_seen_on_final["ctx"] = svc._active_deferred_context
        return _ok_result(tbl, source)

    svc.monitor_hbs_table = fake_monitor
    with patch("services.monitor_service.SchedulerStatusService.complete_monitoring_run"), patch(
        "services.monitor_service.SchedulerStatusService.update_table_checking"
    ), patch("services.monitor_service.SchedulerStatusService.record_table_result"):
        svc.run(table_ids=[t16.id, t17.id, t18.id], run_id=run_id, bypass_lock=True)

    # All FIRST_PASS tables (016, 017, 018) run before deferred 016 enters FINAL_PASS directly
    assert exec_log == ["016", "017", "018", "016"]
    assert deferred_seen_on_final["ctx"] is not None
    assert deferred_seen_on_final["ctx"]["queue_stage"] == "FINAL_PASS"
    assert deferred_seen_on_final["ctx"]["last_discovery_stage"] == "STATIC_HTML_DISCOVERY"
    assert len(deferred_seen_on_final["ctx"]["stage_timings_history"]) == 1
    assert deferred_seen_on_final["ctx"]["stage_timings_history"][0]["queue_stage"] == "FIRST_PASS"

    m_run = sess.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    by_num = {e["table_number"]: e for e in json.loads(m_run.results_summary_json)}
    assert by_num["016"]["attempt_number"] == 2
    assert by_num["016"]["queue_stage"] == "COMPLETED"
    assert by_num["017"]["attempt_number"] == 1
    assert by_num["018"]["attempt_number"] == 1


def test_5_no_120s_retry_timer_in_final_pass(in_memory_db):
    sess, _ = in_memory_db
    src, [t1] = _seed_tables(sess, 1)
    run_id = "run-no-120s"
    m_run = _create_run(sess, run_id, [t1], src)
    entries = json.loads(m_run.results_summary_json)
    entries[0]["status"] = "DEFERRED"
    entries[0]["queue_stage"] = "FINAL_PASS"
    entries[0]["attempt_number"] = 1
    entries[0]["last_discovery_stage"] = "DETAIL_PAGE_INSPECTION"
    entries[0]["stage_timings_history"] = [
        {"attempt": 1, "queue_stage": "FIRST_PASS", "elapsed_seconds": 60.0, "last_stage": "DETAIL_PAGE_INSPECTION", "outcome": "DEFERRED"}
    ]
    m_run.results_summary_json = json.dumps(entries)
    sess.commit()

    popped = MonitoringJobManager.pop_next_pending_table(sess, run_id)
    assert popped is not None
    sess.refresh(m_run)
    active = json.loads(m_run.results_summary_json)[0]
    assert active["queue_stage"] == "FINAL_PASS"
    assert active["timeout_seconds"] is None
    assert active["deadline_at"] is None
    assert active["safety_ceiling_seconds"] == 600
    assert active["estimated_remaining_seconds"] is not None
    assert active["estimated_remaining_seconds"] > 0


def test_6_adaptive_eta_and_final_pass_continues_past_two_minutes_with_progress():
    # ETA adapts based on actual stage & prior elapsed time without capping at 120s
    eta = MonitoringJobManager.estimate_remaining_seconds(
        stage_name="HEADLESS_BROWSER",
        elapsed_seconds=90.0,
        stage_timings_history=[{"elapsed_seconds": 60.0}],
        queue_stage="FINAL_PASS",
    )
    assert eta is not None and eta > 120.0

    # API keeps FINAL_PASS adaptive (timeout_seconds=None, remaining_seconds=None) past 120s
    from config.settings import settings
    assert settings.table_final_pass_max_timeout_seconds > 120
    assert not hasattr(settings, "table_stage2_timeout_seconds")


def test_7_and_8_stalled_final_pass_detected_and_skippable_without_cancelling_run(in_memory_db):
    sess, SessionLocal = in_memory_db
    src, [t1, t2] = _seed_tables(sess, 2)
    run_id = "run-stall-skip"
    m_run = _create_run(sess, run_id, [t1, t2], src)
    entries = json.loads(m_run.results_summary_json)
    # Put t1 directly into DEFERRED FINAL_PASS, and t2 as DEFERRED FINAL_PASS behind it
    for e in entries:
        e["status"] = "DEFERRED"
        e["queue_stage"] = "FINAL_PASS"
        e["attempt_number"] = 1
    m_run.results_summary_json = json.dumps(entries)
    sess.commit()

    svc = MonitorService(session=sess)
    svc.final_pass_max_timeout_seconds = 10.0
    svc.final_pass_stall_seconds = 0.35
    stall_observed = threading.Event()

    def fake_monitor(tbl, source, **kwargs):
        if tbl.table_number == "016":
            from utils.cancellation import cancellable_sleep
            cancellable_sleep(8.0, stage="stalled operation")
        return _ok_result(tbl, source)

    svc.monitor_hbs_table = fake_monitor

    def watch_and_skip():
        for _ in range(40):
            time.sleep(0.1)
            with SessionLocal() as check_db:
                r = check_db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
                if r and r.status == "STALLED":
                    stall_observed.set()
                    res = MonitoringJobManager.cancel_current_table(check_db, run_id, table_id=t1.id)
                    assert res["skipped_count"] == 1
                    return

    w_thread = threading.Thread(target=watch_and_skip, daemon=True)
    w_thread.start()

    with patch("services.monitor_service.SchedulerStatusService.complete_monitoring_run"), patch(
        "services.monitor_service.SchedulerStatusService.update_table_checking"
    ), patch("services.monitor_service.SchedulerStatusService.record_table_result"):
        svc.run(table_ids=[t1.id, t2.id], run_id=run_id, bypass_lock=True)

    w_thread.join(timeout=3.0)
    assert stall_observed.is_set(), "Expected stalled FINAL_PASS operation to be detected"
    sess.refresh(m_run)
    by_num = {e["table_number"]: e for e in json.loads(m_run.results_summary_json)}
    assert by_num["016"]["status"] == "SKIPPED"
    assert by_num["016"]["cancellation_reason"] == "USER_SKIPPED"
    assert by_num["017"]["status"] in ("NO_CHANGE", "NO_NEW_DATA")
    # Baseline preserved after skip
    assert sess.get(HBSTable, t1.id).current_hash == "baseline_hash_016"


def test_9_no_duplicate_workers_on_same_table(in_memory_db):
    sess, _ = in_memory_db
    src, [t1] = _seed_tables(sess, 1)
    run_id = "run-no-dup"
    _create_run(sess, run_id, [t1], src)

    first = MonitoringJobManager.pop_next_pending_table(sess, run_id)
    second = MonitoringJobManager.pop_next_pending_table(sess, run_id)
    assert first is not None and first[0].id == t1.id
    assert second is None


def test_10_safety_ceiling_preserves_baseline_and_continues_queue(in_memory_db):
    sess, _ = in_memory_db
    src, [t1, t2] = _seed_tables(sess, 2)
    run_id = "run-ceiling"
    _create_run(sess, run_id, [t1, t2], src)

    svc = MonitorService(session=sess)
    svc.stage_timeouts = {"FIRST_PASS": 0.25, "FINAL_PASS": 0.35}
    svc.final_pass_stall_seconds = 5.0

    def fake_monitor(tbl, source, **kwargs):
        if tbl.table_number == "016":
            time.sleep(2.0)  # Exceeds both FIRST_PASS (0.25s) and FINAL_PASS ceiling (0.35s)
        return _ok_result(tbl, source)

    svc.monitor_hbs_table = fake_monitor
    with patch("services.monitor_service.SchedulerStatusService.complete_monitoring_run"), patch(
        "services.monitor_service.SchedulerStatusService.update_table_checking"
    ), patch("services.monitor_service.SchedulerStatusService.record_table_result"):
        svc.run(table_ids=[t1.id, t2.id], run_id=run_id, bypass_lock=True)

    m_run = sess.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    by_num = {e["table_number"]: e for e in json.loads(m_run.results_summary_json)}
    assert by_num["016"]["status"] == "TIMED_OUT"
    assert by_num["016"]["failure_category"] == "SAFETY_CEILING_EXCEEDED"
    assert len(by_num["016"]["stage_timings_history"]) == 2
    assert by_num["017"]["status"] in ("NO_CHANGE", "NO_NEW_DATA")
    assert sess.get(HBSTable, t1.id).current_hash == "baseline_hash_016"


def test_close_sessions_for_table_isolates_other_active_tables():
    mgr = InteractiveBrowserManager()
    s1 = InteractiveBrowserSession(
        session_id="s-016",
        initial_url="https://example.com",
        target_publication="HDI",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        table_id=16,
        table_number="016",
        execution_id="run-1",
    )
    s2 = InteractiveBrowserSession(
        session_id="s-017",
        initial_url="https://example.com",
        target_publication="Next",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        table_id=17,
        table_number="017",
        execution_id="run-1",
    )
    mgr._sessions = {"s-016": s1, "s-017": s2}

    with patch.object(mgr, "close_session", return_value=True) as mock_close:
        closed = mgr.close_sessions_for_table(table_id=16, execution_id="run-1", reason="USER_SKIPPED")

    assert closed == 1
    mock_close.assert_called_once_with("s-016", reason="USER_SKIPPED")


def test_table_status_api_first_and_final_pass(in_memory_db):
    sess, _ = in_memory_db
    src, [t1, t2] = _seed_tables(sess, 2)
    run_id = "run-api-two-stage"
    m_run = _create_run(sess, run_id, [t1, t2], src)
    entries = json.loads(m_run.results_summary_json)
    entries[0]["status"] = "PROCESSING"
    entries[0]["queue_stage"] = "FIRST_PASS"
    entries[0]["started_at"] = (now_utc() - timedelta(seconds=48)).isoformat()
    entries[0]["timeout_seconds"] = 60

    entries[1]["status"] = "PROCESSING"
    entries[1]["queue_stage"] = "FINAL_PASS"
    entries[1]["started_at"] = (now_utc() - timedelta(seconds=150)).isoformat()
    entries[1]["timeout_seconds"] = None
    entries[1]["safety_ceiling_seconds"] = 600
    entries[1]["last_discovery_stage"] = "DOCUMENT_ACQUISITION"
    m_run.results_summary_json = json.dumps(entries)
    sess.commit()

    def override_get_db():
        yield sess

    app.dependency_overrides[get_db] = override_get_db
    try:
        client = TestClient(app)
        resp1 = client.get(f"/api/monitoring/runs/{run_id}/tables/{t1.id}/status")
        assert resp1.status_code == 200
        d1 = resp1.json()
        assert d1["queue_stage"] == "FIRST_PASS"
        assert d1["timeout_seconds"] == 60
        assert 5 <= d1["remaining_seconds"] <= 15

        resp2 = client.get(f"/api/monitoring/runs/{run_id}/tables/{t2.id}/status")
        assert resp2.status_code == 200
        d2 = resp2.json()
        assert d2["queue_stage"] == "FINAL_PASS"
        assert d2["timeout_seconds"] is None
        assert d2["remaining_seconds"] is None
        assert d2["estimated_remaining_seconds"] is not None
        assert d2["elapsed_seconds"] >= 145

        wrong = client.get(f"/api/monitoring/runs/{run_id}/tables/99999/status")
        assert wrong.status_code == 404
    finally:
        app.dependency_overrides.clear()
