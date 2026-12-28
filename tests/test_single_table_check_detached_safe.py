"""Regression tests for detached-safe single-table monitoring checks.

Verifies that MonitorResult, MonitoringHistoryDTO, and SourceDTO expose plain values
that survive SQLAlchemy session closure without triggering DetachedInstanceError.
"""

from __future__ import annotations

import os
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.comparison_service import ComparisonService
from services.monitor_service import (
    MonitoringHistoryDTO,
    MonitorResult,
    MonitorService,
    SourceDTO,
)
from services.notification_service import NotificationService


@pytest.fixture
def standalone_db():
    """Create an isolated database engine and session maker."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    sm = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    yield sm
    Base.metadata.drop_all(bind=engine)


def _seed_table_and_source(session: Session) -> tuple[int, int]:
    """Helper to seed a source and an HBS table."""
    src = Source(
        source_name="Ministry of Statistics Data",
        organization="MOSPI",
        source_url="https://mospi.gov.in/data",
        publication_name="State Domestic Product 2026",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    session.add(src)
    session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="Gross State Domestic Product at Current Prices",
        publication_name="State Domestic Product 2026",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        monitoring_endpoint_url="https://mospi.gov.in/data",
        active=True,
        source_id=src.id,
    )
    session.add(tbl)
    session.commit()
    return src.id, tbl.id


# ─── 15a. Single-Table Check with Successful Monitoring ──────────────────────


def test_single_table_check_successful_monitoring(standalone_db):
    """15a. Single-table check executes successfully and produces a valid MonitorResult."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    notification_svc = MagicMock(spec=NotificationService)
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.125
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    sess.close()

    assert res is not None
    assert isinstance(res, MonitorResult)
    assert res.comparison_result is not None
    assert res.comparison_result.status in (MonitoringStatus.UPDATED, MonitoringStatus.NO_NEW_DATA)
    assert res.monitoring_history is not None
    assert isinstance(res.monitoring_history, MonitoringHistoryDTO)
    assert res.response_time_ms == 125
    assert res.latest_publication_title == "State Domestic Product 2026 Release"


# ─── 15b. Single-Table Check When MonitoringHistory Record Exists ────────────


def test_single_table_check_when_history_record_exists(standalone_db):
    """15b. Single-table check succeeds when a prior baseline MonitoringHistory record exists."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    prior_hist = MonitoringHistory(
        source_id=src_id,
        hbs_table_id=tbl_id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="State Domestic Product 2025 Release",
        hash_value="abc123hash",
        response_time_ms=95,
    )
    sess.add(prior_hist)
    sess.commit()

    notification_svc = MagicMock(spec=NotificationService)
    notification_svc.default_recipients = ["test@example.com"]
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.2
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    sess.close()

    assert res is not None
    assert res.monitoring_history is not None
    assert res.monitoring_history.latest_publication_title == "State Domestic Product 2026 Release"
    assert res.response_time_ms == 200


# ─── 15c. Accessing response_time_ms After Service Session Closed ─────────────


def test_accessing_response_time_ms_after_session_closed(standalone_db):
    """15c. Accessing response_time_ms and other attributes after session closure never raises DetachedInstanceError."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    notification_svc = MagicMock(spec=NotificationService)
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.150
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    # Explicitly commit and close the session, detaching any bound entities
    sess.commit()
    sess.close()

    # 1. Direct scalar properties on MonitorResult
    assert res.response_time_ms == 150
    assert res.latest_publication_title == "State Domestic Product 2026 Release"
    assert res.http_status == 200
    assert res.checked_at is not None
    assert res.history_id is not None
    assert res.status is not None

    # 2. Attributes on res.monitoring_history
    assert res.monitoring_history is not None
    assert res.monitoring_history.response_time_ms == 150
    assert res.monitoring_history.latest_publication_title == "State Domestic Product 2026 Release"
    assert res.monitoring_history.http_status == 200
    assert res.monitoring_history.id is not None
    assert res.monitoring_history.hbs_table_id == tbl_id
    assert res.monitoring_history.source_id == src_id
    assert res.monitoring_history.status is not None
    assert res.monitoring_history.hash_value is not None

    # 3. Attributes on res.source
    assert res.source is not None
    assert res.source.source_name == "Ministry of Statistics Data"
    assert res.source.organization == "MOSPI"


# ─── 15d. Rendering Single-Table Result in Dashboard Without Exception ────────


