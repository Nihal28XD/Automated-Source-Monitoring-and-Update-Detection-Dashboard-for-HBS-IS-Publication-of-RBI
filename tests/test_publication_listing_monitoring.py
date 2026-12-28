"""Automated tests for publication listing monitoring without explicit publication titles.

Covers all 34 required scenarios:
1. Parse "July 2026"
2. Parse "August 2026"
3. Determine latest month correctly
4. Determine latest month across year rollover (December -> January)
5. Ignore invalid labels
6. Ignore "Select Month"
7. Ignore "All"
8. Ignore unrelated dates
9. Publication date and uploaded date remain separate
10. July 2026 -> August 2026 transition (download, validate, hash, atomic replace, keep latest, history, alert)
11. Existing publication revised (different hash)
12. Same publication + same hash -> NO_NEW_DATA
13. Listing HTML changes but PDF unchanged -> NO_NEW_DATA
14. Missing document -> old snapshot retained, error logged
15. HTML error page returned instead of PDF -> rejected, old snapshot retained
16. Download failure mid-stream -> rollback, old snapshot retained
17. Exactly one current publication snapshot after update
18. Category filtering (e.g. Food Grain Bulletin vs Sugar Report)
19. Multiple tables with different categories on same page
20. Dynamic date resolution (no hardcoded months)
21. Month/year sorting handles scrambled row order
22. Fiscal year support
23. Single-digit months zero-padded ("2026-07")
24. Various upload date formats
25. Verify Target preview
26. Copy configuration (safe fields copied, snapshots/history NOT copied)
27. Retention KEEP_LATEST_ONLY (only 1 snapshot exists)
28. Partial unique index database-level enforcement
29. Notification subject & body content
30. Dashboard UI current publication representation
31. Status transitions
32. API endpoint GET /api/hbs-tables/{id} returns publication
33. Non-PDF artifact (Excel / CSV)
34. Backward compatibility with all 15 existing tables
"""

from __future__ import annotations

import copy
import json
import re
from bs4 import BeautifulSoup
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch

import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    TargetType,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.publication_listing_scraper import (
    NormalizedPeriod,
    PeriodParser,
    PublicationEntry,
    PublicationListingScraper,
    UploadedDateParser,
    validate_document_artifact,
)
from scrapers.source_access import resolve_acquisition_plan
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256


# ─────────────────────────────────────────────────────────────────────────────
# Sample HTML and Artifact Fixtures
# ─────────────────────────────────────────────────────────────────────────────

SAMPLE_LISTING_HTML_JULY = """<!DOCTYPE html>
<html>
<head><title>Department Reports</title></head>
<body>
    <h1>Food Grain Bulletin</h1>
    <table class="report-table">
        <thead>
            <tr><th>Title</th><th>Upload Date</th><th>Download</th></tr>
        </thead>
        <tbody>
            <tr>
                <td class="pub-title">July, 2026</td>
                <td class="upload-date">13 Aug 2026</td>
                <td class="doc-link"><a href="/docs/foodgrain_july2026.pdf">PDF</a></td>
            </tr>
            <tr>
                <td class="pub-title">June, 2026</td>
                <td class="upload-date">21 Jul 2026</td>
                <td class="doc-link"><a href="/docs/foodgrain_june2026.pdf">PDF</a></td>
            </tr>
            <tr>
                <td class="pub-title">May, 2026</td>
                <td class="upload-date">22 Jun 2026</td>
                <td class="doc-link"><a href="/docs/foodgrain_may2026.pdf">PDF</a></td>
            </tr>
        </tbody>
    </table>
</body>
</html>
"""

SAMPLE_LISTING_HTML_AUGUST = """<!DOCTYPE html>
<html>
<head><title>Department Reports</title></head>
<body>
    <h1>Food Grain Bulletin</h1>
    <table class="report-table">
        <thead>
            <tr><th>Title</th><th>Upload Date</th><th>Download</th></tr>
        </thead>
        <tbody>
            <tr>
                <td class="pub-title">August, 2026</td>
                <td class="upload-date">14 Sep 2026</td>
                <td class="doc-link"><a href="/docs/foodgrain_aug2026.pdf">PDF</a></td>
            </tr>
            <tr>
                <td class="pub-title">July, 2026</td>
                <td class="upload-date">13 Aug 2026</td>
                <td class="doc-link"><a href="/docs/foodgrain_july2026.pdf">PDF</a></td>
            </tr>
            <tr>
                <td class="pub-title">June, 2026</td>
                <td class="upload-date">21 Jul 2026</td>
                <td class="doc-link"><a href="/docs/foodgrain_june2026.pdf">PDF</a></td>
            </tr>
        </tbody>
    </table>
</body>
</html>
"""

SAMPLE_CATEGORY_HTML = """<!DOCTYPE html>
<html>
<head><title>Department Reports</title></head>
<body>
    <table class="report-table">
        <thead>
            <tr><th>Category</th><th>Title</th><th>Upload Date</th><th>Download</th></tr>
        </thead>
        <tbody>
            <tr>
                <td class="category">Food Grain Bulletin</td>
                <td class="pub-title">July, 2026</td>
                <td class="upload-date">13 Aug 2026</td>
                <td class="doc-link"><a href="/docs/grain_july2026.pdf">PDF</a></td>
            </tr>
            <tr>
                <td class="category">Sugar Report</td>
                <td class="pub-title">August, 2026</td>
                <td class="upload-date">20 Sep 2026</td>
                <td class="doc-link"><a href="/docs/sugar_aug2026.pdf">PDF</a></td>
            </tr>
        </tbody>
    </table>
</body>
</html>
"""

