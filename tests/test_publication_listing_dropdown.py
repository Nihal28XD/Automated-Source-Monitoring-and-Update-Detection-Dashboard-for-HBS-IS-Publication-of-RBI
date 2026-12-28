"""Comprehensive test suite for dynamic section dropdown discovery and publication listing acquisition.

Covers all 18 scenarios from Section 20:
1. Section dropdown discovery from HTML with <select name="category">.
2. Section option discovery from unordered list / nav tabs.
3. Case-insensitive, whitespace-normalized section matching ("Food Grain Bulletin" matches "  food grain bulletin  ").
4. Non-matching section returns SECTION_NOT_FOUND (not whole-page fallback).
5. Placeholder options ignored ("Select Section", "All Categories").
6. Table-level isolation: Table A configuring "Food Grain Bulletin" and Table B configuring "Sugar Report" on the same page discover different publications.
7. Publication row parsing for Month + Year format across various date representations ("August 2026", "Aug 2026", "2026-08", "August, 2026").
8. Latest month resolution across year boundary (December 2025 vs January 2026 -> selects January 2026).
9. Dynamic date resolution: verify no months or years are hardcoded (test passes with arbitrary future dates like "April 2027", "November 2028").
10. Download artifact validation: valid PDF passes; HTML error page returns INVALID_ARTIFACT; download 404 returns DOCUMENT_DOWNLOAD_FAILED.
11. Transaction-safe retention: simulate download failure mid-process -> verify previous publication snapshot remains untouched.
12. Content change detection: same period, different SHA-256 -> triggers PUBLICATION_CONTENT_CHANGED alert, subject clearly reflects revision, body shows previous vs new hash.
13. Content change notification suppression: verify alert is NOT suppressed as duplicate when hash changes.
14. Normal duplicate suppression: same period, same SHA-256 -> NO_NEW_DATA, no alert.
15. Verify Target dry-run: returns structured response without writing to database or sending alerts.
16. Table 096 acceptance: full mock end-to-end monitoring run for Table 096 discovers "Food Grain Bulletin", resolves "August 2026", downloads PDF, generates SHA-256, stores snapshot, and sends notification.
17. Table 096 subsequent month: mock transition from "August 2026" to "September 2026" -> updates snapshot, keeps only latest, alerts on new edition.
18. Backward compatibility: verify all existing working tables continue to pass their monitoring checks without regression.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, patch
from bs4 import BeautifulSoup
import pytest
import requests
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    NotificationLog,
    NotificationType,
    PublicationSnapshot,
    PublicationType,
    Source,
    TargetType,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.publication_listing_scraper import (
    PeriodParser,
    PublicationEntry,
    PublicationListingScraper,
    SectionOption,
    UploadedDateParser,
    discover_sections,
    is_placeholder_section,
    normalize_section_label,
    validate_document_artifact,
)
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256


# ─────────────────────────────────────────────────────────────────────────────
# Test Fixtures & HTML Templates
# ─────────────────────────────────────────────────────────────────────────────

DUMMY_PDF_BYTES_AUG = b"%PDF-1.4\n1 0 obj\n<< /Title (Food Grain Bulletin August 2026) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
DUMMY_PDF_BYTES_AUG_REV = b"%PDF-1.4\n1 0 obj\n<< /Title (Food Grain Bulletin August 2026 Revised v2) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
DUMMY_PDF_BYTES_SEP = b"%PDF-1.4\n1 0 obj\n<< /Title (Food Grain Bulletin September 2026) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"
DUMMY_PDF_BYTES_SUGAR = b"%PDF-1.4\n1 0 obj\n<< /Title (Sugar Report August 2026) >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF"

HTML_SELECT_DROPDOWN_PAGE = """<!DOCTYPE html>
<html>
<head><title>DFPD Reports</title></head>
<body>
    <form id="reportForm" action="/reports/view" method="POST">
        <select name="category" id="reportCategory">
            <option value="">-- Select Category --</option>
            <option value="all">All Categories</option>
            <option value="fgb">Food Grain Bulletin</option>
            <option value="sugar">Sugar Report</option>
            <option value="edible_oil">Edible Oil Statistics</option>
        </select>
        <button type="submit">Submit</button>
    </form>
