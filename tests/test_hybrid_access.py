"""Comprehensive unit and integration tests for Hybrid API-first source access and fallback."""

from __future__ import annotations

import json
from datetime import datetime, time as dtime, timedelta, timezone
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    APIStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessManager, access_source
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from utils.helpers import normalize_to_utc, now_utc
from utils.schedule_helper import calculate_next_check


def test_api_scraper_extracts_json_metadata() -> None:
    """Verify APIScraper extracts structured metadata from JSON response."""
    src = Source(
        source_name="RBI API Test",
        organization="RBI",
        source_url="https://api.rbi.org.in/v1/publications",
        api_url="https://api.rbi.org.in/v1/publications",
        publication_name="Weekly Statistics API",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.WEEKLY,
    )
    scraper = APIScraper(src)

    raw_json = json.dumps({
        "title": "Weekly Statistical Supplement - August 14, 2026",
        "publication_url": "https://api.rbi.org.in/v1/docs/wss.json",
        "publication_date": "2026-08-14",
        "year": 2026,
    }).encode("utf-8")

    metadata = scraper.extract_metadata(raw_json)

    assert metadata.publication_title == "Weekly Statistical Supplement - August 14, 2026"
    assert metadata.publication_year == 2026
    assert metadata.publication_url == "https://api.rbi.org.in/v1/docs/wss.json"
    assert metadata.file_hash is not None
    assert scraper.validate(metadata) is True


def test_hybrid_access_uses_api_when_configured() -> None:
    """Verify SourceAccessManager uses API first when access_method is AUTO and api_url is configured."""
    src = Source(
        source_name="Hybrid Test Source",
        organization="Ministry of Finance",
        source_url="https://finmin.nic.in/reports",
        api_url="https://api.finmin.nic.in/latest",
        publication_name="Monthly Economic Report",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.MONTHLY,
    )

    manager = SourceAccessManager()

    mock_raw_json = json.dumps({
        "title": "Monthly Economic Report - July 2026",
        "date": "2026-07-31",
        "url": "https://api.finmin.nic.in/files/mer_july2026.pdf",
    }).encode("utf-8")

    with patch("scrapers.api_scraper.APIScraper.safe_request") as mock_req:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = mock_raw_json
        mock_resp.headers = {"ETag": "etag123"}
        mock_resp.elapsed.total_seconds.return_value = 0.15
        mock_resp.url = "https://api.finmin.nic.in/latest"
        mock_req.return_value = mock_resp

        result = manager.access_source(src)

        assert result.access_method_used == "API"
        assert result.api_attempted is True
        assert result.api_succeeded is True
        assert result.metadata.publication_title == "Monthly Economic Report - July 2026"
        assert src.api_status == APIStatus.VERIFIED


def _make_valid_pdf_bytes(text: str = "RBI Statistical Publication 2026") -> bytes:
    """Create a valid single-page PDF in memory using PyMuPDF."""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    pdf_bytes = doc.tobytes()
    doc.close()
    return pdf_bytes


def test_hybrid_access_falls_back_to_scraping_on_api_failure() -> None:
    """Verify SourceAccessManager falls back to scraping when API endpoint fails."""
    src = Source(
        source_name="Fallback Test Source",
        organization="RBI",
        source_url="https://rbi.org.in/scripts/BS_PressReleaseDisplay.aspx",
        api_url="https://api.rbi.org.in/failing_endpoint",
        publication_name="RBI Press Releases",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.DAILY,
    )

    manager = SourceAccessManager()
    mock_html = b'<html><body><a href="https://rbi.org.in/pr1.pdf">Monetary Policy Release August 2026</a></body></html>'
    mock_pdf = _make_valid_pdf_bytes("Monetary Policy Release August 2026")

    def _fake_send(self, method: str, url: str, **kwargs):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.elapsed.total_seconds.return_value = 0.2
        mock_resp.url = url
        if url.endswith(".pdf"):
            mock_resp.content = mock_pdf
            mock_resp.text = ""
            mock_resp.headers = {"Content-Type": "application/pdf"}
        else:
            mock_resp.content = mock_html
            mock_resp.text = mock_html.decode("utf-8")
            mock_resp.headers = {"Content-Type": "text/html"}
        return mock_resp

    # Mock API failure and deterministic local HTTP responses (no live external calls)
    with patch("scrapers.api_scraper.APIScraper.safe_request", side_effect=Exception("503 Service Unavailable")), \
         patch("scrapers.http_client.ProductionHTTPClient.send_request", _fake_send):
        result = manager.access_source(src)

        assert result.access_method_used == "HTML"
        assert result.api_attempted is True
        assert result.api_succeeded is False
        assert src.api_status == APIStatus.FAILED
        assert result.metadata.publication_title == "Monetary Policy Release August 2026"