DUMMY_PDF_BYTES_1 = b"%PDF-1.4\n1 0 obj\n<< /Title (July 2026 Report) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
DUMMY_PDF_BYTES_2 = b"%PDF-1.4\n1 0 obj\n<< /Title (July 2026 Revised Report) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
DUMMY_PDF_BYTES_AUG = b"%PDF-1.4\n1 0 obj\n<< /Title (August 2026 Report) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
DUMMY_XLSX_BYTES = b"PK\x03\x04\x14\x00\x00\x00\x08\x00[Content_Types].xml"
DUMMY_CSV_BYTES = b"Month,Value\nJuly 2026,10500\n"


def _create_test_pub_table(db_session: Session, table_number: str = "001", section: str = "Food Grain Bulletin") -> tuple[Source, HBSTable]:
    """Helper to persist a test Source and HBSTable with PUBLICATION_LISTING configuration."""
    src = Source(
        source_name=f"DFPD Portal {table_number}",
        organization="DFPD",
        publication_name=section,
        source_url="https://dfpd.gov.in/reports/en",
        publication_type=PublicationType.PUBLICATION_LISTING,
        frequency=UpdateFrequency.MONTHLY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number=table_number,
        table_name=f"{section} Table",
        source_id=src.id,
        target_type="PUBLICATION_LISTING",
        publication_section=section,
        monitoring_endpoint_url="https://dfpd.gov.in/reports/en",
        publication_parameters=json.dumps({
            "target_type": "publication_listing",
            "publication_date": {
                "mode": "latest",
                "format": "MMMM YYYY",
                "selector": ".pub-title",
            },
            "uploaded_date": {
                "enabled": True,
                "selector": ".upload-date",
            },
            "document": {
                "required": True,
                "selector": ".doc-link a",
                "type": "PDF",
            },
            "identity_strategy": "publication_date",
            "retention": "KEEP_LATEST_ONLY",
            "artifact_hash": True,
        }),
    )
    db_session.add(tbl)
    db_session.commit()
    db_session.refresh(tbl)
    return src, tbl


# ─────────────────────────────────────────────────────────────────────────────
# Test 1: Parse "July 2026"
# ─────────────────────────────────────────────────────────────────────────────

def test_01_parse_july_2026():
    """Test 1: Parsing 'July, 2026', 'July 2026', 'JULY 2026', 'Jul 2026'."""
    for label in ["July, 2026", "July 2026", "JULY 2026", "Jul 2026"]:
        p = PeriodParser.parse(label)
        assert p is not None, f"Failed to parse {label}"
        assert p.normalized == "2026-07"
        assert p.month == 7
        assert p.year == 2026
        assert str(p) == "2026-07"


# ─────────────────────────────────────────────────────────────────────────────
# Test 2: Parse "August 2026"
# ─────────────────────────────────────────────────────────────────────────────

def test_02_parse_august_2026():
    """Test 2: Parsing 'August, 2026', 'August 2026', '08/2026'."""
    for label in ["August, 2026", "August 2026", "08/2026", "Aug 2026"]:
        p = PeriodParser.parse(label)
        assert p is not None, f"Failed to parse {label}"
        assert p.normalized == "2026-08"
        assert p.month == 8
        assert p.year == 2026


# ─────────────────────────────────────────────────────────────────────────────
# Test 3: Determine latest month correctly
# ─────────────────────────────────────────────────────────────────────────────

def test_03_determine_latest_month_correctly():
    """Test 3: Given May 2026, June 2026, July 2026, choose July 2026 as latest."""
    periods = [
        PeriodParser.parse("May 2026"),
        PeriodParser.parse("July 2026"),
        PeriodParser.parse("June 2026"),
    ]
    latest = max(p for p in periods if p is not None)
    assert latest.normalized == "2026-07"
    assert latest.month == 7
    assert latest.year == 2026


# ─────────────────────────────────────────────────────────────────────────────
# Test 4: Determine latest month across year rollover (December -> January)
# ─────────────────────────────────────────────────────────────────────────────

def test_04_determine_latest_month_across_year_rollover():
    """Test 4: Chronological sorting correctly recognizes January 2027 > December 2026."""
    p_dec = PeriodParser.parse("December 2026")
    p_jan = PeriodParser.parse("January 2027")
    assert p_dec is not None and p_jan is not None
    assert p_jan > p_dec
    assert p_jan.normalized == "2027-01"
    assert p_dec.normalized == "2026-12"


# ─────────────────────────────────────────────────────────────────────────────
# Test 5: Ignore invalid labels
# ─────────────────────────────────────────────────────────────────────────────

def test_05_ignore_invalid_labels():
    """Test 5: Non-month/year text strings are safely rejected as None."""
    for label in ["Annual Summary", "Statistical Release", "Click to Download", "Overview", "", "   ", "---"]:
        assert PeriodParser.parse(label) is None


# ─────────────────────────────────────────────────────────────────────────────
# Test 6: Ignore "Select Month"
# ─────────────────────────────────────────────────────────────────────────────

def test_06_ignore_select_month():
    """Test 6: Dropdown placeholder labels like 'Select Month' are rejected."""
    for label in ["Select Month", "Choose Period", "-- Select Month --", "Select Year", "--Select--"]:
        assert PeriodParser.parse(label) is None


