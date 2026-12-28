"""Comprehensive test suite for publication candidate relevance validation and matching.

Verifies:
1. UDISE+ endpoint + UDISE publication -> ACCEPT
2. UDISE+ endpoint + RBI WSS PDF -> REJECT (Domain/Org/Topic mismatch)
3. Census SRSALT endpoint + SRS Abridged Life Tables -> ACCEPT
4. Same government organization but unrelated publication -> REJECT (Topic mismatch)
5. Publication hosted on legitimate document subdomain -> ACCEPT (Valid subdomain relationship)
6. No relevant candidate -> Safe NO_NEW_DATA status, no email
7. Irrelevant candidate must never update baseline hash
8. Irrelevant candidate must never trigger email alert
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    extract_hostname,
    extract_registered_domain,
    filter_and_validate_candidates,
    is_domain_consistent,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.comparison_service import ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from utils.helpers import calculate_sha256


# ============================================================================
# 1. UDISE+ Endpoint + UDISE Publication -> ACCEPT
# ============================================================================


def test_udise_endpoint_accepts_udise_publication() -> None:
    """Scenario 1: Candidate from UDISE+ endpoint matching UDISE table is accepted."""
    candidate = {
        "title": "Publications & Statistics | UDISE+ Report 2024-25 - NEP Structure | Table 6.1: Gross Enrolment Ratio (GER)",
        "url": "https://udiseplus.gov.in/docs/udise_report_2024_25.pdf",
    }
    is_valid, reason = validate_candidate_relevance(
        candidate=candidate,
        table_name="State-wise Gross Enrolment Ratio",
        publication_name="UDISE+ Report 2024-25 - NEP Structure",
        organization="UDISE+",
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        source_url="https://udiseplus.gov.in",
    )

    assert is_valid is True
    assert "matches domain" in reason.lower()

    accepted, rejected = filter_and_validate_candidates(
        [candidate],
        table_name="State-wise Gross Enrolment Ratio",
        publication_name="UDISE+ Report 2024-25",
        organization="UDISE+",
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
    )

    assert len(accepted) == 1
    assert len(rejected) == 0
    assert accepted[0]["title"] == candidate["title"]


# ============================================================================
# 2. UDISE+ Endpoint + RBI WSS PDF -> REJECT
# ============================================================================


def test_udise_endpoint_rejects_rbi_wss_publication() -> None:
    """Scenario 2: RBI Weekly Statistical Supplement candidate is rejected for UDISE+ table."""
    candidate = {
        "title": "WSS Report - August 07, 2026",
        "url": "https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/WSS12345.PDF",
    }
    is_valid, reason = validate_candidate_relevance(
        candidate=candidate,
        table_name="State-wise Gross Enrolment Ratio",
        publication_name="UDISE+ Report 2024-25",
        organization="UDISE+",
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        source_url="https://udiseplus.gov.in",
    )

    assert is_valid is False
    assert "does not match configured hbs-is table" in reason.lower()

    accepted, rejected = filter_and_validate_candidates(
        [candidate],
        table_name="State-wise Gross Enrolment Ratio",
        publication_name="UDISE+ Report 2024-25",
        organization="UDISE+",
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
    )

    assert len(accepted) == 0
    assert len(rejected) == 1
    assert rejected[0]["decision"] == "REJECTED"
    assert "rejection_reason" in rejected[0]
    assert "rbidocs.rbi.org.in" in rejected[0]["rejection_reason"] or "Reserve Bank" in rejected[0]["rejection_reason"]


# ============================================================================
# 3. Census SRSALT Endpoint + SRS Abridged Life Tables -> ACCEPT
# ============================================================================


def test_census_srsalt_endpoint_accepts_srs_abridged_life_tables() -> None:
    """Scenario 3: SRS Abridged Life Tables candidate on Census SRSALT endpoint is accepted."""
    candidate = {
        "title": "SAMPLE REGISTRATION SYSTEM (SRS)-ABRIDGED LIFE TABLES 2020-2024",
        "url": "https://censusindia.gov.in/census.website/data/SRSALT/life_tables_2020_24.pdf",
    }
    is_valid, reason = validate_candidate_relevance(
        candidate=candidate,
        table_name="State-wise Life Expectancy",
        publication_name="SAMPLE REGISTRATION SYSTEM (SRS)-ABRIDGED LIFE TABLES 2019-2023",
        organization="Office of the Registrar General & Census Commissioner",
        endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
        source_url="https://censusindia.gov.in",
    )

    assert is_valid is True
    assert "matches domain" in reason.lower()

    accepted, rejected = filter_and_validate_candidates(
        [candidate],
        table_name="State-wise Life Expectancy",
        publication_name="SAMPLE REGISTRATION SYSTEM (SRS)-ABRIDGED LIFE TABLES 2019-2023",
        organization="Office of the Registrar General & Census Commissioner",
        endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
    )

    assert len(accepted) == 1
    assert len(rejected) == 0
    assert accepted[0]["title"] == candidate["title"]


# ============================================================================
# 4. Same Government Organization but Unrelated Publication -> REJECT
# ============================================================================


def test_same_organization_unrelated_publication_rejected() -> None:
    """Scenario 4: Unrelated publication from same organization (IMR Bulletin vs Life Expectancy) is rejected."""
    candidate = {
        "title": "SAMPLE REGISTRATION SYSTEM (SRS)-INFANT MORTALITY RATE BULLETIN 2023",
        "url": "https://censusindia.gov.in/census.website/data/SRS_IMR/imr_2023.pdf",
    }
    is_valid, reason = validate_candidate_relevance(
        candidate=candidate,
        table_name="State-wise Life Expectancy",
        publication_name="SAMPLE REGISTRATION SYSTEM (SRS)-ABRIDGED LIFE TABLES 2019-2023",
        organization="Office of the Registrar General & Census Commissioner",
        endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
        source_url="https://censusindia.gov.in",
    )

    assert is_valid is False
    assert "does not match" in reason.lower()
    assert "infant" in reason.lower() or "life expectancy" in reason.lower()

    accepted, rejected = filter_and_validate_candidates(
        [candidate],
        table_name="State-wise Life Expectancy",
        publication_name="SAMPLE REGISTRATION SYSTEM (SRS)-ABRIDGED LIFE TABLES 2019-2023",
        organization="Office of the Registrar General & Census Commissioner",
        endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
    )

    assert len(accepted) == 0
    assert len(rejected) == 1
    assert rejected[0]["decision"] == "REJECTED"


# ============================================================================
# 5. Publication Hosted on Legitimate Document Subdomain -> ACCEPT
# ============================================================================


def test_publication_hosted_on_legitimate_subdomain_accepted() -> None:
    """Scenario 5: Publication on legitimate document subdomain (docs.censusindia.gov.in) is accepted."""
    # Verify domain consistency helper
    consistent, dom_reason = is_domain_consistent(
        endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
        candidate_url="https://docs.censusindia.gov.in/files/life_tables_2020_24.pdf",
        organization="Office of the Registrar General & Census Commissioner",
    )
    assert consistent is True
    assert "subdomain" in dom_reason.lower() or "matches" in dom_reason.lower()

    candidate = {
        "title": "SAMPLE REGISTRATION SYSTEM (SRS)-ABRIDGED LIFE TABLES 2020-2024",
        "url": "https://docs.censusindia.gov.in/files/life_tables_2020_24.pdf",
    }
    is_valid, reason = validate_candidate_relevance(
        candidate=candidate,
        table_name="State-wise Life Expectancy",
        publication_name="SAMPLE REGISTRATION SYSTEM (SRS)-ABRIDGED LIFE TABLES 2019-2023",
        organization="Office of the Registrar General & Census Commissioner",
        endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
    )

    assert is_valid is True
    assert "matches domain" in reason.lower()


# ============================================================================
# 6. No Relevant Candidate -> Safe NO_NEW_DATA / Suppressed Alert
# ============================================================================


def test_no_relevant_candidate_returns_safe_status(db_session: Session) -> None:
    """Scenario 6: When webpage has only irrelevant items, status is safe NO_NEW_DATA and no email is sent."""
    src = Source(
        source_name="UDISE Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=src.id,
        publication_name="UDISE+ Report 2024-25",
        publication_type=PublicationType.HTML,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    # Webpage HTML containing only unrelated RBI WSS publication link
    html_with_irrelevant_pub = b"""
    <html>
        <body>
            <h1>Publications</h1>
            <a href="https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/WSS08082026.pdf">Weekly Statistical Supplement - Aug 08, 2026</a>
        </body>
    </html>
    """

    scraper = HTMLScraper(src, hbs_table=tbl)

    resp_mock = MagicMock()
    resp_mock.status_code = 200
    resp_mock.url = "https://udiseplus.gov.in/#/en/page/publications"
    resp_mock.elapsed.total_seconds.return_value = 0.1
    scraper._response = resp_mock

    metadata = scraper.extract_metadata(html_with_irrelevant_pub)

    assert metadata.publication_title is None
    assert metadata.file_hash is None
    assert metadata.remarks == "No relevant publication candidate found."
    assert len(metadata.rejected_candidates or []) == 1
    assert metadata.rejected_candidates[0]["decision"] == "REJECTED"

    # Verify MonitorService handles this without marking UPDATED
    mock_notif = MagicMock()
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif,
        notification_recipient="officer@rbi.org.in",
    )

    with patch.object(
        monitor_svc._source_access_manager,
        "access_source",
        return_value=SourceAccessResult(
            metadata=metadata,
            raw_content=html_with_irrelevant_pub,
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
        ),
    ):
        result = monitor_svc.monitor_hbs_table(tbl, src, source_cache={})

    assert result.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.NO_NEW_DATA)
    assert result.notification_sent is False
    mock_notif.send_publication_alert.assert_not_called()


# ============================================================================
# 7. Irrelevant Candidate Must Never Update the Baseline Hash
# ============================================================================


def test_irrelevant_candidate_never_updates_baseline_hash(db_session: Session) -> None:
    """Scenario 7: Established baseline hash is never updated or overwritten by irrelevant candidate."""
    src = Source(
        source_name="UDISE Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=src.id,
        publication_name="UDISE+ Report 2024-25",
        publication_type=PublicationType.HTML,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    # Established baseline from previous run
    baseline_hash = "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff"
    hist_baseline = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="UDISE+ Report 2023-24",
        publication_period="2023-2024",
        publication_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
        latest_publication_url="https://udiseplus.gov.in/docs/ger_2023_24.pdf",
        hash_value=baseline_hash,
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    db_session.add(hist_baseline)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    # Encounter irrelevant RBI candidate
    irrelevant_meta = PublicationMetadata(
        source_name="UDISE Source",
        publication_title=None,
        file_hash=None,
        remarks="No relevant publication candidate found.",
    )

    with patch.object(
        monitor_svc._source_access_manager,
        "access_source",
        return_value=SourceAccessResult(
            metadata=irrelevant_meta,
            raw_content=b"irrelevant html",
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
        ),
    ):
        res = monitor_svc.monitor_hbs_table(tbl, src, source_cache={})

    assert res.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.NO_NEW_DATA)

    # Lookup previous metadata afterwards -> baseline hash must STILL be the original baseline hash
    prev_meta = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert prev_meta is not None
    assert prev_meta.file_hash == baseline_hash
    assert prev_meta.publication_title == "UDISE+ Report 2023-24"


# ============================================================================
# 8. Irrelevant Candidate Must Never Trigger Email
# ============================================================================


def test_irrelevant_candidate_never_triggers_email(db_session: Session) -> None:
    """Scenario 8: Irrelevant candidate discovery strictly suppresses email alert dispatch."""
    src = Source(
        source_name="UDISE Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=src.id,
        publication_name="UDISE+ Report 2024-25",
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    mock_notification_svc = MagicMock()
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notification_svc,
        notification_recipient="officer@rbi.org.in",
    )

    irrelevant_meta = PublicationMetadata(
        source_name="UDISE Source",
        publication_title=None,
        file_hash=None,
        remarks="No relevant publication candidate found.",
    )

    with patch.object(
        monitor_svc._source_access_manager,
        "access_source",
        return_value=SourceAccessResult(
            metadata=irrelevant_meta,
            raw_content=b"<html><a href='https://rbidocs.rbi.org.in/WSS.pdf'>WSS</a></html>",
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
        ),
    ):
        res = monitor_svc.monitor_hbs_table(tbl, src, source_cache={})

    assert res.notification_sent is False
    mock_notification_svc.send_publication_alert.assert_not_called()