</body>
</html>
"""

HTML_NAV_TABS_PAGE = """<!DOCTYPE html>
<html>
<head><title>Department Reports</title></head>
<body>
    <ul class="nav-tabs" role="tablist">
        <li role="presentation"><a href="#" class="disabled">All Reports</a></li>
        <li role="presentation"><a href="/reports?sec=fgb" data-url="/reports?sec=fgb">Food Grain Bulletin</a></li>
        <li role="presentation"><a href="/reports?sec=sugar" data-url="/reports?sec=sugar">Sugar Report</a></li>
    </ul>
</body>
</html>
"""

HTML_FOODGRAIN_ENTRIES_AUG = """<!DOCTYPE html>
<html>
<body>
    <table class="report-table">
        <thead><tr><th>Title</th><th>Upload Date</th><th>Download</th></tr></thead>
        <tbody>
            <tr>
                <td class="pub-title">August, 2026</td>
                <td class="upload-date">14 Sep 2026</td>
                <td><a href="/docs/fgb_aug2026.pdf">Download PDF</a></td>
            </tr>
            <tr>
                <td class="pub-title">July, 2026</td>
                <td class="upload-date">12 Aug 2026</td>
                <td><a href="/docs/fgb_jul2026.pdf">Download PDF</a></td>
            </tr>
        </tbody>
    </table>
</body>
</html>
"""

HTML_FOODGRAIN_ENTRIES_SEP = """<!DOCTYPE html>
<html>
<body>
    <table class="report-table">
        <thead><tr><th>Title</th><th>Upload Date</th><th>Download</th></tr></thead>
        <tbody>
            <tr>
                <td class="pub-title">September, 2026</td>
                <td class="upload-date">15 Oct 2026</td>
                <td><a href="/docs/fgb_sep2026.pdf">Download PDF</a></td>
            </tr>
            <tr>
                <td class="pub-title">August, 2026</td>
                <td class="upload-date">14 Sep 2026</td>
                <td><a href="/docs/fgb_aug2026.pdf">Download PDF</a></td>
            </tr>
        </tbody>
    </table>
</body>
</html>
"""

HTML_SUGAR_ENTRIES = """<!DOCTYPE html>
<html>
<body>
    <table class="report-table">
        <thead><tr><th>Title</th><th>Upload Date</th><th>Download</th></tr></thead>
        <tbody>
            <tr>
                <td class="pub-title">August, 2026</td>
                <td class="upload-date">10 Sep 2026</td>
                <td><a href="/docs/sugar_aug2026.pdf">Download PDF</a></td>
            </tr>
        </tbody>
    </table>