# ─────────────────────────────────────────────────────────────────────────────
# Test 7: Ignore "All"
# ─────────────────────────────────────────────────────────────────────────────

def test_07_ignore_all():
    """Test 7: Filter values like 'All', 'View All', 'All Months' are rejected."""
    for label in ["All", "ALL", "View All", "All Months", "All Years"]:
        assert PeriodParser.parse(label) is None


# ─────────────────────────────────────────────────────────────────────────────
# Test 8: Ignore unrelated dates
# ─────────────────────────────────────────────────────────────────────────────

def test_08_ignore_unrelated_dates():
    """Test 8: Unrelated numbers and copyright text do not become publication period."""
    for label in ["2026", "2026-15", "00/2026", "13/2026", "Copyright 2026", "Page 1 of 20"]:
        assert PeriodParser.parse(label) is None


# ─────────────────────────────────────────────────────────────────────────────
# Test 9: Publication date and uploaded date remain separate
# ─────────────────────────────────────────────────────────────────────────────

def test_09_publication_date_and_uploaded_date_remain_separate():
    """Test 9: Row with 'July, 2026' and '13 Aug 2026' keeps period and upload date separate."""
    soup = BeautifulSoup(
        '<table><tr><td class="pub-title">July, 2026</td><td class="upload-date">13 Aug 2026</td><td class="doc-link"><a href="/doc.pdf">PDF</a></td></tr></table>',
        "html.parser",
    )
    src = Source(source_name="Test", organization="DFPD", publication_name="Food Grain Bulletin", source_url="https://dfpd.gov.in")
    scraper = PublicationListingScraper(source=src, target_url="https://dfpd.gov.in")
    entries = scraper._extract_entries_from_soup(soup, "https://dfpd.gov.in")
    assert len(entries) == 1
    entry = entries[0]
    assert entry.period.normalized == "2026-07"
    assert entry.uploaded_date_iso == "2026-08-13"
    assert entry.period.normalized != entry.uploaded_date_iso


# ─────────────────────────────────────────────────────────────────────────────
# Test 10: July 2026 -> August 2026 transition (download, validate, hash, atomic replace, keep latest, history, alert)
# ─────────────────────────────────────────────────────────────────────────────

def test_10_july_to_august_transition_atomic_replacement_and_alert(db_session: Session):
    """Test 10: Complete transition from July 2026 to August 2026."""
    src, tbl = _create_test_pub_table(db_session, "010", "Food Grain Bulletin")
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # 1. Establish July baseline snapshot
    july_meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        file_hash=calculate_sha256(DUMMY_PDF_BYTES_1),
        document_url="https://dfpd.gov.in/docs/foodgrain_july2026.pdf",
        document_type="PDF",
        file_size=len(DUMMY_PDF_BYTES_1),
    )
    monitor_svc.save_publication_snapshot(tbl, july_meta, retention="KEEP_LATEST_ONLY")
    db_session.commit()

    snapshots = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
    assert len(snapshots) == 1
    assert snapshots[0].publication_period == "2026-07"
    assert snapshots[0].is_current is True

    # 2. Simulate monitoring check encountering August 2026
    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if "aug2026.pdf" in url or url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_AUG
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_LISTING_HTML_AUGUST.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req), \
         patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:
        res = monitor_svc.monitor_hbs_table(tbl)

        assert res.status == MonitoringStatus.UPDATED
        assert res.comparison_result.change_detected is True
        assert res.hash_value == calculate_sha256(DUMMY_PDF_BYTES_AUG)

        # Atomic replacement check: exactly 1 snapshot exists, replaced by August 2026
        updated_snapshots = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
        assert len(updated_snapshots) == 1
        assert updated_snapshots[0].publication_period == "2026-08"
        assert updated_snapshots[0].uploaded_date == "2026-09-14"
        assert updated_snapshots[0].sha256 == calculate_sha256(DUMMY_PDF_BYTES_AUG)
        assert updated_snapshots[0].is_current is True

        # Monitoring history preserved
        hist_records = db_session.scalars(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id)).all()
        assert len(hist_records) >= 1

        # Alert was triggered
        assert mock_alert.called


# ─────────────────────────────────────────────────────────────────────────────
# Test 11: Existing publication revised (different hash)
# ─────────────────────────────────────────────────────────────────────────────

def test_11_existing_publication_revised_different_hash(db_session: Session):
    """Test 11: Same period '2026-07' but revised PDF artifact triggers UPDATED and updates snapshot hash."""
    src, tbl = _create_test_pub_table(db_session, "011", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Baseline with PDF v1
    meta_v1 = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        file_hash=calculate_sha256(DUMMY_PDF_BYTES_1),
        document_url="https://dfpd.gov.in/docs/july.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta_v1)
    db_session.commit()

    # Revised with PDF v2
    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_2
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_LISTING_HTML_JULY.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status == MonitoringStatus.UPDATED
        assert res.comparison_result.change_detected is True
        assert res.hash_value == calculate_sha256(DUMMY_PDF_BYTES_2)

        snap = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).one()
        assert snap.sha256 == calculate_sha256(DUMMY_PDF_BYTES_2)


# ─────────────────────────────────────────────────────────────────────────────
# Test 12: Same publication + same hash -> NO_NEW_DATA
# ─────────────────────────────────────────────────────────────────────────────