def test_rendering_single_table_result_in_dashboard_without_detached_instance_error(standalone_db):
    """15d. Replicating the exact dashboard/app.py check execution and session state creation succeeds."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    notification_svc = MagicMock(spec=NotificationService)
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.088
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    sess.commit()
    sess.close()

    st_stat = (
        res.status.value if res.status and hasattr(res.status, "value")
        else (res.comparison_result.status.value if res.comparison_result and hasattr(res.comparison_result.status, "value") else "DONE")
    )
    time_ms_val = (
        res.response_time_ms if res.response_time_ms is not None
        else (res.monitoring_history.response_time_ms if res.monitoring_history and res.monitoring_history.response_time_ms else 0)
    )
    title_val = (
        res.latest_publication_title
        or (res.monitoring_history.latest_publication_title if res.monitoring_history else "N/A")
    )

    dashboard_entry = {
        "status": st_stat,
        "method": res.access_method_used or "AUTO",
        "time_ms": time_ms_val,
        "notif": "SENT" if res.notification_sent else "NOT REQUIRED",
        "title": title_val,
    }

    assert dashboard_entry["status"] in ("NO_NEW_DATA", "UPDATED")
    assert dashboard_entry["time_ms"] == 88
    assert dashboard_entry["title"] == "State Domestic Product 2026 Release"

    msg = (
        f"**Check Result (Table 001)**: Status: `{dashboard_entry['status']}` | Access: `{dashboard_entry['method']}` | "
        f"Latency: `{dashboard_entry['time_ms']} ms` | Alert: `{dashboard_entry['notif']}` | Title: *{dashboard_entry['title']}*"
    )
    assert "88 ms" in msg
    assert "State Domestic Product 2026 Release" in msg


# ─── 15e. Multi-Table Checking Still Works ────────────────────────────────────


def test_multi_table_checking_still_works(standalone_db):
    """15e. Multi-table check run() completes and returns detached-safe results."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    notification_svc = MagicMock(spec=NotificationService)
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/report.pdf">Report 2026</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.05
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        results = monitor_svc.run(force_all=True, bypass_lock=True)

    sess.commit()
    sess.close()

    assert len(results) >= 1
    for r in results:
        assert isinstance(r, MonitorResult)
        assert r.response_time_ms is not None
        assert r.monitoring_history is not None
        _ = r.monitoring_history.response_time_ms
        _ = r.monitoring_history.latest_publication_title
        _ = r.source.source_name


# ─── 15f. Failure/Error Monitoring Result Still Renders Safely ────────────────


def test_failure_error_monitoring_result_still_renders_safely(standalone_db):
    """15f. Network or scraper failure produces a safe MonitorResult that renders without exception."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    notification_svc = MagicMock(spec=NotificationService)
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_req.side_effect = Exception("Connection timed out")

        res = monitor_svc.check_single_hbs_table(tbl_id)

    sess.commit()
    sess.close()

    assert res is not None
    _ = res.response_time_ms
    _ = res.latest_publication_title
    _ = res.status

    if res.monitoring_history:
        _ = res.monitoring_history.response_time_ms
        _ = res.monitoring_history.latest_publication_title

    st_stat = (
        res.status.value if res.status and hasattr(res.status, "value")
        else (res.comparison_result.status.value if res.comparison_result and hasattr(res.comparison_result.status, "value") else "DONE")
    )
    time_ms_val = (
        res.response_time_ms if res.response_time_ms is not None
        else (res.monitoring_history.response_time_ms if res.monitoring_history and res.monitoring_history.response_time_ms else 0)
    )
    title_val = (
        res.latest_publication_title
        or (res.monitoring_history.latest_publication_title if res.monitoring_history else "N/A")
    )

    dashboard_entry = {
        "status": st_stat,
        "method": res.access_method_used or "AUTO",
        "time_ms": time_ms_val,
        "notif": "SENT" if res.notification_sent else "NOT REQUIRED",
        "title": title_val,
    }

    assert dashboard_entry["status"] in ("SOURCE_UNAVAILABLE", "ERROR", "NO_NEW_DATA")
    assert isinstance(dashboard_entry["time_ms"], int)


# ─── 15h. MonitorResult Canonical Status Contract Tests ──────────────────────


def test_monitor_result_status_canonical_outcomes(standalone_db):
    """15h. Verify MonitorResult.status accurately reflects all canonical MonitoringStatus states."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    src = sess.get(Source, src_id)
    assert src is not None

    # 1. UPDATED outcome
    comp_updated = ComparisonService().compare(
        MagicMock(file_hash="hash_old", publication_url="http://x", publication_title="T", publication_period="P", publication_date=None, publication_year=2025, etag=None, last_modified=None),
        MagicMock(file_hash="hash_new", publication_date=None, publication_title="Title", publication_period=None, edition=None, publication_year=2026, publication_url="http://x", remarks=None)
    )
    res_updated = MonitorResult(
        source=src,
        monitoring_history=None,
        comparison_result=comp_updated,
        notification_sent=True,
    )
    assert res_updated.status == MonitoringStatus.UPDATED
    assert res_updated.status.value in ("UPDATED", "NEW_PUBLICATION")

    # 2. NO_NEW_DATA outcome
    comp_no_new = ComparisonService().compare(
        MagicMock(file_hash="same", publication_url="http://x", publication_title="T", publication_period="P", publication_date=None, publication_year=2026, etag=None, last_modified=None),
        MagicMock(file_hash="same", publication_url="http://x", publication_title="T", publication_period="P", publication_date=None, publication_year=2026, etag=None, last_modified=None, remarks=None)
    )
    res_no_new = MonitorResult(
        source=src,
        monitoring_history=None,
        comparison_result=comp_no_new,
        notification_sent=False,
    )
    assert res_no_new.status == MonitoringStatus.NO_NEW_DATA
    assert res_no_new.status.value == "NO_NEW_DATA"

    # 3. SOURCE_UNAVAILABLE outcome
    from scrapers.base_scraper import PublicationMetadata
    from services.comparison_service import ComparisonResult
    from utils.helpers import now_utc

    comp_unavail = ComparisonResult(
        status=MonitoringStatus.SOURCE_UNAVAILABLE,
        changed_fields=[],
        old_values={},
        new_values={},
        summary="Source 503",
        timestamp=now_utc(),
    )
    res_unavail = MonitorResult(
        source=src,
        monitoring_history=None,
        comparison_result=comp_unavail,
        notification_sent=False,
    )
    assert res_unavail.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert res_unavail.status.value == "SOURCE_UNAVAILABLE"

    # 4. Error message without comparison result
    res_error = MonitorResult(
        source=src,
        monitoring_history=None,
        comparison_result=None,
        notification_sent=False,
        error_message="Fatal network failure",
    )
    assert res_error.status == MonitoringStatus.ERROR
    assert res_error.status.value == "ERROR"

    sess.close()


