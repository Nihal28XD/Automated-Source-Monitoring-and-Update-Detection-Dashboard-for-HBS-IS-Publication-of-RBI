"""Tests for dynamic queue management, per-table cancellation, and Table 090 403 short-circuit + stage timings."""

from __future__ import annotations

import json
import threading
import time
import uuid
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from backend.app import app, get_db
from database.models import (
    HBSTable,
    MonitoringRun,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.auto_scraper import AutoScraper
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.monitoring_job_manager import MonitoringJobManager
from services.notification_service import NotificationService
from utils.cancellation import cancellable_sleep


def _seed_tables(db: Session, count: int = 4, baseline: str | None = None) -> list[HBSTable]:
    suffix = uuid.uuid4().hex[:6]
    src = Source(
        source_name=f"DynQSrc_{suffix}",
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
            table_number=f"DQ_{suffix}_{i:02d}",
            table_name=f"Dynamic Queue Table {i}",
            organization="Reserve Bank of India",
            website_url="https://www.rbi.org.in/",
            publication_title="RBI Bulletin",
            publication_name="RBI Bulletin",
            publication_type=PublicationType.HTML,
            frequency=UpdateFrequency.DAILY,
            active=True,
            current_hash=baseline,
        )
        tbl.source = src
        db.add(tbl)
        tables.append(tbl)
    db.commit()
    for t in tables:
        db.refresh(t)
    return tables


def _wait_for_thread(run_id: str, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while MonitoringJobManager.is_run_thread_alive(run_id) and time.monotonic() < deadline:
        time.sleep(0.05)


def test_dynamic_queue_add_remove_and_deduplicate(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Add tables 3 & 4 while table 1 runs, deduplicate, remove pending table 4, verify 1/2/3 complete & 4 not run."""
    tables = _seed_tables(db_session, count=4)
    bind = db_session.get_bind()
    TestSessionLocal = sessionmaker(bind=bind, autocommit=False, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("services.monitoring_job_manager.get_session", lambda: TestSessionLocal())

    t1_entered = threading.Event()
    t1_release = threading.Event()
    processed_nums: list[str] = []

    def factory(bg_db: Session) -> MonitorService:
        svc = MonitorService(session=bg_db, comparison_service=ComparisonService(), notification_service=MagicMock(spec=NotificationService))

        def fake_check(hbs_table, source=None, **kw):
            processed_nums.append(hbs_table.table_number)
            if hbs_table.id == tables[0].id:
                t1_entered.set()
                t1_release.wait(timeout=5.0)
            now = datetime.now(timezone.utc)
            return MonitorResult(
                source=source or hbs_table.source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.NO_NEW_DATA,
                    changed_fields=[],
                    old_values={},
                    new_values={},
                    summary="No new data",
                    timestamp=now,
                ),
                notification_sent=False,
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
                elapsed_seconds=0.05,
                stage_timings_ms={"discovery_ms": 20, "validation_ms": 15, "comparison_persistence_ms": 15, "total_ms": 50},
            )

        svc.monitor_hbs_table = fake_check  # type: ignore[method-assign]
        return svc

    res = MonitoringJobManager.start_background_run(
        db_session,
        table_ids=[tables[0].id, tables[1].id],
        service_factory=factory,
    )
    run_id = res["run_id"]
    assert t1_entered.wait(timeout=5.0), "Table 1 did not start"

    # Add tables 3 & 4 + duplicate table 1 while Table 1 is running
    add_res = MonitoringJobManager.add_tables_to_run(db_session, run_id, [tables[0].id, tables[2].id, tables[3].id])
    assert add_res["added_count"] == 2
    assert add_res["already_present_count"] == 1

    # Remove pending Table 4 (and verify non-pending Table 1 is NOT removed)
    rem_res = MonitoringJobManager.remove_tables_from_run(db_session, run_id, [tables[0].id, tables[3].id])
    assert rem_res["removed_count"] == 1
    assert rem_res["skipped_count"] == 1

    t1_release.set()
    _wait_for_thread(run_id, timeout=10.0)

    assert processed_nums == [tables[0].table_number, tables[1].table_number, tables[2].table_number]
    assert tables[3].table_number not in processed_nums

    db_session.expire_all()
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    assert m_run.status == "COMPLETED"
    entries = json.loads(m_run.results_summary_json)
    assert len(entries) == 3
    assert entries[0]["stage_timings_ms"]["discovery_ms"] == 20


def test_cancel_current_table_marks_skipped_and_continues_run(db_session: Session, monkeypatch: pytest.MonkeyPatch) -> None:
    """Cancelling only the current table marks it SKIPPED and continues to remaining pending tables."""
    tables = _seed_tables(db_session, count=2)
    bind = db_session.get_bind()
    TestSessionLocal = sessionmaker(bind=bind, autocommit=False, autoflush=False, expire_on_commit=False)
    monkeypatch.setattr("services.monitoring_job_manager.get_session", lambda: TestSessionLocal())

    t1_entered = threading.Event()
    processed_nums: list[str] = []

    def factory(bg_db: Session) -> MonitorService:
        svc = MonitorService(session=bg_db, comparison_service=ComparisonService(), notification_service=MagicMock(spec=NotificationService))

        def fake_check(hbs_table, source=None, **kw):
            processed_nums.append(hbs_table.table_number)
            if hbs_table.id == tables[0].id:
                t1_entered.set()
                cancellable_sleep(5.0)
            now = datetime.now(timezone.utc)
            return MonitorResult(
                source=source or hbs_table.source,
                monitoring_history=None,
                comparison_result=ComparisonResult(
                    status=MonitoringStatus.NO_NEW_DATA,
                    changed_fields=[],
                    old_values={},
                    new_values={},
                    summary="No new data",
                    timestamp=now,
                ),
                notification_sent=False,
                table_id=hbs_table.id,
                table_number=hbs_table.table_number,
                table_name=hbs_table.table_name,
            )

        svc.monitor_hbs_table = fake_check  # type: ignore[method-assign]
        return svc

    res = MonitoringJobManager.start_background_run(
        db_session,
        table_ids=[tables[0].id, tables[1].id],
        service_factory=factory,
    )
    run_id = res["run_id"]
    assert t1_entered.wait(timeout=5.0)

    cancel_tbl_res = MonitoringJobManager.cancel_current_table(db_session, run_id, table_id=tables[0].id)
    assert cancel_tbl_res["skipped_count"] == 1

    _wait_for_thread(run_id, timeout=10.0)

    assert processed_nums == [tables[0].table_number, tables[1].table_number]
    db_session.expire_all()
    m_run = db_session.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    assert m_run is not None
    assert m_run.status == "COMPLETED"
    entries = json.loads(m_run.results_summary_json)
    by_num = {e["table_number"]: e for e in entries}
    assert by_num[tables[0].table_number]["status"] == "SKIPPED"
    assert by_num[tables[1].table_number]["status"] == "NO_NEW_DATA"


def test_dynamic_queue_api_endpoints(db_session: Session) -> None:
    """Verify /queue/add, /queue/remove, and /cancel-table FastAPI endpoints."""
    tables = _seed_tables(db_session, count=3)
    run_id = f"test-dynq-{uuid.uuid4().hex[:8]}"
    m_run = MonitoringRun(
        run_id=run_id,
        status="RUNNING",
        schedule_type="MANUAL_SELECTIVE",
        tables_total=1,
        results_summary_json=json.dumps([
            {
                "table_id": tables[0].id,
                "table_number": tables[0].table_number,
                "table_name": tables[0].table_name,
                "status": "PROCESSING",
                "display_status": "PROCESSING",
                "current_stage": "DISCOVERY_STARTED",
                "started_at": datetime.now(timezone.utc).isoformat(),
            }
        ]),
    )
    db_session.add(m_run)
    db_session.commit()

    def _override_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        add_r = client.post(f"/api/monitoring/runs/{run_id}/queue/add", json={"table_ids": [tables[1].id, tables[2].id]})
        assert add_r.status_code == 200
        assert add_r.json()["added_count"] == 2
        assert add_r.json()["run"]["total_configured_tables"] == 3

        rem_r = client.post(f"/api/monitoring/runs/{run_id}/queue/remove", json={"table_ids": [tables[2].id]})
        assert rem_r.status_code == 200
        assert rem_r.json()["removed_count"] == 1
        assert rem_r.json()["run"]["total_configured_tables"] == 2

        ct_r = client.post(f"/api/monitoring/runs/{run_id}/cancel-table", json={"table_id": tables[0].id})
        assert ct_r.status_code == 200
        assert ct_r.json()["skipped_count"] == 1
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_table_090_403_direct_pdf_short_circuits_redundant_strategies() -> None:
    """When Direct HTTP on a .pdf URL gets 403, Static HTML / Listing / SPA / Headless browser are skipped."""
    src = Source(
        source_name="DAHD",
        publication_name="BAHS",
        organization="Department of Animal Husbandry and Dairying",
        source_url="https://www.dahd.gov.in/documents/publications?page=1",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    tbl = HBSTable(
        table_number="090",
        table_name="State-wise Meat Production",
        organization="Department of Animal Husbandry and Dairying",
        website_url="https://www.dahd.gov.in/documents/publications?page=1",
        monitoring_endpoint_url="https://www.dahd.gov.in/static/uploads/2026/11/sample.pdf",
        publication_target="Basic Animal Husbandry Statistics",
        publication_section="Active",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    tbl.source = src

    import requests as _req
    real_403_resp = _req.Response()
    real_403_resp.status_code = 403
    real_403_resp._content = b"Forbidden"
    real_403_resp.url = "https://www.dahd.gov.in/static/uploads/2026/11/sample.pdf"

    scraper = AutoScraper(
        source=src,
        hbs_table=tbl,
        target_url="https://www.dahd.gov.in/static/uploads/2026/11/sample.pdf",
    )

    with patch.object(scraper, "safe_request", return_value=real_403_resp), \
         patch("scrapers.auto_scraper.PlaywrightScraper") as mock_pw:
        try:
            scraper.fetch()
        except Exception:
            pass

        # Headless browser must NOT have been launched on the 403-blocked .pdf URL!
        mock_pw.assert_not_called()
        # Verify Static HTML, Publication Listing, SPA/API discovery, Headless browser were SKIPPED
        statuses = {a["method"]: a["status"] for a in scraper.attempted_methods}
        assert statuses.get("Direct HTTP") == "FAILED"
        assert statuses.get("Static HTML") == "SKIPPED"
        assert statuses.get("SPA/API discovery") == "SKIPPED"
        assert statuses.get("Headless browser") == "SKIPPED"