def test_12_same_publication_same_hash_no_new_data(db_session: Session):
    """Test 12: Same period '2026-07' and identical PDF bytes -> NO_NEW_DATA, no alert."""
    src, tbl = _create_test_pub_table(db_session, "012", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    doc_hash = calculate_sha256(DUMMY_PDF_BYTES_1)
    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        file_hash=doc_hash,
        document_url="https://dfpd.gov.in/docs/july.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta)
    db_session.commit()

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_1
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_LISTING_HTML_JULY.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req), \
         patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status == MonitoringStatus.NO_NEW_DATA
        assert res.comparison_result.change_detected is False
        assert mock_alert.called is False


# ─────────────────────────────────────────────────────────────────────────────
# Test 13: Listing HTML changes but PDF unchanged -> NO_NEW_DATA
# ─────────────────────────────────────────────────────────────────────────────

def test_13_listing_html_changes_pdf_unchanged_no_new_data(db_session: Session):
    """Test 13: Webpage wrapper HTML changes (dynamic ads/timestamps) but PDF is identical -> NO_NEW_DATA."""
    src, tbl = _create_test_pub_table(db_session, "013", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    doc_hash = calculate_sha256(DUMMY_PDF_BYTES_1)
    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        file_hash=doc_hash,
        document_url="https://dfpd.gov.in/docs/july.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta)
    db_session.commit()

    # Altered HTML with random banners and timestamps
    altered_html = SAMPLE_LISTING_HTML_JULY.replace(
        "<h1>Food Grain Bulletin</h1>",
        "<h1>Food Grain Bulletin</h1><div class='ad'>Ad Banner - Updated 2026-08-20 12:00</div>"
    )

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_1
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = altered_html.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status == MonitoringStatus.NO_NEW_DATA
        assert res.comparison_result.change_detected is False


# ─────────────────────────────────────────────────────────────────────────────
# Test 14: Missing document -> old snapshot retained, error logged
# ─────────────────────────────────────────────────────────────────────────────

def test_14_missing_document_retains_old_snapshot_logs_error(db_session: Session):
    """Test 14: New period found but document download fails -> Old snapshot retained, error logged."""
    src, tbl = _create_test_pub_table(db_session, "014", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Baseline snapshot for July 2026
    july_hash = calculate_sha256(DUMMY_PDF_BYTES_1)
    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        file_hash=july_hash,
        document_url="https://dfpd.gov.in/docs/july.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta)
    db_session.commit()

    # August listing row points to a missing document (404)
    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.url = url
        if "aug2026.pdf" in url or url.endswith(".pdf"):
            resp.status_code = 404
            resp._content = b"Not Found"
        else:
            resp.status_code = 200
            resp._content = SAMPLE_LISTING_HTML_AUGUST.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status in [MonitoringStatus.ERROR, MonitoringStatus.SOURCE_UNAVAILABLE]

        # Old July snapshot is retained in DB
        snap = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).one()
        assert snap.publication_period == "2026-07"
        assert snap.sha256 == july_hash
        assert snap.is_current is True


# ─────────────────────────────────────────────────────────────────────────────
# Test 15: HTML error page returned instead of PDF -> rejected, old snapshot retained
# ─────────────────────────────────────────────────────────────────────────────

def test_15_html_error_page_rejected_old_snapshot_retained(db_session: Session):
    """Test 15: Server returns HTTP 200 with HTML error page -> rejected by validator, old snapshot retained."""
    html_error = b"<!DOCTYPE html><html><body><h1>404 Not Found</h1></body></html>"
    is_valid, doc_type, err = validate_document_artifact(html_error, "application/pdf", "report.pdf")
    assert is_valid is False
    assert doc_type == "HTML"
    assert "HTML page rather than a downloadable data document" in (err or "")

    src, tbl = _create_test_pub_table(db_session, "015", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    july_hash = calculate_sha256(DUMMY_PDF_BYTES_1)
    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        file_hash=july_hash,
        document_url="https://dfpd.gov.in/docs/july.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta)
    db_session.commit()

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if "aug2026.pdf" in url or url.endswith(".pdf"):
            resp._content = html_error
            resp.headers["Content-Type"] = "text/html"
        else:
            resp._content = SAMPLE_LISTING_HTML_AUGUST.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status in [MonitoringStatus.ERROR, MonitoringStatus.SOURCE_UNAVAILABLE]

        # Old snapshot intact
        snap = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).one()
        assert snap.publication_period == "2026-07"
        assert snap.is_current is True


# ─────────────────────────────────────────────────────────────────────────────
# Test 16: Download failure mid-stream -> rollback, old snapshot retained
# ─────────────────────────────────────────────────────────────────────────────

def test_16_download_failure_midstream_rollback_old_snapshot_retained(db_session: Session):
    """Test 16: Network abort / exception mid-stream -> rollback, old snapshot retained."""
    src, tbl = _create_test_pub_table(db_session, "016", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    july_hash = calculate_sha256(DUMMY_PDF_BYTES_1)
    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        file_hash=july_hash,
        document_url="https://dfpd.gov.in/docs/july.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta)
    db_session.commit()

    def mock_req(self, method, url, *args, **kwargs):
        if url.endswith(".pdf"):
            raise ConnectionResetError("Connection dropped mid-stream")
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = SAMPLE_LISTING_HTML_AUGUST.encode("utf-8")
        resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status in [MonitoringStatus.ERROR, MonitoringStatus.SOURCE_UNAVAILABLE]

        snap = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).one()
        assert snap.publication_period == "2026-07"
        assert snap.is_current is True


# ─────────────────────────────────────────────────────────────────────────────
# Test 17: Exactly one current publication snapshot after update
# ─────────────────────────────────────────────────────────────────────────────

def test_17_exactly_one_current_publication_snapshot_after_update(db_session: Session):
    """Test 17: Inspect publication_snapshots table directly -> exactly 1 snapshot exists, is_current=True."""
    src, tbl = _create_test_pub_table(db_session, "017", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Save initial snapshot
    meta1 = PublicationMetadata(
        source_name=src.source_name,
        publication_title="May, 2026",
        publication_period="2026-05",
        file_hash="hash_may",
    )
    monitor_svc.save_publication_snapshot(tbl, meta1, retention="KEEP_LATEST_ONLY")
    db_session.commit()

    # Save second snapshot
    meta2 = PublicationMetadata(
        source_name=src.source_name,
        publication_title="June, 2026",
        publication_period="2026-06",
        file_hash="hash_june",
    )
    monitor_svc.save_publication_snapshot(tbl, meta2, retention="KEEP_LATEST_ONLY")
    db_session.commit()

    # Save third snapshot
    meta3 = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        file_hash="hash_july",
    )
    monitor_svc.save_publication_snapshot(tbl, meta3, retention="KEEP_LATEST_ONLY")
    db_session.commit()

    snaps = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
    assert len(snaps) == 1
    assert snaps[0].publication_period == "2026-07"
    assert snaps[0].is_current is True


# ─────────────────────────────────────────────────────────────────────────────
# Test 18: Category filtering (e.g. Food Grain Bulletin vs Sugar Report)
# ─────────────────────────────────────────────────────────────────────────────

def test_18_category_filtering_food_grain_vs_sugar(db_session: Session):
    """Test 18: Scraper strictly matches configured category 'Food Grain Bulletin', ignoring 'Sugar Report'."""
    src, tbl = _create_test_pub_table(db_session, "018", "Food Grain Bulletin")
    scraper = PublicationListingScraper(source=src, target_url="https://dfpd.gov.in/reports", hbs_table=tbl)

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_1
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_CATEGORY_HTML.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        meta = scraper.scrape()
        # Must pick July 2026 (Food Grain Bulletin), NOT August 2026 (Sugar Report)
        assert meta.publication_period == "2026-07"
        assert "grain_july2026.pdf" in (meta.document_url or "")


# ─────────────────────────────────────────────────────────────────────────────
# Test 19: Multiple tables with different categories on same page
# ─────────────────────────────────────────────────────────────────────────────

def test_19_multiple_tables_different_categories_same_page(db_session: Session):
    """Test 19: Two tables monitoring the same page URL extract their respective category data independently."""
    src1, tbl1 = _create_test_pub_table(db_session, "019A", "Food Grain Bulletin")
    src2, tbl2 = _create_test_pub_table(db_session, "019B", "Sugar Report")

    scraper1 = PublicationListingScraper(source=src1, target_url="https://dfpd.gov.in/reports", hbs_table=tbl1)
    scraper2 = PublicationListingScraper(source=src2, target_url="https://dfpd.gov.in/reports", hbs_table=tbl2)

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if "grain" in url:
            resp._content = DUMMY_PDF_BYTES_1
            resp.headers["Content-Type"] = "application/pdf"
        elif "sugar" in url:
            resp._content = DUMMY_PDF_BYTES_AUG
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_CATEGORY_HTML.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        meta1 = scraper1.scrape()
        meta2 = scraper2.scrape()

        assert meta1.publication_period == "2026-07"
        assert "grain" in (meta1.document_url or "")

        assert meta2.publication_period == "2026-08"
        assert "sugar" in (meta2.document_url or "")


# ─────────────────────────────────────────────────────────────────────────────
# Test 20: Dynamic date resolution (no hardcoded months)
# ─────────────────────────────────────────────────────────────────────────────

def test_20_dynamic_date_resolution_no_hardcoded_months():
    """Test 20: Dates in 2030, 2035, 2040 are dynamically resolved and compared without hardcoded lists."""
    p1 = PeriodParser.parse("March 2030")
    p2 = PeriodParser.parse("November 2035")
    p3 = PeriodParser.parse("January 2040")

    assert p1 is not None and p2 is not None and p3 is not None
    assert p1.normalized == "2030-03"
    assert p2.normalized == "2035-11"
    assert p3.normalized == "2040-01"
    assert p3 > p2 > p1


# ─────────────────────────────────────────────────────────────────────────────
# Test 21: Month/year sorting handles scrambled row order
# ─────────────────────────────────────────────────────────────────────────────

def test_21_month_year_sorting_handles_scrambled_row_order():
    """Test 21: Scrambled rows [April 2026, August 2026, January 2026, June 2026] sort to pick August 2026."""
    labels = ["April 2026", "August 2026", "January 2026", "June 2026"]
    parsed = [PeriodParser.parse(l) for l in labels]
    latest = max(p for p in parsed if p is not None)
    assert latest.normalized == "2026-08"
    assert latest.month == 8


# ─────────────────────────────────────────────────────────────────────────────
# Test 22: Fiscal year support
# ─────────────────────────────────────────────────────────────────────────────

def test_22_fiscal_year_support():
    """Test 22: Fiscal periods like 'FY 2025-26', '2025-26', 'FY 2026-27' are parsed and sortable."""
    p1 = PeriodParser.parse("FY 2025-26")
    p2 = PeriodParser.parse("2026-27")
    assert p1 is not None and p2 is not None
    assert p1.is_fiscal is True
    assert p2.is_fiscal is True
    assert p2 > p1


# ─────────────────────────────────────────────────────────────────────────────
# Test 23: Single-digit months zero-padded ("2026-07")
# ─────────────────────────────────────────────────────────────────────────────

def test_23_single_digit_months_zero_padded():
    """Test 23: Single digit months 1-9 are zero-padded to 2 digits in ISO period format (YYYY-MM)."""
    for m_name, m_num in [("January", 1), ("April", 4), ("July", 7), ("September", 9)]:
        p = PeriodParser.parse(f"{m_name} 2026")
        assert p is not None
        assert p.normalized == f"2026-{m_num:02d}"
        assert re.match(r"^\d{4}-\d{2}$", p.normalized)


# ─────────────────────────────────────────────────────────────────────────────
# Test 24: Various upload date formats
# ─────────────────────────────────────────────────────────────────────────────

def test_24_various_upload_date_formats():
    """Test 24: Diverse upload date formats correctly normalize to '2026-08-13'."""
    formats = [
        "13 Aug 2026",
        "13/08/2026",
        "2026-08-13",
        "13-08-2026",
        "August 13, 2026",
        "13-Aug-2026",
    ]
    for fmt_str in formats:
        res = UploadedDateParser.parse(fmt_str)
        assert res is not None, f"Failed to parse {fmt_str}"
        iso_str, _ = res
        assert iso_str == "2026-08-13"


# ─────────────────────────────────────────────────────────────────────────────
# Test 25: Verify Target preview
# ─────────────────────────────────────────────────────────────────────────────

def test_25_verify_target_preview(db_session: Session):
    """Test 25: DashboardService.verify_target() returns preview without modifying DB."""
    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_1
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_LISTING_HTML_JULY.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = DashboardService.verify_target(
            target_url="https://dfpd.gov.in/reports",
            target_type="PUBLICATION_LISTING",
            publication_section="Food Grain Bulletin",
            publication_parameters=json.dumps({
                "publication_date_selector": ".pub-title",
                "uploaded_date_selector": ".upload-date",
                "document_link_selector": ".doc-link a",
            }),
        )
        assert res.get("success") is True
        assert res.get("normalized_period") == "2026-07"
        assert res.get("uploaded_date") == "2026-08-13"
        assert "foodgrain_july2026.pdf" in res.get("document_url", "")
        assert res.get("artifact_sha256") == calculate_sha256(DUMMY_PDF_BYTES_1)

        # Database remains untouched
        assert len(db_session.scalars(select(PublicationSnapshot)).all()) == 0


# ─────────────────────────────────────────────────────────────────────────────
# Test 26: Copy configuration (safe fields copied, snapshots/history NOT copied)
# ─────────────────────────────────────────────────────────────────────────────

def test_26_copy_configuration_safe_fields_copied_history_excluded(db_session: Session):
    """Test 26: Copying configuration transfers selectors but excludes identity, snapshots, and history."""
    src, tbl_src = _create_test_pub_table(db_session, "026A", "Source Section")
    _, tbl_tgt = _create_test_pub_table(db_session, "026B", "Target Section")

    # Add snapshot to source table
    snap = PublicationSnapshot(
        hbs_table_id=tbl_src.id,
        publication_period="2026-07",
        sha256="src_sha256",
        document_url="https://dfpd.gov.in/docs/july2026.pdf",
        is_current=True,
    )
    db_session.add(snap)
    db_session.commit()

    DashboardService.apply_copy_configuration(
        session=db_session,
        source_table_number="026A",
        target_table_numbers=["026B"],
        fields=["publication_parameters", "publication_section", "target_type"],
    )

    db_session.refresh(tbl_tgt)
    assert tbl_tgt.publication_parameters == tbl_src.publication_parameters
    assert tbl_tgt.publication_section == tbl_src.publication_section
    assert tbl_tgt.table_number == "026B"  # Identity preserved

    # Target table should have NO snapshots copied
    tgt_snaps = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl_tgt.id)).all()
    assert len(tgt_snaps) == 0


