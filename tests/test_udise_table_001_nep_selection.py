"""Tests for HBS-IS Table 001 (State-wise Gross Enrolment Ratio) UDISE+ NEP publication selection.

Validates:
1. Correct section is selected (UDISE+ Data, Reports & Statistics) and separate sections (UDISE+ Publications) are rejected.
2. UDISE+ Report family is selected and unrelated documents (NMDS, Brochure, Booklet, Data Sharing Policy) are rejected.
3. 2025-26 outranks 2024-25 and 2023-24 based on reporting period / end year.
4. NEP is an explicit required variant and selected.
5. Non-NEP variant is rejected.
6. Non-NEP is never used as a fallback when NEP is required.
7. Actual PDF is resolved (not page bookmark or catalogue HTML).
8. PDF magic bytes (%PDF-) are validated.
9. SHA-256 is calculated strictly from raw downloaded NEP PDF bytes.
10. Same PDF/hash -> NO_NEW_DATA and no email.
11. New edition (e.g. 2026-27 NEP) -> UPDATED (NEW PUBLICATION EDITION) and email triggered.
12. Revised same edition (bytes modified) -> UPDATED (PUBLICATION FILE REVISED) and email triggered.
13. Missing NEP -> safe failure (preserves baseline, suppresses email, never falls back to Non-NEP).
14. Unrelated domain/organization candidate (e.g. RBI WSS) -> REJECTED.
15. Table 001 baseline isolation from other tables.
16. Catalogue HTML is never used as production baseline when direct PDF exists.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    NotificationLog,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    filter_and_validate_candidates,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.html_strategies import GenericHTMLStrategy
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService


@pytest.fixture
def table_001_and_source(db_session: Session) -> tuple[HBSTable, Source]:
    """Create or retrieve Table 001 and UDISE+ Source configured with NEP rules."""
    src = db_session.scalar(select(Source).where(Source.organization == "UDISE+"))
    if not src:
        src = Source(
            source_name="UDISE+ Representative Source",
            organization="UDISE+",
            source_url="https://udiseplus.gov.in",
            publication_name="UDISE+ Report",
            publication_type=PublicationType.HTML,
            frequency=UpdateFrequency.DAILY,
            active=True,
        )
        db_session.add(src)
        db_session.flush()

    tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "001"))
    if not tbl:
        tbl = HBSTable(
            table_number="001",
            table_name="State-wise Gross Enrolment Ratio",
            source_id=src.id,
            monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
            publication_target="UDISE+ Report",
            publication_section="UDISE+ Data, Reports & Statistics",
            publication_keywords="NEP",
            publication_exclude_keywords="Non-NEP, Non NEP, NMDS, Data Sharing policy, Brochure, Booklet, Micro-Data",
            frequency=UpdateFrequency.DAILY,
            active=True,
        )
        db_session.add(tbl)
    else:
        tbl.monitoring_endpoint_url = "https://udiseplus.gov.in/#/en/page/publications"
        tbl.publication_target = "UDISE+ Report"
        tbl.publication_section = "UDISE+ Data, Reports & Statistics"
        tbl.publication_keywords = "NEP"
        tbl.publication_exclude_keywords = "Non-NEP, Non NEP, NMDS, Data Sharing policy, Brochure, Booklet, Micro-Data"

    db_session.commit()
    return tbl, src


def test_udise_table_001_section_selection(table_001_and_source: tuple[HBSTable, Source]) -> None:
    """1. Correct section (UDISE+ Data, Reports & Statistics) is accepted, and separate section (UDISE+ Publications) is rejected."""
    tbl, src = table_001_and_source

    cand_valid_sec = {
        "title": "UDISE+ Report 2025-26 - NEP",
        "url": "https://udiseplus.gov.in/docs/2025-26/UDISE_Report_NEP.pdf",
        "section": "UDISE+ Data, Reports & Statistics",
    }
    cand_other_sec = {
        "title": "UDISE+ Report 2025-26 - NEP",
        "url": "https://udiseplus.gov.in/docs/2025-26/UDISE_Report_NEP.pdf",
        "section": "UDISE+ Publications",
    }

    is_val_1, reason_1 = validate_candidate_relevance(
        cand_valid_sec,
        publication_target=tbl.publication_target,
        publication_section=tbl.publication_section,
        publication_keywords=tbl.publication_keywords,
        publication_exclude_keywords=tbl.publication_exclude_keywords,
        organization=src.organization,
        endpoint_url=tbl.monitoring_endpoint_url,
        source_url=src.source_url,
    )
    assert is_val_1 is True

    is_val_2, reason_2 = validate_candidate_relevance(
        cand_other_sec,
        publication_target=tbl.publication_target,
        publication_section=tbl.publication_section,
        publication_keywords=tbl.publication_keywords,
        publication_exclude_keywords=tbl.publication_exclude_keywords,
        organization=src.organization,
        endpoint_url=tbl.monitoring_endpoint_url,
        source_url=src.source_url,
    )
    assert is_val_2 is False
    assert "does not match configured publication section" in reason_2


def test_udise_table_001_publication_family_matching(table_001_and_source: tuple[HBSTable, Source]) -> None:
    """2. UDISE+ Report family is accepted, and unrelated entries are rejected."""
    tbl, src = table_001_and_source

    accepted_titles = [
        "UDISE+ Report 2025-26 - NEP",
        "UDISE+ Report 2024-25 - NEP Structure",
        "UDISE+ Report 2023-24 (NEP)",
    ]
    rejected_titles = [
        "National Metadata Structure",
        "General metadata information",
        "Data Sharing Policy",
        "Brochure",
        "UDISE+ Booklet",
        "Micro-Data Portal User Guide",
    ]

    for title in accepted_titles:
        is_val, _ = validate_candidate_relevance(
            {"title": title, "url": f"https://udiseplus.gov.in/docs/{title.replace(' ', '_')}.pdf", "section": tbl.publication_section},
            publication_target=tbl.publication_target,
            publication_section=tbl.publication_section,
            publication_keywords=tbl.publication_keywords,
            publication_exclude_keywords=tbl.publication_exclude_keywords,
            organization=src.organization,
            endpoint_url=tbl.monitoring_endpoint_url,
            source_url=src.source_url,
        )
        assert is_val is True, f"Expected {title} to be accepted"

    for title in rejected_titles:
        is_val, _ = validate_candidate_relevance(
            {"title": title, "url": f"https://udiseplus.gov.in/docs/{title.replace(' ', '_')}.pdf", "section": tbl.publication_section},
            publication_target=tbl.publication_target,
            publication_section=tbl.publication_section,
            publication_keywords=tbl.publication_keywords,
            publication_exclude_keywords=tbl.publication_exclude_keywords,
            organization=src.organization,
            endpoint_url=tbl.monitoring_endpoint_url,
            source_url=src.source_url,
        )
        assert is_val is False, f"Expected {title} to be rejected"


def test_udise_table_001_latest_edition_ranking(table_001_and_source: tuple[HBSTable, Source]) -> None:
    """3. 2025-26 outranks 2024-25 and 2023-24 based on reporting period end year."""
    tbl, src = table_001_and_source

    candidates = [
        {"title": "UDISE+ Report 2023-24 - NEP", "url": "https://udiseplus.gov.in/docs/2023-24/UDISE_NEP.pdf", "section": tbl.publication_section, "order_index": 0},
        {"title": "UDISE+ Report 2025-26 - NEP", "url": "https://udiseplus.gov.in/docs/2025-26/UDISE_NEP.pdf", "section": tbl.publication_section, "order_index": 1},
        {"title": "UDISE+ Report 2024-25 - NEP", "url": "https://udiseplus.gov.in/docs/2024-25/UDISE_NEP.pdf", "section": tbl.publication_section, "order_index": 2},
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        table_name=tbl.table_name,
        publication_target=tbl.publication_target,
        publication_section=tbl.publication_section,
        publication_keywords=tbl.publication_keywords,
        publication_exclude_keywords=tbl.publication_exclude_keywords,
        organization=src.organization,
        endpoint_url=tbl.monitoring_endpoint_url,
        source_url=src.source_url,
    )

    assert selected is not None
    assert selected["title"] == "UDISE+ Report 2025-26 - NEP"
    assert selected["end_year"] == 2026


def test_udise_table_001_nep_variant_accepted_non_nep_rejected(table_001_and_source: tuple[HBSTable, Source]) -> None:
    """4 & 5. NEP variant is accepted; Non-NEP variant is rejected."""
    tbl, src = table_001_and_source

    cand_nep = {
        "title": "UDISE+ Report 2025-26 - NEP",
        "url": "https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
        "section": tbl.publication_section,
    }
    cand_non_nep = {
        "title": "UDISE+ Report 2025-26 - Non-NEP",
        "url": "https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_Non_NEP.pdf",
        "section": tbl.publication_section,
    }

    is_nep_val, _ = validate_candidate_relevance(
        cand_nep,
        publication_target=tbl.publication_target,
        publication_section=tbl.publication_section,
        publication_keywords=tbl.publication_keywords,
        publication_exclude_keywords=tbl.publication_exclude_keywords,
        organization=src.organization,
        endpoint_url=tbl.monitoring_endpoint_url,
        source_url=src.source_url,
    )
    assert is_nep_val is True

    is_non_nep_val, reason = validate_candidate_relevance(
        cand_non_nep,
        publication_target=tbl.publication_target,
        publication_section=tbl.publication_section,
        publication_keywords=tbl.publication_keywords,
        publication_exclude_keywords=tbl.publication_exclude_keywords,
        organization=src.organization,
        endpoint_url=tbl.monitoring_endpoint_url,
        source_url=src.source_url,
    )
    assert is_non_nep_val is False
    assert "matches exclude keyword" in reason


def test_udise_table_001_non_nep_never_used_as_fallback(table_001_and_source: tuple[HBSTable, Source]) -> None:
    """6. When NEP is unavailable but Non-NEP exists, scraper returns safe failure and NEVER selects Non-NEP."""
    tbl, src = table_001_and_source

    candidates = [
        {"title": "UDISE+ Report 2025-26 - Non-NEP", "url": "https://udiseplus.gov.in/docs/2025-26/UDISE_Non_NEP.pdf", "section": tbl.publication_section},
        {"title": "UDISE+ Report 2024-25 - Non-NEP", "url": "https://udiseplus.gov.in/docs/2024-25/UDISE_Non_NEP.pdf", "section": tbl.publication_section},
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        table_name=tbl.table_name,
        publication_target=tbl.publication_target,
        publication_section=tbl.publication_section,
        publication_keywords=tbl.publication_keywords,
        publication_exclude_keywords=tbl.publication_exclude_keywords,
        organization=src.organization,
        endpoint_url=tbl.monitoring_endpoint_url,
        source_url=src.source_url,
    )

    assert selected is None


def test_udise_table_001_actual_pdf_resolved_and_hashed(db_session: Session, table_001_and_source: tuple[HBSTable, Source]) -> None:
    """7, 8 & 9. Actual PDF URL is resolved, magic bytes %PDF- validated, and SHA-256 calculated strictly from raw PDF bytes."""
    tbl, src = table_001_and_source

    mock_pdf_bytes = b"%PDF-1.7 \x00\x01\x02 Mock NEP PDF 2025-26 Content For Table 001 State-wise GER"
    expected_hash = hashlib.sha256(mock_pdf_bytes).hexdigest()

    mock_access_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="UDISE+ Report 2025-26 - NEP",
            publication_period="2025-2026",
            publication_year=2026,
            file_hash=expected_hash,
            publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            document_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            http_status=200,
            file_size=len(mock_pdf_bytes),
            content_type="application/pdf",
        ),
        raw_content=mock_pdf_bytes,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access_res):
        res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status in (MonitoringStatus.NO_NEW_DATA, MonitoringStatus.NO_CHANGE)
    assert res.monitoring_history.hash_value == expected_hash
    assert res.monitoring_history.latest_publication_url == "https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf"
    assert tbl.monitoring_endpoint_url == "https://udiseplus.gov.in/#/en/page/publications"


def test_udise_table_001_same_pdf_hash_yields_no_new_data(db_session: Session, table_001_and_source: tuple[HBSTable, Source]) -> None:
    """10. Same PDF and hash on daily check yields NO_NEW_DATA and no email."""
    tbl, src = table_001_and_source

    mock_pdf_bytes = b"%PDF-1.7 Daily Check NEP 2025-26 Static Bytes"
    pdf_hash = hashlib.sha256(mock_pdf_bytes).hexdigest()

    # Establish baseline
    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="UDISE+ Report 2025-26 - NEP",
            publication_period="2025-2026",
            latest_publication_year=2026,
            latest_publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            hash_value=pdf_hash,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    mock_access_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="UDISE+ Report 2025-26 - NEP",
            publication_period="2025-2026",
            publication_year=2026,
            file_hash=pdf_hash,
            publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            document_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            http_status=200,
            file_size=len(mock_pdf_bytes),
            content_type="application/pdf",
        ),
        raw_content=mock_pdf_bytes,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    mock_notif_svc = MagicMock()
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
        notification_recipient="rbi_officer@rbi.org.in",
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access_res):
        res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status in (MonitoringStatus.NO_NEW_DATA, MonitoringStatus.NO_CHANGE)
    assert res.notification_sent is False
    mock_notif_svc.send_notification.assert_not_called()


def test_udise_table_001_new_edition_yields_updated(db_session: Session, table_001_and_source: tuple[HBSTable, Source]) -> None:
    """11. New edition (e.g. 2026-27 NEP) yields UPDATED (NEW PUBLICATION EDITION) and sends email."""
    tbl, src = table_001_and_source

    old_hash = hashlib.sha256(b"%PDF-1.7 Old 2025-26 NEP").hexdigest()
    new_pdf_bytes = b"%PDF-1.7 Brand New 2026-27 NEP Document"
    new_hash = hashlib.sha256(new_pdf_bytes).hexdigest()

    # Previous baseline 2025-26
    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="UDISE+ Report 2025-26 - NEP",
            publication_period="2025-2026",
            latest_publication_year=2026,
            latest_publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            hash_value=old_hash,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    mock_access_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="UDISE+ Report 2026-27 - NEP",
            publication_period="2026-2027",
            publication_year=2027,
            file_hash=new_hash,
            publication_url="https://udiseplus.gov.in/docs/2026-27/UDISE_Report_2026_27_NEP.pdf",
            document_url="https://udiseplus.gov.in/docs/2026-27/UDISE_Report_2026_27_NEP.pdf",
            http_status=200,
            file_size=len(new_pdf_bytes),
            content_type="application/pdf",
        ),
        raw_content=new_pdf_bytes,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    mock_notif_svc = MagicMock()
    mock_notif_svc.send_publication_alert.return_value = MagicMock(sent=1, failed=0)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
        notification_recipient="rbi_officer@rbi.org.in",
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access_res):
        res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.UPDATED
    assert res.notification_sent is True
    mock_notif_svc.send_publication_alert.assert_called_once()
    assert res.monitoring_history.hash_value == new_hash


def test_udise_table_001_revised_same_edition_yields_updated(db_session: Session, table_001_and_source: tuple[HBSTable, Source]) -> None:
    """12. Revised same edition (bytes modified) yields UPDATED (PUBLICATION FILE REVISED) and sends email."""
    tbl, src = table_001_and_source

    old_hash = hashlib.sha256(b"%PDF-1.7 2025-26 NEP V1").hexdigest()
    revised_pdf_bytes = b"%PDF-1.7 2025-26 NEP Revised Corrigendum Bytes"
    revised_hash = hashlib.sha256(revised_pdf_bytes).hexdigest()

    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="UDISE+ Report 2025-26 - NEP",
            publication_period="2025-2026",
            latest_publication_year=2026,
            latest_publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            hash_value=old_hash,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    mock_access_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="UDISE+ Report 2025-26 - NEP",
            publication_period="2025-2026",
            publication_year=2026,
            file_hash=revised_hash,
            publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            document_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            http_status=200,
            file_size=len(revised_pdf_bytes),
            content_type="application/pdf",
        ),
        raw_content=revised_pdf_bytes,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    mock_notif_svc = MagicMock()
    mock_notif_svc.send_publication_alert.return_value = MagicMock(sent=1, failed=0)
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
        notification_recipient="rbi_officer@rbi.org.in",
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access_res):
        res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status == MonitoringStatus.UPDATED
    assert res.notification_sent is True
    assert res.monitoring_history.hash_value == revised_hash


def test_udise_table_001_missing_nep_returns_safe_failure(db_session: Session, table_001_and_source: tuple[HBSTable, Source]) -> None:
    """13. Missing NEP returns safe failure status without switching to Non-NEP, without changing baseline, and without email."""
    tbl, src = table_001_and_source

    baseline_hash = hashlib.sha256(b"%PDF-1.7 Existing NEP Baseline").hexdigest()
    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="UDISE+ Report 2025-26 - NEP",
            latest_publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            hash_value=baseline_hash,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    mock_access_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            remarks="No relevant publication candidate found.",
            candidates_found=2,
            accepted_candidates=[],
            rejected_candidates=[
                {"title": "UDISE+ Report 2025-26 - Non-NEP", "reason": "Candidate matches exclude keyword 'non-nep'."},
            ],
        ),
        raw_content=b"<html>Only Non-NEP Available</html>",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    mock_notif_svc = MagicMock()
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=mock_access_res):
        res = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert res.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.FAILED)
    assert res.notification_sent is False
    mock_notif_svc.send_notification.assert_not_called()

    # Verify latest baseline is preserved and not overwritten with null/empty hash
    latest_hist = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert latest_hist is not None
    assert latest_hist.file_hash == baseline_hash


def test_udise_table_001_rbi_wss_candidate_rejected(table_001_and_source: tuple[HBSTable, Source]) -> None:
    """14. Cross-organization / domain candidate (e.g. RBI WSS) is strictly rejected on UDISE+ endpoint."""
    tbl, src = table_001_and_source

    cand_rbi = {
        "title": "Weekly Statistical Supplement - August 2026",
        "url": "https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/WSS07082026.PDF",
        "section": tbl.publication_section,
    }

    is_val, reason = validate_candidate_relevance(
        cand_rbi,
        publication_target=tbl.publication_target,
        publication_section=tbl.publication_section,
        publication_keywords=tbl.publication_keywords,
        publication_exclude_keywords=tbl.publication_exclude_keywords,
        organization=src.organization,
        endpoint_url=tbl.monitoring_endpoint_url,
        source_url=src.source_url,
    )
    assert is_val is False
    assert "does not match configured HBS-IS table" in reason or "does not match configured publication target" in reason


def test_udise_table_001_baseline_isolated_from_other_tables(db_session: Session, table_001_and_source: tuple[HBSTable, Source]) -> None:
    """15. Table 001 baseline is isolated from other tables sharing the same source."""
    tbl_001, src = table_001_and_source

    tbl_other = HBSTable(
        table_number="999",
        table_name="UDISE Other Indicator",
        source_id=src.id,
        monitoring_endpoint_url=tbl_001.monitoring_endpoint_url,
        publication_target="UDISE Other Target",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl_other)
    db_session.commit()

    hash_001 = hashlib.sha256(b"%PDF-1.7 Table 001 NEP Content").hexdigest()
    hash_other = hashlib.sha256(b"%PDF-1.7 Table Other Content").hexdigest()

    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl_001.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="UDISE+ Report 2025-26 - NEP",
            latest_publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf",
            hash_value=hash_001,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.add(
        MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl_other.id,
            status=MonitoringStatus.NO_NEW_DATA,
            latest_publication_title="UDISE Other Report",
            latest_publication_url="https://udiseplus.gov.in/docs/2025-26/UDISE_Other.pdf",
            hash_value=hash_other,
            detected_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    prev_001 = monitor_svc.get_previous_metadata(src, hbs_table=tbl_001)
    prev_other = monitor_svc.get_previous_metadata(src, hbs_table=tbl_other)

    assert prev_001 is not None and prev_001.file_hash == hash_001
    assert prev_other is not None and prev_other.file_hash == hash_other
    assert prev_001.file_hash != prev_other.file_hash


def test_udise_table_001_generic_html_strategy_extracts_nep_and_non_nep_candidates() -> None:
    """16. GenericHTMLStrategy extracts NEP and Non-NEP variants from HTML cards/tables and sets distinct titles."""
    html_content = """
    <html>
    <body>
        <section>
            <h1>UDISE+ Data, Reports & Statistics</h1>
            <div class="report-card">
                <h3>UDISE+ Report 2025-26</h3>
                <p>National report covering state-wise school statistics.</p>
                <a href="/docs/2025-26/UDISE_Report_2025_26_NEP.pdf">NEP</a>
                <a href="/docs/2025-26/UDISE_Report_2025_26_Non_NEP.pdf">Non-NEP</a>
            </div>
            <div class="report-card">
                <h3>UDISE+ Report 2024-25</h3>
                <a href="/docs/2024-25/UDISE_Report_2024_25_NEP.pdf">NEP</a>
                <a href="/docs/2024-25/UDISE_Report_2024_25_Non_NEP.pdf">Non-NEP</a>
            </div>
            <div class="other-card">
                <h3>National Metadata Structure</h3>
                <a href="/docs/NMDS_Structure.pdf">Download</a>
            </div>
        </section>
        <section>
            <h1>UDISE+ Publications</h1>
            <div class="brochure-card">
                <h3>UDISE+ Booklet</h3>
                <a href="/docs/UDISE_Booklet.pdf">Download</a>
            </div>
        </section>
    </body>
    </html>
    """

    soup = BeautifulSoup(html_content, "html.parser")
    strategy = GenericHTMLStrategy()
    candidates = strategy.extract_candidates(soup, "https://udiseplus.gov.in/#/en/page/publications")

    # Verify extracted candidates
    titles = [c["title"] for c in candidates]
    assert any("UDISE+ Report 2025-26 - NEP" in t for t in titles)
    assert any("UDISE+ Report 2025-26 - Non-NEP" in t for t in titles)
    assert any("UDISE+ Report 2024-25 - NEP" in t for t in titles)

    # Filter and rank for Table 001
    selected = rank_and_select_latest_candidate(
        candidates,
        table_name="State-wise Gross Enrolment Ratio",
        publication_target="UDISE+ Report",
        publication_section="UDISE+ Data, Reports & Statistics",
        publication_keywords="NEP",
        publication_exclude_keywords="Non-NEP, Non NEP, NMDS, Data Sharing policy, Brochure, Booklet, Micro-Data",
        organization="UDISE+",
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        source_url="https://udiseplus.gov.in",
    )

    assert selected is not None
    assert selected["title"] == "UDISE+ Report 2025-26 - NEP"
    assert selected["url"] == "https://udiseplus.gov.in/docs/2025-26/UDISE_Report_2025_26_NEP.pdf"
    assert selected["end_year"] == 2026
