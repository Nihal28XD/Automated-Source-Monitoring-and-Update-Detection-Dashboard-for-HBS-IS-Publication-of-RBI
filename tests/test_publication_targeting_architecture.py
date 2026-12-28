"""Comprehensive test suite for the General Publication-Targeting Architecture across HBS-IS tables."""

import pytest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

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
    filter_and_validate_candidates,
    is_domain_consistent,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


# =========================================================================
# 1. Multi-Publication Endpoint: NITI Aayog (SDG vs MPI)
# =========================================================================

def test_niti_sdg_table_selects_sdg_and_rejects_mpi():
    """Table configured for SDG Index selects SDG candidate and rejects MPI candidate."""
    candidates = [
        {
            "title": "National Multidimensional Poverty Index 2023",
            "url": "https://www.niti.gov.in/sites/default/files/2023-07/MPI_2023.pdf",
            "date": datetime(2023, 7, 17, tzinfo=timezone.utc),
            "order_index": 0,
        },
        {
            "title": "SDG India Index & Dashboard 2023-24",
            "url": "https://www.niti.gov.in/sites/default/files/2024-07/SDG_India_Index_2023-24.pdf",
            "date": datetime(2024, 7, 12, tzinfo=timezone.utc),
            "order_index": 1,
        },
        {
            "title": "North Eastern Region District SDG Index 2021-22",
            "url": "https://www.niti.gov.in/sites/default/files/2021-08/NER_SDG_2021.pdf",
            "date": datetime(2021, 8, 25, tzinfo=timezone.utc),
            "order_index": 2,
        },
    ]

    # Target: SDG India Index (excluding MPI and NER)
    accepted, rejected = filter_and_validate_candidates(
        candidates,
        table_name="State-wise Sustainable Development Goals Index",
        organization="NITI Aayog",
        publication_target="SDG India Index",
        publication_exclude_keywords="Multidimensional Poverty, North Eastern Region, NER",
        endpoint_url="https://www.niti.gov.in/divisions/division/sustainable-development-goal",
    )

    assert len(accepted) == 1
    assert accepted[0]["title"] == "SDG India Index & Dashboard 2023-24"
    assert len(rejected) == 2

    # Selected candidate is the SDG India Index
    selected = rank_and_select_latest_candidate(
        candidates,
        table_name="State-wise Sustainable Development Goals Index",
        organization="NITI Aayog",
        publication_target="SDG India Index",
        publication_exclude_keywords="Multidimensional Poverty, North Eastern Region, NER",
        endpoint_url="https://www.niti.gov.in/divisions/division/sustainable-development-goal",
    )
    assert selected is not None
    assert selected["title"] == "SDG India Index & Dashboard 2023-24"


def test_niti_mpi_table_selects_mpi_and_rejects_sdg():
    """Table configured for Multidimensional Poverty Index selects MPI and rejects SDG candidate."""
    candidates = [
        {
            "title": "SDG India Index & Dashboard 2023-24",
            "url": "https://www.niti.gov.in/sites/default/files/2024-07/SDG_India_Index_2023-24.pdf",
            "date": datetime(2024, 7, 12, tzinfo=timezone.utc),
            "order_index": 0,
        },
        {
            "title": "National Multidimensional Poverty Index: A Progress Review 2023",
            "url": "https://www.niti.gov.in/sites/default/files/2023-07/MPI_2023.pdf",
            "date": datetime(2023, 7, 17, tzinfo=timezone.utc),
            "order_index": 1,
        },
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        table_name="Multidimensional Poverty Index by State",
        organization="NITI Aayog",
        publication_target="National Multidimensional Poverty Index",
        publication_exclude_keywords="SDG India Index",
        endpoint_url="https://www.niti.gov.in/divisions/division/sustainable-development-goal",
    )
    assert selected is not None
    assert selected["title"] == "National Multidimensional Poverty Index: A Progress Review 2023"


# =========================================================================
# 2. Multi-Publication Endpoint: Census India (Life Tables vs IMR)
# =========================================================================