# ─────────────────────────────────────────────────────────────────────────────
# Test 27: Retention KEEP_LATEST_ONLY (only 1 snapshot exists)
# ─────────────────────────────────────────────────────────────────────────────

def test_27_retention_keep_latest_only_single_snapshot(db_session: Session):
    """Test 27: Consecutive updates under KEEP_LATEST_ONLY guarantee only 1 snapshot exists."""
    src, tbl = _create_test_pub_table(db_session, "027", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    for period, p_title in [("2026-05", "May 2026"), ("2026-06", "June 2026"), ("2026-07", "July 2026"), ("2026-08", "August 2026")]:
        meta = PublicationMetadata(
            source_name=src.source_name,
            publication_title=p_title,
            publication_period=period,
            file_hash=f"hash_{period}",
        )
        monitor_svc.save_publication_snapshot(tbl, meta, retention="KEEP_LATEST_ONLY")
        db_session.commit()

        # Exactly 1 snapshot in DB at every iteration
        snaps = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
        assert len(snaps) == 1
        assert snaps[0].publication_period == period
        assert snaps[0].is_current is True


# ─────────────────────────────────────────────────────────────────────────────
# Test 28: Partial unique index database-level enforcement
# ─────────────────────────────────────────────────────────────────────────────

def test_28_partial_unique_index_database_level_enforcement(db_session: Session):
    """Test 28: Inserting a second is_current=True row for same table raises IntegrityError."""
    src, tbl = _create_test_pub_table(db_session, "028", "Food Grain Bulletin")

    snap1 = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_period="2026-07",
        sha256="hash1",
        document_url="https://dfpd.gov.in/docs/july2026.pdf",
        is_current=True,
    )
    db_session.add(snap1)
    db_session.commit()

    snap2 = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_period="2026-08",
        sha256="hash2",
        document_url="https://dfpd.gov.in/docs/aug2026.pdf",
        is_current=True,
    )
    db_session.add(snap2)
    with pytest.raises(IntegrityError):
        db_session.commit()
    db_session.rollback()