def test_delay_detection_flags_overdue_publications() -> None:
    """Verify ComparisonService.detect_delay accurately flags delayed publications."""
    comp_svc = ComparisonService()
    now_utc = datetime(2026, 8, 16, tzinfo=timezone.utc)

    # 1. Monthly source with publication from 60 days ago -> Delayed
    old_date = now_utc - timedelta(days=60)
    assert comp_svc.detect_delay(
        frequency=UpdateFrequency.MONTHLY,
        expected_release_month=None,
        expected_release_day=None,
        latest_publication_date=old_date,
        reference_time=now_utc,
    ) is True

    # 2. Monthly source with publication from 10 days ago -> Not delayed
    recent_date = now_utc - timedelta(days=10)
    assert comp_svc.detect_delay(
        frequency=UpdateFrequency.MONTHLY,
        expected_release_month=None,
        expected_release_day=None,
        latest_publication_date=recent_date,
        reference_time=now_utc,
    ) is False

    # 3. Expected release month (e.g. Month 5 / May) in August with prior year data -> Delayed
    assert comp_svc.detect_delay(
        frequency=UpdateFrequency.ANNUAL,
        expected_release_month=5,
        expected_release_day=15,
        latest_publication_date=datetime(2025, 5, 15, tzinfo=timezone.utc),
        reference_time=now_utc,
    ) is True


def test_frequency_aware_next_check_calculation() -> None:
    """Verify calculate_next_check respects DAILY, WEEKLY, MONTHLY, QUARTERLY, ANNUAL within window."""
    base = datetime(2026, 8, 1, 6, 0, tzinfo=timezone.utc)  # 11:30 AM IST (inside window)
    ist = timezone(timedelta(hours=5, minutes=30))

    for freq, expected_day_delta in [
        (UpdateFrequency.DAILY, 1),
        (UpdateFrequency.WEEKLY, 7),
        (UpdateFrequency.MONTHLY, 30),
        (UpdateFrequency.QUARTERLY, 90),
        (UpdateFrequency.ANNUAL, 365),
    ]:
        next_dt = calculate_next_check(freq, from_time=base, apply_jitter=False)
        ist_dt = next_dt.astimezone(ist)
        # Verify target date matches frequency increment
        assert ist_dt.date() == (base.astimezone(ist).date() + timedelta(days=expected_day_delta))
        # Verify execution time is strictly inside 08:00 AM - 08:00 PM IST
        assert dtime(8, 0) <= ist_dt.time() <= dtime(20, 0)


def test_check_single_hbs_table(db_session: Session) -> None:
    """Verify check_single_hbs_table executes monitoring on demand for a single table."""
    src = Source(
        source_name="Ministry of Statistics Data",
        organization="MOSPI",
        source_url="https://mospi.gov.in/data",
        publication_name="State Domestic Product 2026",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(src)
    db_session.flush()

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
    db_session.add(tbl)
    db_session.flush()

    notification_svc = MagicMock(spec=NotificationService)
    comp_svc = ComparisonService()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=comp_svc,
        notification_service=notification_svc,
    )

    mock_html = b'<html><body><a href="https://mospi.gov.in/gsdp2026.pdf">State Domestic Product 2026 Release</a></body></html>'
    mock_pdf = _make_valid_pdf_bytes("State Domestic Product 2026 Release Gross State Domestic Product at Current Prices")

    def _fake_send(self, method: str, url: str, **kwargs):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.elapsed.total_seconds.return_value = 0.1
        mock_resp.url = url
        if url.endswith(".pdf"):
            mock_resp.content = mock_pdf
            mock_resp.text = ""
            mock_resp.headers = {"Content-Type": "application/pdf"}
        else:
            mock_resp.content = mock_html
            mock_resp.text = mock_html.decode("utf-8")
            mock_resp.headers = {"Content-Type": "text/html"}
        return mock_resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", _fake_send):
        res = monitor_svc.check_single_hbs_table(tbl.id)

        assert res is not None
        assert res.comparison_result is not None
        assert res.comparison_result.status == MonitoringStatus.BASELINE_ESTABLISHED
        assert tbl.last_checked_at is not None
        # Manual on-demand mode intentionally does not schedule next_check_at
        assert tbl.next_check_at is None