def test_census_life_tables_selects_abridged_and_rejects_imr_bulletin():
    """Census SRS catalogue candidate filtering for Abridged Life Tables."""
    candidates = [
        {
            "title": "SRS Statistical Bulletin 2023: Infant Mortality Rate",
            "url": "https://censusindia.gov.in/nada/index.php/catalog/44120/download/47780/SRS_IMR_2023.pdf",
            "date": datetime(2024, 5, 10, tzinfo=timezone.utc),
            "order_index": 0,
        },
        {
            "title": "SRS Based Abridged Life Tables 2018-2022",
            "url": "https://censusindia.gov.in/nada/index.php/catalog/44118/download/47778/SRS_Life_Tables_2018-2022.pdf",
            "date": datetime(2024, 1, 15, tzinfo=timezone.utc),
            "order_index": 1,
        },
        {
            "title": "SRS Based Abridged Life Tables 2017-2021",
            "url": "https://censusindia.gov.in/nada/index.php/catalog/44000/download/47600/SRS_Life_Tables_2017-2021.pdf",
            "date": datetime(2023, 3, 10, tzinfo=timezone.utc),
            "order_index": 2,
        },
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        table_name="Expectation of Life at Birth",
        organization="Office of the Registrar General & Census Commissioner, India",
        publication_target="SRS Based Abridged Life Tables",
        publication_exclude_keywords="Infant Mortality, Maternal Mortality, Birth Rate",
        endpoint_url="https://censusindia.gov.in/census.website/data/srs",
    )
    assert selected is not None
    assert selected["title"] == "SRS Based Abridged Life Tables 2018-2022"


def test_census_imr_table_selects_imr_and_rejects_life_tables():
    """Census SRS catalogue candidate filtering for Infant Mortality Rate."""
    candidates = [
        {
            "title": "SRS Based Abridged Life Tables 2018-2022",
            "url": "https://censusindia.gov.in/nada/index.php/catalog/44118/download/47778/SRS_Life_Tables_2018-2022.pdf",
            "date": datetime(2024, 1, 15, tzinfo=timezone.utc),
            "order_index": 0,
        },
        {
            "title": "SRS Statistical Bulletin: Infant Mortality Rate 2023",
            "url": "https://censusindia.gov.in/nada/index.php/catalog/44120/download/47780/SRS_IMR_2023.pdf",
            "date": datetime(2024, 5, 10, tzinfo=timezone.utc),
            "order_index": 1,
        },
    ]

    selected = rank_and_select_latest_candidate(
        candidates,
        table_name="Infant Mortality Rate by State",
        organization="Office of the Registrar General & Census Commissioner, India",
        publication_target="SRS Statistical Bulletin: Infant Mortality Rate",
        publication_exclude_keywords="Abridged Life Tables",
        endpoint_url="https://censusindia.gov.in/census.website/data/srs",
    )
    assert selected is not None
    assert selected["title"] == "SRS Statistical Bulletin: Infant Mortality Rate 2023"


# =========================================================================
# 3. UDISE+ and Cross-Organization Conflict Prevention
# =========================================================================

def test_udise_endpoint_accepts_ger_and_rejects_rbi_wss():
    """UDISE+ Table 001 accepts GER candidate and rejects cross-organization RBI WSS link."""
    candidates = [
        {
            "title": "WSS Report - August 07, 2026",
            "url": "https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/08WSS07082026.PDF",
            "date": datetime(2026, 8, 7, tzinfo=timezone.utc),
            "order_index": 0,
        },
        {
            "title": "UDISE+ Flash Statistics 2023-24: Gross Enrolment Ratio",
            "url": "https://udiseplus.gov.in/documents/UDISE_Flash_Stats_2023_24.pdf",
            "date": datetime(2024, 6, 1, tzinfo=timezone.utc),
            "order_index": 1,
        },
    ]

    accepted, rejected = filter_and_validate_candidates(
        candidates,
        table_name="State-wise Gross Enrolment Ratio",
        organization="UDISE+",
        publication_target="UDISE+ Flash Statistics",
        publication_keywords="Gross Enrolment Ratio, GER",
        publication_exclude_keywords="Weekly Statistical Supplement, WSS, RBI",
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        source_url="https://udiseplus.gov.in",
    )

    assert len(accepted) == 1
    assert accepted[0]["title"] == "UDISE+ Flash Statistics 2023-24: Gross Enrolment Ratio"
    assert len(rejected) == 1
    assert "WSS" in rejected[0]["title"]


# =========================================================================
# 4. Section Context Matching
# =========================================================================

def test_section_targeting_matches_correct_candidate():
    """Candidate is accepted only when section context matches publication_section."""
    candidates = [
        {
            "title": "Annual Report 2023-24",
            "url": "https://example.gov.in/reports/annual_2024.pdf",
            "section": "Financial Statistics",
            "order_index": 0,
        },
        {
            "title": "Annual Report 2023-24",
            "url": "https://example.gov.in/reports/school_2024.pdf",
            "section": "School Education Reports",
            "order_index": 1,
        },
    ]

    accepted, rejected = filter_and_validate_candidates(
        candidates,
        table_name="Gross Enrolment Ratio",
        organization="Department of School Education",
        publication_target="Annual Report",
        publication_section="School Education Reports",
        endpoint_url="https://example.gov.in/publications",
    )

    assert len(accepted) == 1
    assert accepted[0]["url"] == "https://example.gov.in/reports/school_2024.pdf"
    assert len(rejected) == 1
    assert "section" in rejected[0]["reason"].lower()


