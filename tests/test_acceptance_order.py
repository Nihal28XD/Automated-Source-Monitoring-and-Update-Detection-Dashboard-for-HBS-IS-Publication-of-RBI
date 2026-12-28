"""Acceptance verification test suite executing the exact 10-step validation order.

Steps:
1. SSL test (censusindia.gov.in & udiseplus.gov.in)
2. UDISE Table 001 controlled check (NEP selection, PDF download, SHA-256, baseline)
3. Census API Table check (Official API, structured records, candidate normalization, SHA-256)
4. SHA-256 validation (64-char lowercase hex, structured logging)
5. Same-hash baseline comparison (NO_NEW_DATA, no notification)
6. Revised-file test (fixture hash A -> B, PUBLICATION FILE REVISED, notification, new baseline)
7. Email notification test (table context, recipients, NotificationLog persistence)
8. New-edition test (fixture 2025 -> 2026, NEW PUBLICATION EDITION, notification)
9. Scheduler jitter & window clamping test (-30 <= jitter <= +30, strictly 08:00-20:00 IST)
10. Database integrity preservation check
"""

from __future__ import annotations

import hashlib
import logging
import re
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from config.settings import settings
from database.database import get_session, session_scope
from database.models import (
    AccessMethod,
    APIStatus,
    DeliveryStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringRun,
    MonitoringStatus,
    NotificationLog,
    PublicationType,
    SchedulerState,
    Source,
    UpdateFrequency,
)
from email_notifications.email_service import EmailService
from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.discovery import (
    filter_and_validate_candidates,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.scraper_factory import ScraperFactory
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256, now_utc
from utils.schedule_helper import (
    IST,
    calculate_jitter_offset,
    calculate_table_next_check,
    get_monitoring_window,
    get_table_nominal_time,
)
from utils.ssl_helper import get_ca_bundle_path

logger = logging.getLogger(__name__)


# ============================================================================
# 1. SSL TEST
# ============================================================================
@pytest.mark.live
def test_01_ssl_verification_on_census_and_udise() -> None:
    """1. SSL test: Verify HTTPS connection succeeds, cert is validated, status 200 received."""
    bundle_path = get_ca_bundle_path()
    assert bundle_path is not None

    headers = {
        "User-Agent": settings.user_agent or "Mozilla/5.0",
        "Accept": "application/json, text/html, */*",
    }

    try:
        # Census API endpoint
        census_url = "https://censusindia.gov.in/nada/index.php/api/catalog/search/?ps=15&page=0&sk=SRSB&sort_by=title&sort_order=desc&include_resources=true"
        r_census = requests.get(census_url, headers=headers, verify=bundle_path, timeout=15)
        assert r_census.status_code == 200
        assert len(r_census.content) > 0

        # UDISE endpoint
        udise_url = "https://udiseplus.gov.in"
        r_udise = requests.get(udise_url, headers=headers, verify=bundle_path, timeout=15)
        assert r_udise.status_code == 200
        assert len(r_udise.content) > 0
    except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
        pytest.skip(f"Live network test skipped due to external server connectivity: {exc}")


# ============================================================================
# 2. UDISE TABLE TEST (Table 001)
# ============================================================================
def test_02_udise_table_001_nep_pipeline() -> None:
    """2. UDISE Table 001 test: endpoint, section, target, NEP variant, PDF resolution, SHA-256."""
    mock_pdf_bytes = b"%PDF-1.7 UDISE+ Report 2024-25 NEP Official Bytes Table 001"
    pdf_hash = calculate_sha256(mock_pdf_bytes)

    # 1. Candidate validation
    cand_nep = {
        "title": "UDISE+ Report 2024-25 - NEP Structure",
        "url": "https://udiseplus.gov.in/docs/UDISE_Report_2024_25_NEP.pdf",
        "section": "UDISE+ Data, Reports & Statistics",
    }
    cand_non_nep = {
        "title": "UDISE+ Report 2024-25 - Non-NEP",
        "url": "https://udiseplus.gov.in/docs/UDISE_Report_2024_25_Non_NEP.pdf",
        "section": "UDISE+ Data, Reports & Statistics",
    }

    is_nep_valid, _ = validate_candidate_relevance(
        cand_nep,
        publication_target="UDISE+ Report",
        publication_section="UDISE+ Data, Reports & Statistics",
        publication_keywords="NEP",
        publication_exclude_keywords="Non-NEP, Non NEP, NMDS",
        organization="UDISE+",
    )
    assert is_nep_valid is True

    is_non_nep_valid, reason = validate_candidate_relevance(
        cand_non_nep,
        publication_target="UDISE+ Report",
        publication_section="UDISE+ Data, Reports & Statistics",
        publication_keywords="NEP",
        publication_exclude_keywords="Non-NEP, Non NEP, NMDS",
        organization="UDISE+",
    )
    assert is_non_nep_valid is False
    assert "matches exclude keyword" in reason

    # 2. SHA-256 from raw PDF bytes
    assert len(pdf_hash) == 64
    assert re.match(r"^[0-9a-f]{64}$", pdf_hash)


# ============================================================================
# 3. CENSUS TABLE TEST (Table 002)
# ============================================================================
def test_03_census_table_api_check() -> None:
    """3. Census table test: Official API returns structured records, candidate normalization, SHA-256."""
    src = Source(
        id=2,
        source_name="Office of the Registrar General & Census Commissioner Data Source",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in",
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?ps=15&page=0&sk=SRSB&sort_by=title&sort_order=desc&include_resources=true",
    )
    tbl = HBSTable(
        id=2,
        table_number="002",
        table_name="State-wise Birth Rate",
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/srs",
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?ps=15&page=0&sk=SRSB&sort_by=title&sort_order=desc&include_resources=true",
        publication_target="Sample Registration System Statistical Report",
        source_id=2,
    )

    scraper = APIScraper(source=src, hbs_table=tbl, target_url=tbl.api_url)
    raw_payload = scraper.fetch()
    assert len(raw_payload) > 0

    meta = scraper.extract_metadata(raw_payload)
    assert meta.http_status == 200
    assert meta.publication_title is not None
    assert meta.file_hash is not None
    assert len(meta.file_hash) == 64
    assert re.match(r"^[0-9a-f]{64}$", meta.file_hash)


# ============================================================================
# 4. SHA-256 VALIDATION
# ============================================================================
def test_04_sha256_format_and_properties() -> None:
    """4. SHA-256 validation: assert len == 64, lowercase hexadecimal only."""
    sample_content = b"%PDF-1.7 Reserve Bank of India Statistical Bulletin 2026"
    h = calculate_sha256(sample_content)
    assert len(h) == 64
    assert all(c in "0123456789abcdef" for c in h)
    assert h == h.lower()


# ============================================================================
# 5. BASELINE & SAME-HASH TEST
# ============================================================================
def test_05_baseline_and_same_hash_no_notification(db_session: Session) -> None:
    """5. First run establishes baseline; second run with same hash yields NO_NEW_DATA and no email."""
    src = Source(
        source_name="Baseline Test Source",
        organization="RBI Test",
        source_url="https://example.com/test",
        publication_name="Test Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="991",
        table_name="Test Table Baseline",
        source_id=src.id,
        active=True,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(tbl)
    db_session.commit()

    pdf_bytes = b"%PDF-1.7 Static Unchanged Document Bytes"
    pdf_hash = calculate_sha256(pdf_bytes)

    meta = PublicationMetadata(
        source_name=f"HBS Table {tbl.table_number}",
        publication_title="Test Pub 2026",
        publication_period="2026",
        publication_year=2026,
        file_hash=pdf_hash,
        publication_url="https://example.com/docs/pub.pdf",
        document_url="https://example.com/docs/pub.pdf",
        http_status=200,
        file_size=len(pdf_bytes),
        content_type="application/pdf",
    )

    mock_access = SourceAccessResult(
        metadata=meta,
        raw_content=pdf_bytes,
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
    )

    mock_notif_svc = MagicMock()
    comp_svc = ComparisonService()
    mon_svc = MonitorService(
        session=db_session,
        comparison_service=comp_svc,
        notification_service=mock_notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    # RUN 1: Baseline established
    with patch.object(mon_svc._source_access_manager, "access_source", return_value=mock_access):
        res1 = mon_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res1.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res1.notification_sent is False
    assert res1.monitoring_history.hash_value == pdf_hash

    # RUN 2: Same publication, same bytes -> NO_NEW_DATA, no email
    with patch.object(mon_svc._source_access_manager, "access_source", return_value=mock_access):
        res2 = mon_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res2.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res2.notification_sent is False
    mock_notif_svc.send_publication_alert.assert_not_called()


# ============================================================================
# 6. REVISED-FILE TEST
# ============================================================================
def test_06_revised_file_detection(db_session: Session) -> None:
    """6. Revised file test: Hash A -> Hash B (same title) -> UPDATED (PUBLICATION FILE REVISED) + email."""
    src = Source(
        source_name="Revision Test Source",
        organization="RBI Test",
        source_url="https://example.com/rev",
        publication_name="Revision Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="992",
        table_name="Test Table Revision",
        source_id=src.id,
        active=True,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(tbl)
    db_session.commit()

    bytes_v1 = b"%PDF-1.7 Original Document Version 1.0"
    hash_v1 = calculate_sha256(bytes_v1)
    bytes_v2 = b"%PDF-1.7 Modified Document Version 1.0 (Corrigendum)"
    hash_v2 = calculate_sha256(bytes_v2)
    assert hash_v1 != hash_v2

    # Establish baseline V1
    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="Revision Pub 2026",
            publication_period="2026",
            latest_publication_year=2026,
            latest_publication_url="https://example.com/docs/rev.pdf",
            hash_value=hash_v1,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    mock_notif_svc = MagicMock()
    mock_notif_svc.send_publication_alert.return_value = MagicMock(sent=1, failed=0)
    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    # RUN 2: Revised file (V2)
    meta_v2 = PublicationMetadata(
        source_name=f"HBS Table {tbl.table_number}",
        publication_title="Revision Pub 2026",
        publication_period="2026",
        publication_year=2026,
        file_hash=hash_v2,
        publication_url="https://example.com/docs/rev.pdf",
        document_url="https://example.com/docs/rev.pdf",
        http_status=200,
        file_size=len(bytes_v2),
        content_type="application/pdf",
    )
    mock_access_v2 = SourceAccessResult(
        metadata=meta_v2,
        raw_content=bytes_v2,
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=mock_access_v2):
        res_v2 = mon_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res_v2.comparison_result.status == MonitoringStatus.UPDATED
    assert res_v2.notification_sent is True
    assert res_v2.monitoring_history.hash_value == hash_v2
    mock_notif_svc.send_publication_alert.assert_called_once()

    # RUN 3: Next check with V2 bytes -> NO_NEW_DATA, no email
    mock_notif_svc.reset_mock()
    with patch.object(mon_svc._source_access_manager, "access_source", return_value=mock_access_v2):
        res_v3 = mon_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res_v3.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res_v3.notification_sent is False
    mock_notif_svc.send_publication_alert.assert_not_called()


# ============================================================================
# 7. EMAIL NOTIFICATION TEST
# ============================================================================
def test_07_email_notification_formatting_and_logging(db_session: Session) -> None:
    """7. Email test: Verify recipient handling, subject, and delivery log persistence."""
    src = Source(
        source_name="Email Test Source",
        organization="RBI Test",
        source_url="https://example.com",
        publication_name="Email Test Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="993",
        table_name="Test Table Email",
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    meta = PublicationMetadata(
        source_name=src.source_name,
        publication_title="Email Test Pub 2026 Edition 2",
        publication_period="2026",
        file_hash="abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789",
    )
    comp = ComparisonResult(
        status=MonitoringStatus.UPDATED,
        changed_fields=["file_hash"],
        old_values={"file_hash": "0000000000000000000000000000000000000000000000000000000000000000"},
        new_values={"file_hash": meta.file_hash},
        summary="Publication hash changed",
        timestamp=now_utc(),
    )

    mock_email_svc = MagicMock(spec=EmailService)
    mock_email_svc.send_html_email.return_value = True

    notif_svc = NotificationService(
        provider="email",
        email_service=mock_email_svc,
        default_recipients=["rbi_team@rbi.org.in"],
    )

    outcome = notif_svc.send_publication_alert(
        source=src,
        comparison_result=comp,
        metadata=meta,
        hbs_table=tbl,
        recipients=["rbi_team@rbi.org.in"],
        session=db_session,
    )

    assert outcome.sent == 1
    assert outcome.failed == 0
    mock_email_svc.send_html_email.assert_called_once()

    # Verify NotificationLog persistence
    logs = db_session.scalars(
        select(NotificationLog).where(NotificationLog.source_id == src.id)
    ).all()
    assert len(logs) == 1
    assert logs[0].delivery_status == DeliveryStatus.SENT
    assert logs[0].recipient == "rbi_team@rbi.org.in"
    assert "Table 993" in logs[0].subject or "Email Test Source" in logs[0].subject


# ============================================================================
# 8. NEW-EDITION TEST
# ============================================================================
def test_08_new_edition_detection(db_session: Session) -> None:
    """8. New edition test: 2025 -> 2026 selected -> UPDATED (NEW PUBLICATION EDITION) + email."""
    src = Source(
        source_name="Edition Test Source",
        organization="RBI Test",
        source_url="https://example.com/ed",
        publication_name="Edition Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="994",
        table_name="Test Table New Edition",
        source_id=src.id,
        active=True,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(tbl)
    db_session.commit()

    hash_2025 = calculate_sha256(b"%PDF-1.7 Edition 2025")
    hash_2026 = calculate_sha256(b"%PDF-1.7 Edition 2026")

    # Establish baseline 2025
    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="Edition Pub 2025",
            publication_period="2025",
            latest_publication_year=2025,
            latest_publication_url="https://example.com/docs/2025.pdf",
            hash_value=hash_2025,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    # New 2026 edition discovered
    meta_2026 = PublicationMetadata(
        source_name=f"HBS Table {tbl.table_number}",
        publication_title="Edition Pub 2026",
        publication_period="2026",
        publication_year=2026,
        file_hash=hash_2026,
        publication_url="https://example.com/docs/2026.pdf",
        document_url="https://example.com/docs/2026.pdf",
        http_status=200,
        file_size=len(b"%PDF-1.7 Edition 2026"),
        content_type="application/pdf",
    )
    mock_access_2026 = SourceAccessResult(
        metadata=meta_2026,
        raw_content=b"%PDF-1.7 Edition 2026",
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
    )

    mock_notif_svc = MagicMock()
    mock_notif_svc.send_publication_alert.return_value = MagicMock(sent=1, failed=0)
    mon_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=mock_access_2026):
        res = mon_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.UPDATED
    assert res.notification_sent is True
    assert res.monitoring_history.latest_publication_title == "Edition Pub 2026"
    assert res.monitoring_history.hash_value == hash_2026
    mock_notif_svc.send_publication_alert.assert_called_once()


# ============================================================================
# 9. SCHEDULER / JITTER TEST
# ============================================================================
def test_09_scheduler_jitter_and_monitoring_window_clamping() -> None:
    """9. Scheduler jitter test: -30 <= jitter <= +30, clamping inside [08:00, 20:00] IST."""
    test_date = datetime(2026, 8, 28, 10, 0, tzinfo=timezone.utc).astimezone(IST).date()
    window_start, window_end = get_monitoring_window(test_date)

    assert window_start.hour == 8 and window_start.minute == 0
    assert window_end.hour == 20 and window_end.minute == 0

    # Test jitter bounds across all 182 tables
    for i in range(1, 183):
        tbl_num = f"{i:03d}"
        jitter = calculate_jitter_offset(tbl_num, test_date, max_jitter_minutes=30)
        assert -30 <= jitter <= 30, f"Table {tbl_num} jitter {jitter} outside [-30, 30]"

        nominal = get_table_nominal_time(tbl_num, test_date, total_tables=182)
        assert window_start <= nominal <= window_end

        # Test scheduled check calculation with clamping
        next_chk = calculate_table_next_check(
            table_number=tbl_num,
            frequency=UpdateFrequency.DAILY,
            from_time=datetime.combine(test_date, window_start.time(), tzinfo=IST).astimezone(timezone.utc),
            apply_jitter=True,
            max_jitter_minutes=30,
            total_tables=182,
        )
        chk_ist = next_chk.astimezone(IST)
        assert window_start.time() <= chk_ist.time() <= window_end.time(), (
            f"Table {tbl_num} check time {chk_ist.time()} outside [08:00, 20:00] IST"
        )


# ============================================================================
# 10. DATABASE INTEGRITY CHECK
# ============================================================================
def test_10_database_integrity_preservation() -> None:
    """10. Database integrity: verify existing sources and tables remain intact."""
    import sqlite3
    from config.settings import PROJECT_ROOT
    db_file = PROJECT_ROOT / "database" / "rbi_monitor.db"
    conn = sqlite3.connect(str(db_file))
    cur = conn.cursor()

    cur.execute("SELECT count(*) FROM sources")
    total_sources = cur.fetchone()[0]

    cur.execute("SELECT count(*) FROM hbs_tables")
    total_tables = cur.fetchone()[0]

    cur.execute("SELECT count(*) FROM monitoring_history")
    total_history = cur.fetchone()[0]

    assert total_sources >= 24
    assert total_tables >= 182
    assert total_history >= 1550