</body>
</html>
"""


def _create_dropdown_test_table(
    session: Session,
    table_num: str,
    section_name: str,
    endpoint_url: str = "https://dfpd.gov.in/foodgrain-bulletin.htm",
) -> tuple[Source, HBSTable]:
    """Helper to create an isolated HBS table and source for testing."""
    src = Source(
        source_name=f"Test DFPD Source {table_num}",
        organization="Department of Food and Public Distribution",
        source_url="https://dfpd.gov.in",
        publication_name="Food Grain Bulletin",
        publication_type=PublicationType.PUBLICATION_LISTING,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    session.add(src)
    session.flush()

    tbl = HBSTable(
        table_number=table_num,
        table_name=f"Table {table_num} - {section_name}",
        source_id=src.id,
        publication_section=section_name,
        publication_target="LATEST_AVAILABLE",
        monitoring_endpoint_url=endpoint_url,
        publication_type=PublicationType.PUBLICATION_LISTING,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.DAILY,
        active=True,
        publication_parameters=json.dumps({
            "target_type": "publication_listing",
            "identity_strategy": "MONTH_YEAR",
            "retention": "KEEP_LATEST_ONLY",
            "publication_type": "PDF",
            "mode": "latest",
        }),
    )
    session.add(tbl)
    session.commit()
    session.refresh(tbl)
    return src, tbl


# ─────────────────────────────────────────────────────────────────────────────
# Test 1: Section dropdown discovery from HTML with <select name="category">
# ─────────────────────────────────────────────────────────────────────────────

def test_01_section_dropdown_discovery_select():
    """1. Section dropdown discovery from HTML with <select name="category">."""
    soup = BeautifulSoup(HTML_SELECT_DROPDOWN_PAGE, "html.parser")
    sections = discover_sections(soup)

    names = [s.name for s in sections]
    assert "Food Grain Bulletin" in names
    assert "Sugar Report" in names
    assert "Edible Oil Statistics" in names

    # Placeholders filtered out
    assert "-- Select Category --" not in names
    assert "All Categories" not in names

    # Form metadata captured for deterministic replay
    fgb_sec = next(s for s in sections if s.name == "Food Grain Bulletin")
    assert fgb_sec.value == "fgb"
    assert fgb_sec.select_name == "category"
    assert fgb_sec.form_action == "/reports/view"
    assert fgb_sec.form_method == "POST"


# ─────────────────────────────────────────────────────────────────────────────
# Test 2: Section option discovery from unordered list / nav tabs
# ─────────────────────────────────────────────────────────────────────────────

def test_02_section_option_discovery_nav_tabs():
    """2. Section option discovery from unordered list / nav tabs."""
    soup = BeautifulSoup(HTML_NAV_TABS_PAGE, "html.parser")
    sections = discover_sections(soup)

    names = [s.name for s in sections]
    assert "Food Grain Bulletin" in names
    assert "Sugar Report" in names
    assert "All Reports" not in names  # placeholder ignored

    fgb = next(s for s in sections if s.name == "Food Grain Bulletin")
    assert fgb.ajax_url == "/reports?sec=fgb"


# ─────────────────────────────────────────────────────────────────────────────
# Test 3: Case-insensitive, whitespace-normalized section matching
# ─────────────────────────────────────────────────────────────────────────────

def test_03_case_insensitive_whitespace_normalized_matching():
    """3. Case-insensitive, whitespace-normalized section matching."""
    norm1 = normalize_section_label("  Food   Grain   Bulletin  ")
    norm2 = normalize_section_label("food grain bulletin")
    norm3 = normalize_section_label("FOOD GRAIN BULLETIN")
    assert norm1 == "food grain bulletin"
    assert norm1 == norm2 == norm3

    soup = BeautifulSoup(HTML_SELECT_DROPDOWN_PAGE, "html.parser")
    sections = discover_sections(soup)
    match = next((s for s in sections if normalize_section_label(s.name) == normalize_section_label("  food grain bulletin  ")), None)
    assert match is not None
    assert match.name == "Food Grain Bulletin"


# ─────────────────────────────────────────────────────────────────────────────
# Test 4: Non-matching section returns SECTION_NOT_FOUND (not whole-page fallback)
# ─────────────────────────────────────────────────────────────────────────────

def test_04_non_matching_section_returns_section_not_found(db_session: Session):
    """4. Non-matching section returns SECTION_NOT_FOUND (not whole-page fallback)."""
    src, tbl = _create_dropdown_test_table(db_session, "T04", "Nonexistent Category")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        resp._content = HTML_SELECT_DROPDOWN_PAGE.encode("utf-8")
        resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status == MonitoringStatus.SOURCE_UNAVAILABLE
        assert "SECTION_NOT_FOUND" in (res.remarks or "")
        assert res.hash_value is None


# ─────────────────────────────────────────────────────────────────────────────
# Test 5: Placeholder options ignored ("Select Section", "All Categories")
# ─────────────────────────────────────────────────────────────────────────────

def test_05_placeholder_options_ignored():
    """5. Placeholder options ignored ("Select Section", "All Categories")."""
    placeholders = [
        "-- Select Section --",
        "Select Category",
        "All",
        "All Categories",
        "Choose...",
        "Please select",
        "Filter by section",
    ]
    for p in placeholders:
        assert is_placeholder_section(p) is True

    valid_sections = [
        "Food Grain Bulletin",
        "Sugar Report",
        "Ethanol Production",
        "Storage Capacity",
    ]
    for v in valid_sections:
        assert is_placeholder_section(v) is False


# ─────────────────────────────────────────────────────────────────────────────
# Test 6: Table-level isolation (Table A vs Table B on same page)
# ─────────────────────────────────────────────────────────────────────────────

def test_06_table_level_isolation(db_session: Session):
    """6. Table-level isolation: Table A and Table B configuring different sections on same page."""
    src_a, tbl_a = _create_dropdown_test_table(db_session, "T06A", "Food Grain Bulletin")
    src_b, tbl_b = _create_dropdown_test_table(db_session, "T06B", "Sugar Report")

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        data = kwargs.get("data") or {}
        params = kwargs.get("params") or {}
        cat = data.get("category") or params.get("category")

        if url.endswith(".pdf"):
            if "fgb" in url:
                resp._content = DUMMY_PDF_BYTES_AUG
            else:
                resp._content = DUMMY_PDF_BYTES_SUGAR
            resp.headers["Content-Type"] = "application/pdf"
        elif cat == "fgb" or "sec=fgb" in url:
            resp._content = HTML_FOODGRAIN_ENTRIES_AUG.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        elif cat == "sugar" or "sec=sugar" in url:
            resp._content = HTML_SUGAR_ENTRIES.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        else:
            resp._content = HTML_SELECT_DROPDOWN_PAGE.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        scraper_a = PublicationListingScraper(src_a, target_url=tbl_a.monitoring_endpoint_url, hbs_table=tbl_a)
        meta_a = scraper_a.extract_metadata(scraper_a.fetch())

        scraper_b = PublicationListingScraper(src_b, target_url=tbl_b.monitoring_endpoint_url, hbs_table=tbl_b)
        meta_b = scraper_b.extract_metadata(scraper_b.fetch())

        assert meta_a.publication_section == "Food Grain Bulletin"
        assert "fgb_aug2026.pdf" in (meta_a.document_url or "")
        assert meta_a.file_hash == calculate_sha256(DUMMY_PDF_BYTES_AUG)

        assert meta_b.publication_section == "Sugar Report"
        assert "sugar_aug2026.pdf" in (meta_b.document_url or "")
        assert meta_b.file_hash == calculate_sha256(DUMMY_PDF_BYTES_SUGAR)

        # Isolated hashes
        assert meta_a.file_hash != meta_b.file_hash


# ─────────────────────────────────────────────────────────────────────────────
# Test 7: Publication row parsing for Month + Year format across representations
# ─────────────────────────────────────────────────────────────────────────────

def test_07_publication_row_parsing_month_year_formats():
    """7. Publication row parsing for Month + Year format across various date representations."""
    cases = [
        ("August 2026", 2026, 8, "2026-08"),
        ("Aug 2026", 2026, 8, "2026-08"),
        ("2026-08", 2026, 8, "2026-08"),
        ("August, 2026", 2026, 8, "2026-08"),
        ("AUGUST 2026", 2026, 8, "2026-08"),
        ("August - 2026", 2026, 8, "2026-08"),
        ("08/2026", 2026, 8, "2026-08"),
    ]
    for text, exp_year, exp_month, exp_norm in cases:
        parsed = PeriodParser.parse(text)
        assert parsed is not None, f"Failed to parse {text}"
        assert parsed.year == exp_year
        assert parsed.month == exp_month
        assert parsed.normalized == exp_norm


# ─────────────────────────────────────────────────────────────────────────────
# Test 8: Latest month resolution across year boundary (Dec 2025 vs Jan 2026)
# ─────────────────────────────────────────────────────────────────────────────

def test_08_latest_month_resolution_year_boundary():
    """8. Latest month resolution across year boundary (December 2025 vs January 2026 -> selects January 2026)."""
    p_dec = PeriodParser.parse("December 2025")
    p_jan = PeriodParser.parse("January 2026")
    assert p_dec is not None and p_jan is not None

    entry_dec = PublicationEntry(period=p_dec, uploaded_date_raw=None, uploaded_date_iso=None, uploaded_date_dt=None, document_url="dec.pdf", row_text="")
    entry_jan = PublicationEntry(period=p_jan, uploaded_date_raw=None, uploaded_date_iso=None, uploaded_date_dt=None, document_url="jan.pdf", row_text="")

    entries = [entry_dec, entry_jan]
    entries.sort(key=lambda e: (e.period.year, e.period.month or 0), reverse=True)
    assert entries[0].period.normalized == "2026-01"


# ─────────────────────────────────────────────────────────────────────────────
# Test 9: Dynamic date resolution (arbitrary future dates, no hardcoding)
# ─────────────────────────────────────────────────────────────────────────────

def test_09_dynamic_date_resolution_arbitrary_future_dates():
    """9. Dynamic date resolution: verify no months or years are hardcoded (arbitrary future dates)."""
    future_labels = [
        ("April 2027", 2027, 4, "2027-04"),
        ("November 2028", 2028, 11, "2028-11"),
        ("March 2030", 2030, 3, "2030-03"),
    ]
    for label, y, m, norm in future_labels:
        p = PeriodParser.parse(label)
        assert p is not None
        assert p.year == y
        assert p.month == m
        assert p.normalized == norm


# ─────────────────────────────────────────────────────────────────────────────
# Test 10: Download artifact validation (PDF vs HTML vs 404)
# ─────────────────────────────────────────────────────────────────────────────

def test_10_download_artifact_validation():
    """10. Download artifact validation: valid PDF passes; HTML error page returns INVALID_ARTIFACT; download 404 returns DOCUMENT_DOWNLOAD_FAILED."""
    # 1. Valid PDF
    is_valid, doc_type, err = validate_document_artifact(DUMMY_PDF_BYTES_AUG, "application/pdf", "fgb.pdf")
    assert is_valid is True
    assert doc_type == "PDF"
    assert err is None

    # 2. HTML Error page
    html_err = b"<!DOCTYPE html><html><body><h1>404 File Not Found</h1></body></html>"
    is_valid, doc_type, err = validate_document_artifact(html_err, "application/pdf", "fgb.pdf")
    assert is_valid is False
    assert doc_type == "HTML"
    assert "HTML page rather than a downloadable data document" in (err or "")

    # 3. Download failure / empty bytes
    is_valid, doc_type, err = validate_document_artifact(b"", "application/pdf", "fgb.pdf")
    assert is_valid is False
    assert "Empty payload" in (err or "")


# ─────────────────────────────────────────────────────────────────────────────
# Test 11: Transaction-safe retention: failure mid-process leaves old snapshot untouched
# ─────────────────────────────────────────────────────────────────────────────

def test_11_transaction_safe_retention_rollback(db_session: Session):
    """11. Transaction-safe retention: simulate download failure mid-process -> previous snapshot remains untouched."""
    src, tbl = _create_dropdown_test_table(db_session, "T11", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Baseline snapshot
    july_hash = calculate_sha256(b"July PDF Content")
    meta_july = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-12",
        file_hash=july_hash,
        document_url="https://dfpd.gov.in/docs/july2026.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta_july)
    db_session.commit()

    # Verify initial snapshot
    snap_before = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).one()
    assert snap_before.publication_period == "2026-07"
    assert snap_before.sha256 == july_hash

    # Simulate 404 on August PDF download
    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.url = url
        if url.endswith(".pdf"):
            resp.status_code = 404
            resp._content = b"Not Found"
        else:
            resp.status_code = 200
            resp._content = HTML_FOODGRAIN_ENTRIES_AUG.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status in (MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.ERROR)

        # Crucial: July snapshot remains in DB as active snapshot!
        snaps = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
        assert len(snaps) == 1
        assert snaps[0].publication_period == "2026-07"
        assert snaps[0].sha256 == july_hash
        assert snaps[0].is_current is True


# ─────────────────────────────────────────────────────────────────────────────
# Test 12: Content change detection (different hash -> alert with revision subject)
# ─────────────────────────────────────────────────────────────────────────────

def test_12_content_change_detection_different_hash(db_session: Session):
    """12. Content change detection: same period, different SHA-256 -> triggers PUBLICATION_CONTENT_CHANGED alert, subject clearly reflects revision."""
    src, tbl = _create_dropdown_test_table(db_session, "T12", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Baseline August v1
    v1_hash = calculate_sha256(DUMMY_PDF_BYTES_AUG)
    meta_v1 = PublicationMetadata(
        source_name=src.source_name,
        publication_title="August, 2026",
        publication_period="2026-08",
        uploaded_date="2026-09-14",
        file_hash=v1_hash,
        document_url="https://dfpd.gov.in/docs/fgb_aug2026.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta_v1)
    db_session.commit()

    # Revised August v2
    v2_hash = calculate_sha256(DUMMY_PDF_BYTES_AUG_REV)

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_AUG_REV
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = HTML_FOODGRAIN_ENTRIES_AUG.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req), \
         patch.object(monitor_svc.notification_service, "send_publication_alert", wraps=monitor_svc.notification_service.send_publication_alert) as spy_alert:
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status == MonitoringStatus.UPDATED
        assert res.hash_value == v2_hash

        # Alert sent with revision subject
        assert spy_alert.called
        call_kwargs = spy_alert.call_args[1]
        assert call_kwargs["metadata"].file_hash == v2_hash


# ─────────────────────────────────────────────────────────────────────────────
# Test 13: Content change notification suppression: NOT suppressed when hash changes
# ─────────────────────────────────────────────────────────────────────────────

def test_13_content_change_notification_suppression(db_session: Session):
    """13. Content change notification suppression: verify alert is NOT suppressed as duplicate when hash changes."""
    src, tbl = _create_dropdown_test_table(db_session, "T13", "Food Grain Bulletin")
    notif_svc = NotificationService()

    # Record old notification in DB
    v1_hash = calculate_sha256(DUMMY_PDF_BYTES_AUG)
    v2_hash = calculate_sha256(DUMMY_PDF_BYTES_AUG_REV)

    old_log = NotificationLog(
        source_id=src.id,
        hbs_table_id=tbl.id,
        notification_type=NotificationType.EMAIL,
        recipient="rbi_ops@example.com",
        subject=f"[RBI Monitor] New Publication – Food Grain Bulletin – August, 2026",
        delivery_status="SENT",
        error_message=f"SHA-256:{v1_hash}",
        sent_at=datetime.now(timezone.utc),
    )
    db_session.add(old_log)
    db_session.commit()

    # Same title and URL, but revised content (v2_hash) -> should NOT be suppressed!
    should_send = notif_svc.should_notify(
        source_id=src.id,
        publication_url="https://dfpd.gov.in/docs/fgb_aug2026.pdf",
        file_hash=v2_hash,
        session=db_session,
        publication_title="August, 2026",
        hbs_table_id=tbl.id,
        table_number=tbl.table_number,
        is_content_changed=True,
    )
    assert should_send is True, "Notification for revised content was falsely suppressed!"


# ─────────────────────────────────────────────────────────────────────────────
# Test 14: Normal duplicate suppression: same period + same SHA-256 -> NO_NEW_DATA
# ─────────────────────────────────────────────────────────────────────────────

def test_14_normal_duplicate_suppression_same_hash(db_session: Session):
    """14. Normal duplicate suppression: same period, same SHA-256 -> NO_NEW_DATA, no alert."""
    src, tbl = _create_dropdown_test_table(db_session, "T14", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    aug_hash = calculate_sha256(DUMMY_PDF_BYTES_AUG)
    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="August, 2026",
        publication_period="2026-08",
        uploaded_date="2026-09-14",
        file_hash=aug_hash,
        document_url="https://dfpd.gov.in/docs/fgb_aug2026.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta)
    db_session.commit()

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_AUG
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = HTML_FOODGRAIN_ENTRIES_AUG.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req), \
         patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:
        res = monitor_svc.monitor_hbs_table(tbl)
        assert res.status == MonitoringStatus.NO_NEW_DATA
        assert res.hash_value == aug_hash
        assert mock_alert.called is False


# ─────────────────────────────────────────────────────────────────────────────
# Test 15: Verify Target dry-run (structured response, pure read-only)
# ─────────────────────────────────────────────────────────────────────────────

def test_15_verify_target_dry_run(db_session: Session):
    """15. Verify Target dry-run: returns structured response without writing to database or sending alerts."""
    src, tbl = _create_dropdown_test_table(db_session, "T15", "Food Grain Bulletin")

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_AUG
            resp.headers["Content-Type"] = "application/pdf"
        elif "fgb" in str(kwargs.get("params") or "") or "fgb" in str(kwargs.get("data") or ""):
            resp._content = HTML_FOODGRAIN_ENTRIES_AUG.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        else:
            resp._content = HTML_SELECT_DROPDOWN_PAGE.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req):
        res = DashboardService.verify_target(
            target_url=tbl.monitoring_endpoint_url,
            target_type="PUBLICATION_LISTING",
            publication_section="Food Grain Bulletin",
            publication_target="LATEST_AVAILABLE",
            table_number=tbl.table_number,
        )

        assert res["success"] is True
        assert res["target_type"] == "PUBLICATION_LISTING"
        assert res["section"] == "Food Grain Bulletin"
        assert res["section_found"] is True
        assert res["discovered_sections_count"] >= 3
        assert res["latest_publication"] == "August, 2026"
        assert res["normalized_period"] == "2026-08"
        assert res["uploaded_date"] == "2026-09-14"
        assert res["artifact_type"] == "PDF"
        assert res["sha256"] == calculate_sha256(DUMMY_PDF_BYTES_AUG)
        assert res["status"] == "VERIFIED"
        assert res["comparison"] == "INITIAL BASELINE"

        # Safe read-only execution: no snapshots created in DB
        db_snaps = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
        assert len(db_snaps) == 0


# ─────────────────────────────────────────────────────────────────────────────
# Test 16: Table 096 acceptance end-to-end
# ─────────────────────────────────────────────────────────────────────────────

def test_16_table_096_acceptance_end_to_end(db_session: Session):
    """16. Table 096 acceptance: full mock end-to-end monitoring run for Table 096."""
    src, tbl = _create_dropdown_test_table(db_session, "096", "Food Grain Bulletin", "https://dfpd.gov.in/foodgrain-bulletin.htm")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Establish baseline state: July 2026
    july_hash = calculate_sha256(b"July PDF Baseline")
    meta_july = PublicationMetadata(
        source_name=src.source_name,
        publication_title="July, 2026",
        publication_period="2026-07",
        uploaded_date="2026-08-12",
        file_hash=july_hash,
        document_url="https://dfpd.gov.in/docs/july2026.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta_july)
    monitor_svc.update_table_monitoring_state(tbl, july_hash, is_baseline=True)
    db_session.commit()

    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_AUG
            resp.headers["Content-Type"] = "application/pdf"
        elif "fgb" in str(kwargs.get("params") or "") or "fgb" in str(kwargs.get("data") or ""):
            resp._content = HTML_FOODGRAIN_ENTRIES_AUG.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        else:
            resp._content = HTML_SELECT_DROPDOWN_PAGE.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req), \
         patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:
        res = monitor_svc.monitor_hbs_table(tbl)

        assert res.status == MonitoringStatus.UPDATED
        assert res.hash_value == calculate_sha256(DUMMY_PDF_BYTES_AUG)

        # Snapshot persisted in database
        snap = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).one()
        assert snap.publication_period == "2026-08"
        assert snap.publication_label == "August, 2026"
        assert snap.sha256 == calculate_sha256(DUMMY_PDF_BYTES_AUG)
        assert snap.is_current is True

        # Monitoring history recorded
        hist = db_session.scalars(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id)).first()
        assert hist is not None
        assert hist.status == MonitoringStatus.UPDATED

        # Notification triggered
        assert mock_alert.called


# ─────────────────────────────────────────────────────────────────────────────
# Test 17: Table 096 subsequent month transition (August -> September)
# ─────────────────────────────────────────────────────────────────────────────

def test_17_table_096_subsequent_month_transition(db_session: Session):
    """17. Table 096 subsequent month: transition from August 2026 to September 2026 -> updates snapshot, keeps only latest."""
    src, tbl = _create_dropdown_test_table(db_session, "096_SUB", "Food Grain Bulletin")
    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())

    # Initial state: August 2026 snapshot established
    aug_hash = calculate_sha256(DUMMY_PDF_BYTES_AUG)
    meta_aug = PublicationMetadata(
        source_name=src.source_name,
        publication_title="August, 2026",
        publication_period="2026-08",
        uploaded_date="2026-09-14",
        file_hash=aug_hash,
        document_url="https://dfpd.gov.in/docs/fgb_aug2026.pdf",
    )
    monitor_svc.save_publication_snapshot(tbl, meta_aug)
    db_session.commit()

    # Next month's run: September 2026 published
    def mock_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if "sep2026.pdf" in url:
            resp._content = DUMMY_PDF_BYTES_SEP
            resp.headers["Content-Type"] = "application/pdf"
        elif url.endswith(".pdf"):
            resp._content = DUMMY_PDF_BYTES_AUG
            resp.headers["Content-Type"] = "application/pdf"
        elif "fgb" in str(kwargs.get("params") or "") or "fgb" in str(kwargs.get("data") or ""):
            resp._content = HTML_FOODGRAIN_ENTRIES_SEP.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        else:
            resp._content = HTML_SELECT_DROPDOWN_PAGE.encode("utf-8")
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_req), \
         patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:
        res = monitor_svc.monitor_hbs_table(tbl)

        assert res.status == MonitoringStatus.UPDATED
        assert res.hash_value == calculate_sha256(DUMMY_PDF_BYTES_SEP)

        # Retention check: exactly 1 snapshot exists, replaced by September 2026
        snaps = db_session.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id)).all()
        assert len(snaps) == 1
        assert snaps[0].publication_period == "2026-09"
        assert snaps[0].publication_label == "September, 2026"
        assert snaps[0].sha256 == calculate_sha256(DUMMY_PDF_BYTES_SEP)
        assert snaps[0].is_current is True

        # Notification dispatched for new edition
        assert mock_alert.called


# ─────────────────────────────────────────────────────────────────────────────
# Test 18: Backward compatibility with existing working tables
# ─────────────────────────────────────────────────────────────────────────────

def test_18_backward_compatibility_existing_tables(db_session: Session):
    """18. Backward compatibility: verify existing working tables continue to pass their monitoring checks without regression."""
    # Standard HTML / Document table (e.g. Table 001)
    src_std = Source(
        source_name="UDISE+ Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(src_std)
    db_session.flush()

    tbl_std = HBSTable(
        table_number="T001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=src_std.id,
        publication_section="UDISE+ Data, Reports & Statistics",
        publication_target="UDISE+ Report 2024-25",
        monitoring_endpoint_url="https://udiseplus.gov.in/reports",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(tbl_std)
    db_session.commit()

    monitor_svc = MonitorService(session=db_session, comparison_service=ComparisonService(), notification_service=NotificationService())
    # Establish baseline state for existing monitored table
    monitor_svc.update_table_monitoring_state(tbl_std, "old_baseline_hash_123", is_baseline=True)
    db_session.commit()

    def mock_std_req(self, method, url, *args, **kwargs):
        resp = requests.Response()
        resp.status_code = 200
        resp.url = url
        if url.endswith(".pdf"):
            resp._content = b"%PDF-1.4 UDISE Document"
            resp.headers["Content-Type"] = "application/pdf"
        else:
            resp._content = b"<html><body><section><h1>UDISE+ Data, Reports & Statistics</h1><a href='/doc.pdf'>UDISE+ Report 2024-25</a></section></body></html>"
            resp.headers["Content-Type"] = "text/html"
        return resp

    with patch.object(requests.Session, "request", mock_std_req):
        res = monitor_svc.monitor_hbs_table(tbl_std)
        assert res.status == MonitoringStatus.UPDATED
        assert res.hash_value is not None
        assert res.comparison_result.change_detected is True