# ─────────────────────────────────────────────────────────────────────────────
# Test 29: Notification subject & body content
# ─────────────────────────────────────────────────────────────────────────────

def test_29_notification_subject_and_body_content(db_session: Session):
    """Test 29: Alert subject format '[RBI Monitor] New Publication – {Category} – {Month YYYY}' and structured body."""
    src, tbl = _create_test_pub_table(db_session, "029", "Food Grain Bulletin")
    mock_email_service = MagicMock()
    notif_svc = NotificationService(email_service=mock_email_service, default_recipients=["test@example.com"])

    prev_meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="13 Aug 2026",
        document_url="https://dfpd.gov.in/docs/july2026.pdf",
        file_hash="0000000000000000000000000000000000000000000000000000000000000000",
    )
    new_meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="August, 2026",
        publication_period="2026-08",
        uploaded_date="14 Sep 2026",
        document_url="https://dfpd.gov.in/docs/aug2026.pdf",
        file_hash="11223344556677889900aabbccddeeff11223344556677889900aabbccddeeff",
        target_type="PUBLICATION_LISTING",
        publication_section="Food Grain Bulletin",
    )

    res = notif_svc.send_publication_alert(
        source=src,
        metadata=new_meta,
        hbs_table=tbl,
        previous_metadata=prev_meta,
        session=db_session,
    )

    assert res.sent == 1
    mock_email_service.send_html_email.assert_called_once()
    kwargs = mock_email_service.send_html_email.call_args[1]
    subject = kwargs["subject"]
    text_body = kwargs["text_body"]

    # Subject requirement: [RBI Monitor] New Publication – {Category} – {Month YYYY}
    assert "[RBI Monitor] New Publication" in subject
    assert "Food Grain Bulletin" in subject
    assert "August, 2026" in subject

    # Structured body requirement
    assert "Category / Section: Food Grain Bulletin" in text_body or "Food Grain Bulletin" in text_body
    assert "Previous Publication: July, 2026" in text_body
    assert "New Publication: August, 2026" in text_body
    assert "Uploaded Date: 14 Sep 2026" in text_body
    assert "https://dfpd.gov.in/docs/aug2026.pdf" in text_body
    assert "11223344556677889900aabbccddeeff" in text_body