def test_dashboard_resolution_with_legacy_and_modern_monitor_results():
    """15i. Verify dashboard status extraction works for both modern MonitorResult and legacy shapes."""
    from services.comparison_service import ComparisonResult
    from utils.helpers import now_utc

    comp = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=[],
        old_values={},
        new_values={},
        summary="Updated data",
        timestamp=now_utc(),
    )

    # Legacy shape: object without 'status' attribute
    class LegacyMonitorResult:
        def __init__(self):
            self.comparison_result = comp
            self.monitoring_history = None
            self.error_message = None
            self.access_method_used = "API"
            self.notification_sent = True

    legacy = LegacyMonitorResult()
    assert not hasattr(legacy, "status")

    # The dashboard resolution logic must extract "UPDATED" without throwing AttributeError
    status_obj = (
        legacy.status if hasattr(legacy, "status") and legacy.status is not None
        else (legacy.comparison_result.status if getattr(legacy, "comparison_result", None) else None)
    )
    st_stat = status_obj.value if hasattr(status_obj, "value") else str(status_obj)
    assert st_stat == "UPDATED"


# ─── 16. Table 183 Notification Investigation Regression Tests ───────────────


def test_notification_flow_first_baseline_creation(standalone_db):
    """1. First baseline creation establishes baseline without alert notification."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    notification_svc = MagicMock(spec=NotificationService)
    notification_svc.default_recipients = ["recipient@example.com"]
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.1
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    assert res.status == MonitoringStatus.NO_NEW_DATA
    assert res.notification_required is False
    assert res.notification_sent is False
    assert res.notification_status == "NOT REQUIRED"
    assert notification_svc.send_publication_alert.call_count == 0
    sess.close()


def test_notification_flow_existing_baseline_new_sha_alerts_required(standalone_db):
    """2. Existing baseline + new SHA -> UPDATED + alert required and email sent."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    # Establish previous baseline
    prior_hist = MonitoringHistory(
        source_id=src_id,
        hbs_table_id=tbl_id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="prior_hash_111",
        latest_publication_title="State Domestic Product 2025",
        latest_publication_url="https://mospi.gov.in/gsdp2025.pdf",
        http_status=200,
    )
    sess.add(prior_hist)
    sess.commit()

    notification_svc = MagicMock(spec=NotificationService)
    notification_svc.default_recipients = ["recipient@example.com"]
    notification_res = MagicMock()
    notification_res.sent = 1
    notification_res.failed = 0
    notification_res.duplicate_skipped = False
    notification_svc.send_publication_alert.return_value = notification_res

    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.1
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    assert res.status == MonitoringStatus.UPDATED
    assert res.notification_required is True
    assert res.notification_sent is True
    assert res.notification_status == "SENT"
    assert notification_svc.send_publication_alert.call_count == 1
    sess.close()