# =========================================================================
# 5. Domain Consistency & Subdomain Support
# =========================================================================

def test_domain_consistency_supports_official_subdomains_and_rejects_third_party():
    """Official subdomains (rbidocs.rbi.org.in) accepted; cross-domain rejected."""
    ok_subdomain, _ = is_domain_consistent(
        endpoint_url="https://rbi.org.in/Scripts/WSSView.aspx",
        candidate_url="https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/WSS12345.PDF",
        organization="Reserve Bank of India",
    )
    assert ok_subdomain is True

    bad_domain, msg = is_domain_consistent(
        endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        candidate_url="https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/WSS12345.PDF",
        organization="UDISE+",
    )
    assert bad_domain is False
    assert "does not belong" in msg


# =========================================================================
# 6. Zero Matching Candidates - Safe Status & Baseline Preservation
# =========================================================================

def test_zero_matching_candidates_safe_behavior(db_session):
    """When 0 candidates match, status is NO_NEW_DATA, baseline hash is preserved, and no email is sent."""
    src = Source(
        source_name="NITI SDG Source",
        organization="NITI Aayog",
        source_url="https://www.niti.gov.in",
        publication_name="SDG Index",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="010",
        table_name="State-wise SDG Index",
        source_id=src.id,
        frequency=UpdateFrequency.DAILY,
        monitoring_endpoint_url="https://www.niti.gov.in/sdg",
        publication_target="SDG India Index",
        publication_exclude_keywords="Multidimensional Poverty",
    )
    db_session.add(tbl)
    db_session.flush()

    # Historical baseline
    hist = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.UPDATED,
        hash_value="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        latest_publication_title="SDG India Index 2023",
        detected_at=datetime.now(timezone.utc),
    )
    db_session.add(hist)
    db_session.flush()

    from scrapers.source_access import SourceAccessResult
    access_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="NITI Aayog",
            publication_title=None,
            file_hash=None,
            remarks="No relevant publication candidate found.",
            candidates_found=3,
            accepted_candidates=[],
            rejected_candidates=[{"title": "MPI 2023", "reason": "Excluded"}],
        ),
        raw_content=b"<html>...</html>",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(email_service=MagicMock()),
    )
    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=access_res):
        res = monitor_svc.monitor_hbs_table(source=src, hbs_table=tbl)

    assert res.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.NO_NEW_DATA)
    assert res.notification_sent is False

    # Baseline hash in history must still be the original valid hash
    prev_meta = monitor_svc.get_previous_metadata(src, hbs_table=tbl)
    assert prev_meta is not None
    assert prev_meta.file_hash == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


# =========================================================================
# 7. Quality Control Metrics & UI Incomplete Filter
# =========================================================================