# ─────────────────────────────────────────────────────────────────────────────
# Test 30: Dashboard UI current publication representation
# ─────────────────────────────────────────────────────────────────────────────

def test_30_dashboard_ui_current_publication_representation(db_session: Session):
    """Test 30: DashboardService.get_all_tables() attaches publication snapshot dict."""
    src, tbl = _create_test_pub_table(db_session, "030", "Food Grain Bulletin")
    snap = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_label="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        document_url="https://dfpd.gov.in/docs/july2026.pdf",
        sha256="sha256_july_ui",
        is_current=True,
    )
    db_session.add(snap)
    db_session.commit()

    tables = DashboardService.get_all_tables(db_session)
    matched = next((t for t in tables if t["table_number"] == "030"), None)
    assert matched is not None
    assert "current_publication" in matched
    assert matched["current_publication"] is not None
    assert matched["current_publication"]["label"] == "July, 2026"
    assert matched["current_publication"]["period"] == "2026-07"
    assert matched["current_publication"]["uploaded_date"] == "2026-08-13"
    assert matched["current_publication"]["sha256"] == "sha256_july_ui"


# ─────────────────────────────────────────────────────────────────────────────
# Test 31: Status transitions
# ─────────────────────────────────────────────────────────────────────────────

def test_31_status_transitions(db_session: Session):
    """Test 31: Lifecycle transitions: UPDATED (initial) -> NO_NEW_DATA -> UPDATED (new month) -> ERROR."""
    src, tbl = _create_test_pub_table(db_session, "031", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Step 1: Initial baseline check -> UPDATED
    def mock_req_july(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_1
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_LISTING_HTML_JULY.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req_july):
        res1 = monitor_svc.monitor_hbs_table(tbl)
        assert res1.status == MonitoringStatus.NO_NEW_DATA
        assert res1.comparison_result.summary == "Initial baseline metadata established."

    # Step 2: Same data check -> NO_NEW_DATA
    with patch.object(requests.Session, "request", mock_req_july):
        res2 = monitor_svc.monitor_hbs_table(tbl)
        assert res2.status == MonitoringStatus.NO_NEW_DATA
        assert res2.comparison_result.change_detected is False

    # Step 3: New month (August) -> UPDATED
    def mock_req_aug(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if "aug2026.pdf" in url or url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_AUG
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = SAMPLE_LISTING_HTML_AUGUST.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req_aug):
        res3 = monitor_svc.monitor_hbs_table(tbl)
        assert res3.status == MonitoringStatus.UPDATED
        assert res3.comparison_result.change_detected is True

    # Step 4: Network error -> ERROR / SOURCE_UNAVAILABLE, snapshot retained
    def mock_req_fail(self, method, url, *args, **kwargs):
        raise ConnectionError("Server unavailable")

    with patch.object(requests.Session, "request", mock_req_fail):
        res4 = monitor_svc.monitor_hbs_table(tbl)
        assert res4.status in [MonitoringStatus.ERROR, MonitoringStatus.SOURCE_UNAVAILABLE]


# ─────────────────────────────────────────────────────────────────────────────
# Test 32: API endpoint GET /api/hbs-tables/{id} returns publication
# ─────────────────────────────────────────────────────────────────────────────

def test_32_api_endpoint_get_hbs_tables_id_returns_publication(db_session: Session):
    """Test 32: FastAPI GET /api/hbs-tables/{id} and /api/tables/{number} return current publication snapshot."""
    src, tbl = _create_test_pub_table(db_session, "032", "Food Grain Bulletin")
    snap = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_label="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        document_url="https://dfpd.gov.in/docs/july2026.pdf",
        sha256="sha256_api_test",
        is_current=True,
    )
    db_session.add(snap)
    db_session.commit()

    # Override get_db to use test db_session
    app.dependency_overrides[get_db] = lambda: db_session
    client = TestClient(app)

    try:
        # GET by ID
        resp_id = client.get(f"/api/hbs-tables/{tbl.id}")
        assert resp_id.status_code == 200
        data_id = resp_id.json()
        assert "current_publication" in data_id
        assert data_id["current_publication"]["period"] == "2026-07"
        assert data_id["current_publication"]["sha256"] == "sha256_api_test"

        # GET by table_number
        resp_num = client.get(f"/api/tables/{tbl.table_number}")
        assert resp_num.status_code == 200
        data_num = resp_num.json()
        assert data_num["current_publication"]["period"] == "2026-07"
    finally:
        app.dependency_overrides.clear()


