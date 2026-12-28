"""Comprehensive acceptance tests for cooperative monitoring run cancellation."""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    HBSTable,
    MonitoringRun,
    MonitoringStatus,
    PublicationType,
    SchedulerState,
    Source,
    UpdateFrequency,
)
from scrapers.http_client import ProductionHTTPClient
from scrapers.playwright_scraper import PlaywrightScraper
from services.automated_strategy_runner import (
    AutomatedStrategyRunner,
    AutomatedStrategySpec,
    AutomatedStrategyOutcome,
)
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.monitoring_job_manager import MonitoringJobManager
from services.notification_service import NotificationService
from utils.cancellation import cancellable_sleep, check_cancelled, set_current_cancel_event
from utils.exceptions import MonitoringCancelledError


def _seed_tables(db: Session, count: int = 4, baseline: str | None = None) -> list[HBSTable]:
    suffix = uuid.uuid4().hex[:6]
    src = Source(
        source_name=f"CancelSrc_{suffix}",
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
    for i in range(1, count + 1):
        tbl = HBSTable(
            table_number=f"CN_{suffix}_{i:02d}",
            table_name=f"Cancel Test Table {i}",
            organization="Reserve Bank of India",
            website_url="https://www.rbi.org.in/",
            publication_title="RBI Bulletin",
            publication_name="RBI Bulletin",
            publication_type=PublicationType.HTML,
            frequency=UpdateFrequency.DAILY,
            active=True,
            source_id=src.id,
            current_hash=baseline,
        )
        db.add(tbl)
        tables.append(tbl)
    db.commit()
    for t in tables:
        db.refresh(t)
    return tables


def _bind_bg_session(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    SessionLocal = sessionmaker(bind=db_session.get_bind())
    monkeypatch.setattr("services.monitoring_job_manager.get_session", lambda: SessionLocal())


def _wait_for_run_finish(run_id: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while MonitoringJobManager.is_run_thread_alive(run_id) and time.monotonic() < deadline:
        time.sleep(0.05)


def test_01_cancel_before_first_table_starts(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """1. Cancel before the first table starts."""
    _bind_bg_session(db_session, monkeypatch)
    tables = _seed_tables(db_session, count=3)
    ids = [t.id for t in tables]
    gate = threading.Event()
    started_tables: list[str] = []

    def factory(bg_db: Session) -> MonitorService:
        svc = MonitorService(session=bg_db, comparison_service=ComparisonService(), notification_service=MagicMock(spec=NotificationService))
        orig_run = svc.run

        def gated_run(**kwargs):
            gate.wait(timeout=5.0)
            return orig_run(**kwargs)

        def stub_tbl(hbs_table, source=None, **kw):
            started_tables.append(hbs_table.table_number)
            return MonitorResult(source=source or hbs_table.source, monitoring_history=None, comparison_result=None, notification_sent=False)

        svc.run = gated_run  # type: ignore[method-assign]
        svc.monitor_hbs_table = stub_tbl  # type: ignore[method-assign]
        return svc

    res = MonitoringJobManager.start_background_run(db_session, table_ids=ids, service_factory=factory)
    run_id = res["run_id"]
    cancel_res = MonitoringJobManager.request_cancellation(db_session, run_id)
    assert cancel_res is not None
    assert cancel_res["status"] == "CANCELLING"
    gate.set()
    _wait_for_run_finish(run_id)

    db_session.commit()
    db_session.expire_all()
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    assert m_run.status == "CANCELLED"
    assert started_tables == []
    entries = json.loads(m_run.results_summary_json)
    assert all(e["status"] == "NOT_RUN" for e in entries)


def test_02_and_08_and_09_and_10_and_11_and_12_cancel_blocked_discovery_releases_lock_and_allows_new_run(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """2, 8, 9, 10, 11, 12: Deliberately blocked discovery cancels immediately (<1s), preserves baseline, releases lock, allows new run."""
    _bind_bg_session(db_session, monkeypatch)
    baseline = "a" * 64
    tables = _seed_tables(db_session, count=3, baseline=baseline)
    ids = [t.id for t in tables]
    in_discovery = threading.Event()
    executed_tables: list[str] = []

    def factory(bg_db: Session) -> MonitorService:
        svc = MonitorService(session=bg_db, comparison_service=ComparisonService(), notification_service=MagicMock(spec=NotificationService))

        def blocked_discovery_monitor(hbs_table, source=None, **kw):
            executed_tables.append(hbs_table.table_number)
            in_discovery.set()
            # Simulate a discovery operation blocked for 60s; cancellable_sleep must abort in < 1s
            cancellable_sleep(60.0, stage="blocked_discovery")
            return MonitorResult(source=source or hbs_table.source, monitoring_history=None, comparison_result=None, notification_sent=False)

        svc.monitor_hbs_table = blocked_discovery_monitor  # type: ignore[method-assign]
        return svc

    res = MonitoringJobManager.start_background_run(db_session, table_ids=ids, service_factory=factory)
    run_id = res["run_id"]
    assert in_discovery.wait(timeout=5.0)

    t0 = time.monotonic()
    MonitoringJobManager.request_cancellation(db_session, run_id)
    _wait_for_run_finish(run_id, timeout=5.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 2.0, f"Blocked discovery took {elapsed:.2f}s to cancel"

    db_session.commit()
    db_session.expire_all()
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    assert m_run.status == "CANCELLED"
    assert len(executed_tables) == 1  # No subsequent table started

    entries = json.loads(m_run.results_summary_json)
    assert entries[0]["status"] == "CANCELLED"
    assert entries[1]["status"] == "NOT_RUN"
    assert entries[2]["status"] == "NOT_RUN"

    # Existing baselines unchanged
    for t in tables:
        db_session.refresh(t)
        assert t.current_hash == baseline

    # Run lock released
    state = db_session.scalar(select(SchedulerState).where(SchedulerState.id == 1))
    assert state is not None
    assert state.run_lock_owner is None

    # A new monitoring run can start afterward
    res2 = MonitoringJobManager.start_background_run(
        db_session,
        table_ids=[tables[0].id],
        service_factory=lambda bg_db: _make_fast_ok_service(bg_db),
    )
    assert res2["status"] == "RUNNING"
    _wait_for_run_finish(res2["run_id"], timeout=5.0)
    db_session.commit()
    db_session.expire_all()
    m_run2 = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == res2["run_id"]))
    assert m_run2 is not None and m_run2.status == "COMPLETED"


def _make_fast_ok_service(bg_db: Session) -> MonitorService:
    svc = MonitorService(session=bg_db, comparison_service=ComparisonService(), notification_service=MagicMock(spec=NotificationService))

    def ok_tbl(hbs_table, source=None, **kw):
        now = datetime.now(timezone.utc)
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
        )

    svc.monitor_hbs_table = ok_tbl  # type: ignore[method-assign]
    return svc


def test_03_cancel_during_playwright_navigation_wait() -> None:
    """3. Cancel during Playwright wait/navigation raises MonitoringCancelledError promptly."""
    ev = threading.Event()
    prev = set_current_cancel_event(ev)
    try:
        fake_page = MagicMock()
        fake_page.wait_for_timeout.side_effect = lambda ms: time.sleep(ms / 1000.0)
        scraper = PlaywrightScraper.__new__(PlaywrightScraper)

        def trigger_cancel():
            time.sleep(0.1)
            ev.set()

        threading.Thread(target=trigger_cancel, daemon=True).start()
        t0 = time.monotonic()
        with pytest.raises(MonitoringCancelledError):
            scraper._cancellable_wait(fake_page, 10000, slice_ms=100)
        assert time.monotonic() - t0 < 1.5
    finally:
        set_current_cancel_event(prev)


def test_04_and_05_cancel_during_http_retry_and_large_file_download(monkeypatch: pytest.MonkeyPatch) -> None:
    """4 & 5. Cancel during HTTP retry backoff and chunked large-file download."""
    ev = threading.Event()
    prev = set_current_cancel_event(ev)
    try:
        client = ProductionHTTPClient(max_retries=2, backoff_factor=5.0)
        fake_resp = MagicMock()
        fake_resp.status_code = 503
        fake_resp.history = []
        fake_resp.headers = {}
        monkeypatch.setattr(client, "_request_with_ssl_recovery", lambda **kw: fake_resp)

        def cancel_soon():
            time.sleep(0.1)
            ev.set()

        threading.Thread(target=cancel_soon, daemon=True).start()
        t0 = time.monotonic()
        with pytest.raises(MonitoringCancelledError):
            client.get("https://www.rbi.org.in/")
        assert time.monotonic() - t0 < 1.5

        # 5. Large-file chunked download
        ev2 = threading.Event()
        set_current_cancel_event(ev2)

        def chunk_gen(chunk_size=65536):
            yield b"a" * 65536
            ev2.set()
            yield b"b" * 65536

        stream_resp = MagicMock()
        stream_resp.iter_content.side_effect = chunk_gen
        monkeypatch.setattr(client, "send_request", lambda *a, **kw: stream_resp)
        with pytest.raises(MonitoringCancelledError):
            client.download_bytes("https://www.rbi.org.in/large.pdf")
        stream_resp.close.assert_called_once()
    finally:
        set_current_cancel_event(prev)


def test_06_cancel_during_fallback_acquisition() -> None:
    """6. Cancel between fallback strategies stops remaining strategies immediately."""
    ev = threading.Event()
    prev = set_current_cancel_event(ev)
    ran: list[str] = []
    try:
        def s1_exec():
            ran.append("s1")
            ev.set()
            return AutomatedStrategyOutcome(success=False, error_message="s1 failed")

        def s2_exec():
            ran.append("s2")
            return AutomatedStrategyOutcome(success=True)

        runner = AutomatedStrategyRunner(context_label="test")
        with pytest.raises(MonitoringCancelledError):
            runner.run([
                AutomatedStrategySpec(name="S1", is_applicable=lambda: (True, ""), execute=s1_exec),
                AutomatedStrategySpec(name="S2", is_applicable=lambda: (True, ""), execute=s2_exec),
            ])
        assert ran == ["s1"]
    finally:
        set_current_cancel_event(prev)


def test_07_and_14_cancel_after_some_tables_completed_and_repeated_cancel_safe(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """7 & 14. Cancel after some tables complete preserves completed results; repeated cancel is idempotent."""
    _bind_bg_session(db_session, monkeypatch)
    tables = _seed_tables(db_session, count=4)
    ids = [t.id for t in tables]
    first_done = threading.Event()
    second_started = threading.Event()

    def factory(bg_db: Session) -> MonitorService:
        svc = MonitorService(session=bg_db, comparison_service=ComparisonService(), notification_service=MagicMock(spec=NotificationService))

        def step_tbl(hbs_table, source=None, **kw):
            now = datetime.now(timezone.utc)
            if not first_done.is_set():
                first_done.set()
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
                )
            second_started.set()
            cancellable_sleep(30.0, stage="second_table")
            return MonitorResult(source=source or hbs_table.source, monitoring_history=None, comparison_result=None, notification_sent=False)

        svc.monitor_hbs_table = step_tbl  # type: ignore[method-assign]
        return svc

    res = MonitoringJobManager.start_background_run(db_session, table_ids=ids, service_factory=factory)
    run_id = res["run_id"]
    assert second_started.wait(timeout=5.0)

    c1 = MonitoringJobManager.request_cancellation(db_session, run_id)
    c2 = MonitoringJobManager.request_cancellation(db_session, run_id)
    assert c1 is not None and c2 is not None
    assert c1["cancel_requested"] is True and c2["cancel_requested"] is True

    _wait_for_run_finish(run_id, timeout=5.0)
    c3 = MonitoringJobManager.request_cancellation(db_session, run_id)
    assert c3 is not None and c3["status"] == "CANCELLED"

    db_session.commit()
    db_session.expire_all()
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    assert m_run.status == "CANCELLED"
    entries = json.loads(m_run.results_summary_json)
    assert entries[0]["status"] == "NO_NEW_DATA"
    assert entries[1]["status"] == "CANCELLED"
    assert entries[2]["status"] == "NOT_RUN"
    assert entries[3]["status"] == "NOT_RUN"


def test_13_browser_tab_closure_alone_does_not_cancel_monitoring(
    db_session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """13. Background run completes normally when no cancellation is requested (tab closed)."""
    _bind_bg_session(db_session, monkeypatch)
    tables = _seed_tables(db_session, count=2)
    ids = [t.id for t in tables]

    res = MonitoringJobManager.start_background_run(
        db_session,
        table_ids=ids,
        service_factory=lambda bg_db: _make_fast_ok_service(bg_db),
    )
    run_id = res["run_id"]
    _wait_for_run_finish(run_id, timeout=5.0)

    db_session.commit()
    db_session.expire_all()
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    assert m_run.status == "COMPLETED"
    assert m_run.tables_checked == 2