def test_normalize_to_utc_helper() -> None:
    """Verify normalize_to_utc handles None, naive datetime, and aware datetime cleanly."""
    from utils.helpers import normalize_to_utc, now_utc

    assert normalize_to_utc(None) is None

    # Naive datetime
    naive = datetime(2026, 8, 17, 10, 30, 0)
    aware = normalize_to_utc(naive)
    assert aware is not None
    assert aware.tzinfo == timezone.utc
    assert aware.year == 2026 and aware.month == 8 and aware.day == 17 and aware.hour == 10

    # Aware datetime
    already_aware = datetime(2026, 8, 17, 10, 30, 0, tzinfo=timezone.utc)
    res = normalize_to_utc(already_aware)
    assert res == already_aware

    # now_utc
    current = now_utc()
    assert current.tzinfo == timezone.utc


def test_monitor_run_handles_naive_sqlite_timestamps_without_error(db_session: Session) -> None:
    """Verify MonitorService.run correctly compares naive timestamps stored by SQLite without TypeError."""
    src = Source(
        source_name="Test Naive DB Source",
        organization="Test Org",
        source_url="https://test.gov.in/data",
        publication_name="Test Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    # Simulate SQLite returning a naive datetime
    naive_past = datetime(2026, 1, 1, 0, 0, 0)  # offset-naive
    tbl = HBSTable(
        table_number="999",
        table_name="Test Table Naive",
        publication_name="Test Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        monitoring_endpoint_url="https://test.gov.in/data",
        active=True,
        source_id=src.id,
        next_check_at=naive_past,  # Naive timestamp
    )
    db_session.add(tbl)
    db_session.flush()

    comp_svc = ComparisonService()
    notif_svc = MagicMock(spec=NotificationService)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=comp_svc,
        notification_service=notif_svc,
    )

    mock_html = b'<html><body><a href="https://test.gov.in/doc.pdf">Test Pub 2026</a></body></html>'
    mock_pdf = _make_valid_pdf_bytes("Test Pub 2026 Test Table Naive")

    def _fake_send(self, method: str, url: str, **kwargs):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.elapsed.total_seconds.return_value = 0.05
        mock_resp.url = url
        if url.endswith(".pdf"):
            mock_resp.content = mock_pdf
            mock_resp.text = ""
            mock_resp.headers = {"Content-Type": "application/pdf"}
        else:
            mock_resp.content = mock_html
            mock_resp.text = mock_html.decode("utf-8")
            mock_resp.headers = {"Content-Type": "text/html"}
        return mock_resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", _fake_send):
        # Should execute cleanly without TypeError: can't compare offset-naive and offset-aware datetimes
        results = monitor_svc.run(force_all=False)
        assert len(results) >= 1
        assert tbl.last_checked_at is not None
        # Manual on-demand mode clears next_check_at rather than scheduling automatically
        assert tbl.next_check_at is None


def test_scraper_validation_failure_handled_as_failure() -> None:
    """Verify SourceAccessManager handles scraper.validate() returning False as a validation failure."""
    src = Source(
        source_name="Invalid Scraper Source",
        organization="Test Org",
        source_url="https://test.gov.in/invalid",
        publication_name="Invalid Pub",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.HTML,
        frequency=UpdateFrequency.MONTHLY,
    )

    manager = SourceAccessManager()

    mock_scraper = MagicMock()
    mock_scraper.fetch.return_value = b"<html>empty</html>"
    # Metadata without publication title or url will fail validation
    invalid_meta = PublicationMetadata(source_name="Invalid Scraper Source")
    mock_scraper.extract_metadata.return_value = invalid_meta
    mock_scraper.validate.return_value = False

    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_scraper):
        result = manager.access_source(src)

        assert result.access_method_used == "HTML"
        assert result.api_succeeded is False
        assert result.error_message is not None
        assert "validation failed" in result.error_message.lower()
        assert result.metadata == invalid_meta