def test_publication_configuration_quality_control_metrics(db_session):
    """Quality control stats correctly distinguish configured vs incomplete tables."""
    src = Source(
        source_name="Sample Source",
        organization="Sample Org",
        source_url="https://sample.gov.in",
        publication_name="Sample Pub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    # 1. Configured table
    tbl1 = HBSTable(
        table_number="201",
        table_name="Table Fully Configured",
        source_id=src.id,
        monitoring_endpoint_url="https://sample.gov.in/endpoint1",
        publication_target="Annual Series",
    )
    # 2. Missing target
    tbl2 = HBSTable(
        table_number="202",
        table_name="Table Missing Target",
        source_id=src.id,
        monitoring_endpoint_url="https://sample.gov.in/endpoint2",
        publication_target=None,
    )
    # 3. Missing endpoint
    tbl3 = HBSTable(
        table_number="203",
        table_name="Table Missing Endpoint",
        source_id=src.id,
        monitoring_endpoint_url=None,
        publication_target="Special Bulletin",
    )
    # 4. Missing both
    tbl4 = HBSTable(
        table_number="204",
        table_name="Table Missing Both",
        source_id=src.id,
        monitoring_endpoint_url=None,
        publication_target=None,
    )
    db_session.add_all([tbl1, tbl2, tbl3, tbl4])
    db_session.flush()

    stats = DashboardService.get_publication_configuration_stats(db_session)
    assert stats["configured_count"] == 1
    assert stats["missing_target_count"] == 1
    assert stats["missing_endpoint_count"] == 1
    assert stats["missing_both_count"] == 1
    assert len(stats["incomplete_tables"]) == 3


# =========================================================================
# 8. Add and Edit Table Persistence
# =========================================================================

def test_add_and_update_table_persists_publication_targeting_fields(db_session):
    """Adding and updating a table correctly persists all 4 publication targeting configuration fields."""
    ok, msg = DashboardService.add_new_table(
        session=db_session,
        table_number="301",
        table_name="State-wise Solar Capacity",
        organization="MNRE",
        source_url="https://mnre.gov.in",
        monitoring_endpoint_url="https://mnre.gov.in/reports/solar",
        publication_target="Solar Power Deployment Report",
        publication_section="Grid Connected Solar",
        publication_keywords="solar, mw, capacity",
        publication_exclude_keywords="wind, thermal, biomass",
        frequency="MONTHLY",
        expected_release_day=15,
    )
    assert ok is True

    tbl = db_session.query(HBSTable).filter(HBSTable.table_number == "301").one()
    assert tbl.publication_target == "Solar Power Deployment Report"
    assert tbl.publication_section == "Grid Connected Solar"
    assert tbl.publication_keywords == "solar, mw, capacity"
    assert tbl.publication_exclude_keywords == "wind, thermal, biomass"

    # Update configuration
    DashboardService.update_table_configuration(
        session=db_session,
        table_id=tbl.id,
        table_name="State-wise Solar Capacity (Updated)",
        frequency="DAILY",
        access_method="HTML",
        api_url=None,
        expected_release_month=0,
        expected_release_day=0,
        active=True,
        publication_target="National Solar Deployment Report v2",
        publication_section="Solar Rooftop & Ground Mounted",
        publication_keywords="solar, pv, gwh",
        publication_exclude_keywords="wind, nuclear",
    )

    db_session.refresh(tbl)
    assert tbl.publication_target == "National Solar Deployment Report v2"
    assert tbl.publication_section == "Solar Rooftop & Ground Mounted"
    assert tbl.publication_keywords == "solar, pv, gwh"
    assert tbl.publication_exclude_keywords == "wind, nuclear"


# =========================================================================
# 9. Email Notification Includes Publication Target
# =========================================================================

def test_email_notification_includes_publication_target(db_session):
    """Publication target is explicitly presented in alert emails."""
    src = Source(
        source_name="NITI SDG Source",
        organization="NITI Aayog",
        source_url="https://niti.gov.in",
        publication_name="SDG Index",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="010",
        table_name="Sustainable Development Goals",
        source_id=src.id,
        monitoring_endpoint_url="https://niti.gov.in/sdg",
        publication_target="SDG India Index & Dashboard",
    )
    db_session.add(tbl)
    db_session.flush()

    mock_email = MagicMock()
    notif_svc = NotificationService(email_service=mock_email, default_recipients=["analyst@rbi.org.in"])

    current_meta = PublicationMetadata(
        source_name="NITI SDG Source",
        publication_title="SDG India Index 2023-24",
        publication_period="2023-24",
        publication_url="https://niti.gov.in/sdg-2024.pdf",
        file_hash="11223344556677889900aabbccddeeff",
    )

    notif_svc.send_publication_alert(
        source=src,
        metadata=current_meta,
        session=db_session,
        hbs_table=tbl,
        recipients=["analyst@rbi.org.in"],
    )

    assert mock_email.send_html_email.called
    call_kwargs = mock_email.send_html_email.call_args.kwargs
    assert "Publication Target: SDG India Index & Dashboard" in call_kwargs["text_body"]
    assert "SDG India Index & Dashboard" in call_kwargs["html_body"]


# =========================================================================
# 10. Publication History Dialog Separates Accepted & Rejected
# =========================================================================

def test_table_publication_history_reports_accepted_and_rejected(db_session):
    """DashboardService.get_table_publication_history returns accepted publications and rejected candidates."""
    src = Source(
        source_name="UDISE Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="State-wise GER",
        source_id=src.id,
        monitoring_endpoint_url="https://udiseplus.gov.in/publications",
        publication_target="UDISE+ Flash Statistics",
    )
    db_session.add(tbl)
    db_session.flush()

    # 1. Accepted history record
    h1 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.UPDATED,
        hash_value="aaaa1111bbbb2222",
        latest_publication_title="UDISE+ Flash Statistics 2023-24",
        publication_period="2023-24",
        detected_at=datetime(2024, 6, 1, tzinfo=timezone.utc),
    )
    # 2. Rejected candidate check record
    h2 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value=None,
        latest_publication_title="WSS Report August 2026",
        remarks="REJECTED: Candidate domain/markers conflict with UDISE+.",
        detected_at=datetime(2024, 6, 2, tzinfo=timezone.utc),
    )
    db_session.add_all([h1, h2])
    db_session.flush()

    res = DashboardService.get_table_publication_history(db_session, table_id=tbl.id)
    assert len(res["accepted_publications"]) == 1
    assert res["accepted_publications"][0]["title"] == "UDISE+ Flash Statistics 2023-24"
    assert len(res["rejected_candidates"]) == 1
    assert "WSS" in res["rejected_candidates"][0]["title"]
    assert res["table"]["publication_target"] == "UDISE+ Flash Statistics"