def test_notification_flow_existing_baseline_same_sha_no_alert(standalone_db):
    """3. Existing baseline + same SHA -> NO_NEW_DATA + no alert sent."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    # Scrape first time to get actual hash
    notification_svc = MagicMock(spec=NotificationService)
    notification_svc.default_recipients = ["recipient@example.com"]
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.1
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res1 = monitor_svc.check_single_hbs_table(tbl_id)
        assert res1.status == MonitoringStatus.NO_NEW_DATA

        # Second check with same SHA
        res2 = monitor_svc.check_single_hbs_table(tbl_id)

    assert res2.status == MonitoringStatus.NO_NEW_DATA
    assert res2.notification_required is False
    assert res2.notification_sent is False
    assert res2.notification_status == "NOT REQUIRED"
    assert notification_svc.send_publication_alert.call_count == 0
    sess.close()


def test_notification_flow_notifications_disabled(standalone_db):
    """4. Notification disabled -> UPDATED + alert not required."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    prior_hist = MonitoringHistory(
        source_id=src_id,
        hbs_table_id=tbl_id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="prior_hash_111",
        latest_publication_title="State Domestic Product 2025",
        latest_publication_url="https://mospi.gov.in/gsdp2025.pdf",
        http_status=200,
    )
    sess.add(prior_hist)
    sess.commit()

    notification_svc = MagicMock(spec=NotificationService)
    notification_svc.default_recipients = ["recipient@example.com"]
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req, \
         patch("config.settings.settings.notifications_enabled", False):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.1
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    assert res.status == MonitoringStatus.UPDATED
    assert res.notification_required is False
    assert res.notification_sent is False
    assert res.notification_status == "DISABLED"
    assert notification_svc.send_publication_alert.call_count == 0
    sess.close()


def test_notification_flow_missing_recipient(standalone_db):
    """5. Missing recipient -> appropriate notification failure / MISSING RECIPIENT state."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    prior_hist = MonitoringHistory(
        source_id=src_id,
        hbs_table_id=tbl_id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="prior_hash_111",
        latest_publication_title="State Domestic Product 2025",
        latest_publication_url="https://mospi.gov.in/gsdp2025.pdf",
        http_status=200,
    )
    sess.add(prior_hist)
    sess.commit()

    notification_svc = MagicMock(spec=NotificationService)
    notification_svc.default_recipients = []
    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
        notification_recipient="",
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.1
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    assert res.status == MonitoringStatus.UPDATED
    assert res.notification_required is True
    assert res.notification_sent is False
    assert res.notification_status == "MISSING RECIPIENT"
    assert "no recipient" in (res.notification_error or "").lower()
    sess.close()


def test_notification_flow_send_failure_surfaced_separately_from_not_required(standalone_db):
    """6. Email send failure is surfaced separately from 'Alert: NOT REQUIRED' in both MonitorResult and Dashboard."""
    sess = standalone_db()
    src_id, tbl_id = _seed_table_and_source(sess)

    prior_hist = MonitoringHistory(
        source_id=src_id,
        hbs_table_id=tbl_id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="prior_hash_111",
        latest_publication_title="State Domestic Product 2025",
        latest_publication_url="https://mospi.gov.in/gsdp2025.pdf",
        http_status=200,
    )
    sess.add(prior_hist)
    sess.commit()

    # Simulate SMTP timeout / WinError 10060 failure
    notification_svc = MagicMock(spec=NotificationService)
    notification_svc.default_recipients = ["recipient@example.com"]
    failed_item = MagicMock()
    failed_item.sent = False
    failed_item.error_message = "[WinError 10060] Connection timed out connecting to smtp.gmail.com:587"
    notification_res = MagicMock()
    notification_res.sent = 0
    notification_res.failed = 1
    notification_res.items = [failed_item]
    notification_res.duplicate_skipped = False
    notification_svc.send_publication_alert.return_value = notification_res

    comp_svc = ComparisonService()
    monitor_svc = MonitorService(
        session=sess,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    with patch("scrapers.html_scraper.HTMLScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_html
        mock_resp.headers = {}
        mock_resp.elapsed.total_seconds.return_value = 0.1
        mock_resp.url = "https://mospi.gov.in/data"
        mock_req.return_value = mock_resp

        res = monitor_svc.check_single_hbs_table(tbl_id)

    # In MonitorResult
    assert res.status == MonitoringStatus.UPDATED
    assert res.notification_required is True
    assert res.notification_sent is False
    assert res.notification_status == "FAILED"
    assert "WinError 10060" in (res.notification_error or "")

    # In Dashboard result rendering: MUST NOT BE "NOT REQUIRED"
    st_stat = res.status.value
    if getattr(res, "notification_sent", False):
        notif_label = "SENT"
    elif getattr(res, "notification_status", None) and res.notification_status != "NOT REQUIRED":
        notif_label = res.notification_status
    elif getattr(res, "notification_required", False) or st_stat == "UPDATED":
        notif_label = "FAILED"
    else:
        notif_label = "NOT REQUIRED"

    assert notif_label == "FAILED"
    assert notif_label != "NOT REQUIRED"
    sess.close()