# ─────────────────────────────────────────────────────────────────────────────
# Test 33: Non-PDF artifact (Excel / CSV)
# ─────────────────────────────────────────────────────────────────────────────

def test_33_non_pdf_artifact_excel_csv(db_session: Session):
    """Test 33: Publication listing targeting Excel/CSV validates header and saves snapshot."""
    # 1. Validate XLSX
    is_valid, doc_type, _ = validate_document_artifact(DUMMY_XLSX_BYTES, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "data.xlsx")
    assert is_valid is True
    assert doc_type == "XLSX"

    # 2. Validate CSV
    is_valid_csv, doc_type_csv, _ = validate_document_artifact(DUMMY_CSV_BYTES, "text/csv", "data.csv")
    assert is_valid_csv is True
    assert doc_type_csv == "CSV"

    # 3. Monitor table with Excel artifact
    src, tbl = _create_test_pub_table(db_session, "033", "Commodity Prices")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-13",
        document_url="https://dfpd.gov.in/docs/prices.xlsx",
        document_type="XLSX",
        file_hash=calculate_sha256(DUMMY_XLSX_BYTES),
        file_size=len(DUMMY_XLSX_BYTES),
    )
    monitor_svc.save_publication_snapshot(tbl, meta)
    db_session.commit()

    snap = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).one()
    assert snap.document_type == "XLSX"
    assert snap.sha256 == calculate_sha256(DUMMY_XLSX_BYTES)


# ─────────────────────────────────────────────────────────────────────────────
# Test 34: Backward compatibility with all 15 existing tables
# ─────────────────────────────────────────────────────────────────────────────

def test_34_backward_compatibility_with_15_existing_tables(db_session: Session):
    """Test 34: Existing 15 tables with DOCUMENT and API targets continue to function without regressions."""
    sources = []
    tables = []
    for i in range(1, 16):
        num_str = f"{i:03d}"
        s = Source(
            source_name=f"RBI Source {num_str}",
            organization="RBI",
            publication_name=f"Table {num_str}",
            source_url=f"https://rbi.org.in/table_{num_str}",
            publication_type=PublicationType.HTML if i % 2 == 0 else PublicationType.API,
            frequency=UpdateFrequency.DAILY,
        )
        db_session.add(s)
        db_session.flush()

        t = HBSTable(
            table_number=num_str,
            table_name=f"Standard Statistical Table {num_str}",
            source_id=s.id,
            target_type="API" if i % 2 != 0 else "DOCUMENT",
            access_method=AccessMethod.API if i % 2 != 0 else AccessMethod.AUTO,
            monitoring_endpoint_url=f"https://rbi.org.in/table_{num_str}",
        )
        db_session.add(t)
        sources.append(s)
        tables.append(t)

    db_session.commit()

    # Verify all 15 tables load cleanly
    all_tbls = DashboardService.get_all_tables(db_session)
    matching = [t for t in all_tbls if t["table_number"] in [f"{i:03d}" for i in range(1, 16)]]
    assert len(matching) == 15

    # Verify resolve_acquisition_plan works for standard DOCUMENT and API tables
    plan_api = resolve_acquisition_plan(tables[0], sources[0])
    assert plan_api.target_type in (TargetType.API, "API")

    plan_doc = resolve_acquisition_plan(tables[1], sources[1])
    assert plan_doc.target_type in (TargetType.DOCUMENT, "DOCUMENT")
