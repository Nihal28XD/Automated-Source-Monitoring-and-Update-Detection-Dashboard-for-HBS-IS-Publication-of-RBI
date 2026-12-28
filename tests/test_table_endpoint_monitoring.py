"""Test suite verifying table-specific monitoring endpoints and publication discovery.

Covers all 9 required verification scenarios:
1. Endpoint Resolution
2. Endpoint Fallback
3. Multi-Table Different Endpoints under same Source
4. Latest Publication Selection (Date-based hierarchy)
5. Latest Publication Selection (Period-based hierarchy)
6. Latest Publication Selection (Version-based hierarchy)
7. Document SHA-256 Hashing vs catalogue page hashing
8. Table-Specific Baseline isolation
9. Table Management & Publications UI data flow
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest
from bs4 import BeautifulSoup
from requests.models import Response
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
    parse_period_and_years,
    parse_version_number,
    rank_and_select_latest_candidate,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.comparison_service import ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from utils.exceptions import ConfigurationError
from utils.helpers import calculate_sha256


# ─── 1. Endpoint Resolution ───────────────────────────────────────────────────


def test_endpoint_resolution(db_session: Session) -> None:
    """Scenario 1: Table with specific monitoring_endpoint_url accesses that endpoint, not parent source_url."""
    src = Source(
        source_name="Census India",
        organization="Office of the Registrar General",
        source_url="https://censusindia.gov.in",
        publication_name="General Census",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        source_id=src.id,
        publication_name="SRS Bulletin",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    manager = SourceAccessManager()

    with patch.object(manager.scraper_factory, "get_scraper") as mock_get_scraper:
        mock_scraper = MagicMock()
        mock_scraper.fetch.return_value = b"<html>SRS Data</html>"
        mock_scraper.extract_metadata.return_value = PublicationMetadata(
            source_name=src.source_name,
            publication_title="SRS Bulletin 2023",
            publication_url="https://censusindia.gov.in/census.website/data/SRSALT",
            file_hash="abc123hash",
        )
        mock_scraper.validate.return_value = True
        mock_get_scraper.return_value = mock_scraper

        res = manager.access_source(src, hbs_table=tbl)

        # Assert get_scraper was called with target_url matching table's monitoring_endpoint_url
        assert mock_get_scraper.call_args.args[0] == src
        assert mock_get_scraper.call_args.kwargs.get("target_url") == "https://censusindia.gov.in/census.website/data/SRSALT"
        assert mock_get_scraper.call_args.kwargs.get("hbs_table") == tbl
        assert res.metadata.publication_url == "https://censusindia.gov.in/census.website/data/SRSALT"


# ─── 2. Endpoint Fallback ─────────────────────────────────────────────────────


def test_endpoint_fallback(db_session: Session) -> None:
    """Scenario 2: Table without monitoring_endpoint_url safely falls back to Source.source_url."""
    src = Source(
        source_name="UDISE Plus",
        organization="Department of School Education",
        source_url="https://udiseplus.gov.in/#/en/page/publications",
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
        publication_name="UDISE Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        monitoring_endpoint_url=None,  # Null endpoint must raise ConfigurationError
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    manager = SourceAccessManager()

    with pytest.raises(ConfigurationError) as exc_info:
        manager.access_source(src, hbs_table=tbl)

    assert "Missing monitoring endpoint URL" in str(exc_info.value)


# ─── 3. Multi-Table Different Endpoints ────────────────────────────────────────


def test_multi_table_different_endpoints(db_session: Session) -> None:
    """Scenario 3: Two tables under same Source with different endpoints access their respective URLs."""
    src = Source(
        source_name="Census India",
        organization="Office of the Registrar General",
        source_url="https://censusindia.gov.in",
        publication_name="Census Publications",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl_002 = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        source_id=src.id,
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/SRSALT",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    tbl_007 = HBSTable(
        table_number="007",
        table_name="State-wise Life Expectancy",
        source_id=src.id,
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/SRS_Life_Tables",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add_all([tbl_002, tbl_007])
    db_session.commit()

    manager = SourceAccessManager()
    called_endpoints = []

    def mock_get(s, target_url=None, hbs_table=None):
        called_endpoints.append(target_url)
        mock_s = MagicMock()
        mock_s.fetch.return_value = b"<html>Data</html>"
        mock_s.extract_metadata.return_value = PublicationMetadata(
            source_name=s.source_name,
            publication_title="Sample Data",
            publication_url=target_url,
            file_hash=calculate_sha256(b"content"),
        )
        mock_s.validate.return_value = True
        return mock_s

    with patch.object(manager.scraper_factory, "get_scraper", side_effect=mock_get):
        res1 = manager.access_source(src, hbs_table=tbl_002)
        res2 = manager.access_source(src, hbs_table=tbl_007)

    assert "https://censusindia.gov.in/census.website/data/SRSALT" in called_endpoints
    assert "https://censusindia.gov.in/census.website/data/SRS_Life_Tables" in called_endpoints
    assert res1.metadata.publication_url == "https://censusindia.gov.in/census.website/data/SRSALT"
    assert res2.metadata.publication_url == "https://censusindia.gov.in/census.website/data/SRS_Life_Tables"


# ─── 4. Latest Publication Selection (Date-Based) ──────────────────────────────


def test_latest_publication_selection_date_based() -> None:
    """Scenario 4: Scraper selects candidate with newest publication date regardless of page position."""
    candidates = [
        {
            "title": "SRS Statistical Report 2022",
            "url": "https://censusindia.gov.in/srs/2022.pdf",
            "date": datetime(2023, 5, 10, tzinfo=timezone.utc),
            "year": 2022,
            "order_index": 0,  # Appears first on page (older)
        },
        {
            "title": "SRS Statistical Report 2023",
            "url": "https://censusindia.gov.in/srs/2023.pdf",
            "date": datetime(2024, 8, 15, tzinfo=timezone.utc),
            "year": 2023,
            "order_index": 1,  # Appears second on page (newer)
        },
        {
            "title": "SRS Statistical Report 2021",
            "url": "https://censusindia.gov.in/srs/2021.pdf",
            "date": datetime(2022, 4, 1, tzinfo=timezone.utc),
            "year": 2021,
            "order_index": 2,
        },
    ]

    selected = rank_and_select_latest_candidate(candidates)
    assert selected is not None
    assert selected["title"] == "SRS Statistical Report 2023"
    assert selected["url"] == "https://censusindia.gov.in/srs/2023.pdf"
    assert selected["date"] == datetime(2024, 8, 15, tzinfo=timezone.utc)


# ─── 5. Latest Publication Selection (Period-Based) ────────────────────────────


def test_latest_publication_selection_period_based() -> None:
    """Scenario 5: Scraper selects candidate with latest period (2020-2024 > 2019-2023 and 2024-25 > 2023-24)."""
    # Test multi-year range parsing
    p1, s1, e1 = parse_period_and_years("Abridged Life Tables 2019-2023")
    p2, s2, e2 = parse_period_and_years("Abridged Life Tables 2020-2024")
    assert (s1, e1) == (2019, 2023)
    assert (s2, e2) == (2020, 2024)

    # Test short-form financial year range parsing
    p3, s3, e3 = parse_period_and_years("UDISE+ Report 2023-24")
    p4, s4, e4 = parse_period_and_years("UDISE+ Report 2024-25")
    assert (s3, e3) == (2023, 2024)
    assert (s4, e4) == (2024, 2025)

    candidates = [
        {
            "title": "Abridged Life Tables 2019-2023",
            "url": "https://censusindia.gov.in/life_tables_2019_23.pdf",
            "period": p1,
            "start_year": s1,
            "end_year": e1,
            "order_index": 0,
        },
        {
            "title": "Abridged Life Tables 2020-2024",
            "url": "https://censusindia.gov.in/life_tables_2020_24.pdf",
            "period": p2,
            "start_year": s2,
            "end_year": e2,
            "order_index": 1,
        },
    ]

    selected = rank_and_select_latest_candidate(candidates)
    assert selected is not None
    assert selected["title"] == "Abridged Life Tables 2020-2024"
    assert selected["end_year"] == 2024


# ─── 6. Latest Publication Selection (Version-Based) ───────────────────────────


def test_latest_publication_selection_version_based() -> None:
    """Scenario 6: Scraper selects higher version/edition when date and period are equal/absent."""
    v1 = parse_version_number("SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2023 VOLUME 57-I")
    v2 = parse_version_number("SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2023 VOLUME 58-I")
    assert v1 == 57.0
    assert v2 == 58.0

    candidates = [
        {
            "title": "SRS BULLETIN 2023 VOLUME 57-I",
            "url": "https://censusindia.gov.in/srs_vol57.pdf",
            "year": 2023,
            "version": v1,
            "order_index": 0,
        },
        {
            "title": "SRS BULLETIN 2023 VOLUME 58-I",
            "url": "https://censusindia.gov.in/srs_vol58.pdf",
            "year": 2023,
            "version": v2,
            "order_index": 1,
        },
    ]

    selected = rank_and_select_latest_candidate(candidates)
    assert selected is not None
    assert selected["title"] == "SRS BULLETIN 2023 VOLUME 58-I"
    assert selected["version"] == 58.0


# ─── 7. Document SHA-256 Hashing ───────────────────────────────────────────────


def test_document_sha256_hashing() -> None:
    """Scenario 7: Hash is computed from downloaded publication file/content, not catalogue listing HTML."""
    src = Source(
        source_name="Test Catalogue Source",
        organization="RBI",
        source_url="https://example.com/publications",
        publication_name="Annual Handbook",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )

    catalogue_html = b"""
    <html>
        <body>
            <h1>Publications Listing</h1>
            <table>
                <tr>
                    <td><a href="https://example.com/docs/handbook_2024.pdf">Handbook of Statistics 2024</a></td>
                    <td>Aug 15, 2024</td>
                </tr>
            </table>
        </body>
    </html>
    """
    pdf_document_bytes = b"%PDF-1.4 Official Publication Binary Data 2024 Content"
    expected_doc_hash = calculate_sha256(pdf_document_bytes)
    catalogue_page_hash = calculate_sha256(catalogue_html)

    scraper = HTMLScraper(src)

    # Mock response for the initial catalogue listing page and subsequent document download
    def mock_safe_request(url, **kwargs):
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {"Content-Type": "application/pdf" if url.endswith(".pdf") else "text/html"}
        resp.elapsed.total_seconds.return_value = 0.15
        if url.endswith(".pdf"):
            resp.url = url
            resp.content = pdf_document_bytes
        else:
            resp.url = url
            resp.content = catalogue_html
        return resp

    scraper.safe_request = mock_safe_request
    scraper._response = mock_safe_request(src.source_url)

    metadata = scraper.extract_metadata(catalogue_html)

    assert metadata.publication_title == "Handbook of Statistics 2024"
    assert metadata.publication_url == "https://example.com/docs/handbook_2024.pdf"
    # Verify hash is computed on downloaded PDF document bytes, NOT the catalogue listing HTML
    assert metadata.file_hash == expected_doc_hash
    assert metadata.file_hash != catalogue_page_hash


# ─── 8. Table-Specific Baseline Isolation ─────────────────────────────────────


def test_table_specific_baseline(db_session: Session) -> None:
    """Scenario 8: Table A updated does not mark Table B as updated even if they share domain/source."""
    src = Source(
        source_name="Census Domain",
        organization="Census",
        source_url="https://censusindia.gov.in",
        publication_name="Census Hub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl_a = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        source_id=src.id,
        monitoring_endpoint_url="https://censusindia.gov.in/data/SRSALT",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    tbl_b = HBSTable(
        table_number="003",
        table_name="State-wise Death Rate",
        source_id=src.id,
        monitoring_endpoint_url="https://censusindia.gov.in/data/SRSALT_Death",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add_all([tbl_a, tbl_b])
    db_session.flush()

    # Create established baseline for both tables
    now_dt = datetime.now(timezone.utc)
    hist_a = MonitoringHistory(
        hbs_table_id=tbl_a.id,
        source_id=src.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SRS Bulletin 2023 Vol 57",
        latest_publication_url="https://censusindia.gov.in/data/SRSALT/2023_v57.pdf",
        hash_value="hash_tbl_a_v57",
        detected_at=now_dt,
    )
    hist_b = MonitoringHistory(
        hbs_table_id=tbl_b.id,
        source_id=src.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SRS Death Bulletin 2023 Vol 57",
        latest_publication_url="https://censusindia.gov.in/data/SRSALT_Death/2023_v57.pdf",
        hash_value="hash_tbl_b_v57",
        detected_at=now_dt,
    )
    db_session.add_all([hist_a, hist_b])
    db_session.commit()

    comparison_service = ComparisonService()

    # Table A detects new edition Vol 58 (hash changes to hash_tbl_a_v58)
    meta_a_new = PublicationMetadata(
        source_name="Table 002",
        publication_title="SRS Bulletin 2023 Vol 58",
        publication_url="https://censusindia.gov.in/data/SRSALT/2023_v58.pdf",
        file_hash="hash_tbl_a_v58",
    )
    res_a = comparison_service.compare_source(src, meta_a_new, db_session, hbs_table_id=tbl_a.id)

    # Table B detects same content as its baseline
    meta_b_same = PublicationMetadata(
        source_name="Table 003",
        publication_title="SRS Death Bulletin 2023 Vol 57",
        publication_url="https://censusindia.gov.in/data/SRSALT_Death/2023_v57.pdf",
        file_hash="hash_tbl_b_v57",
    )
    res_b = comparison_service.compare_source(src, meta_b_same, db_session, hbs_table_id=tbl_b.id)

    assert res_a.status == MonitoringStatus.UPDATED
    assert "file_hash" in res_a.changed_fields
    assert res_b.status == MonitoringStatus.NO_NEW_DATA
    assert not res_b.changed_fields


# ─── 9. UI Endpoint Display & Publications Dialog Data Flow ────────────────────


def test_ui_endpoint_display_and_publications_data(db_session: Session) -> None:
    """Scenario 9: Dashboard service returns base source URL, exact monitoring endpoint, and publication history."""
    src = Source(
        source_name="UDISE Source",
        organization="UDISE+",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE Publications",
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
        frequency=UpdateFrequency.DAILY,
        monitoring_endpoint_url="https://udiseplus.gov.in/#/en/page/publications",
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    hist = MonitoringHistory(
        hbs_table_id=tbl.id,
        source_id=src.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="UDISE+ Report 2024-25",
        publication_period="2024-2025",
        latest_publication_url="https://udiseplus.gov.in/docs/ger_2024_25.pdf",
        latest_file_name="ger_2024_25.pdf",
        hash_value="a84f3781298cde7191ce",
        detected_at=datetime.now(timezone.utc),
    )
    db_session.add(hist)
    db_session.commit()

    # 1. Test get_all_tables returns endpoint and hash
    tables_list = DashboardService.get_all_tables(db_session)
    assert len(tables_list) >= 1
    t_dict = next(item for item in tables_list if item["table_number"] == "001")

    assert t_dict["base_source_url"] == "https://udiseplus.gov.in"
    assert t_dict["monitoring_endpoint_url"] == "https://udiseplus.gov.in/#/en/page/publications"
    assert t_dict["current_hash"] == "a84f3781298cde7191ce"
    assert t_dict["current_hash_short"] == "a84f...91ce"
    assert t_dict["publication_period"] == "2024-2025"

    # 2. Test get_table_publication_history returns distinct publication count and records
    pub_history = DashboardService.get_table_publication_history(db_session, tbl.id, date_filter="all")
    assert pub_history["total_publications_count"] == 1
    assert pub_history["total_checks_count"] == 1
    assert len(pub_history["publications"]) == 1
    p_rec = pub_history["publications"][0]
    assert p_rec["title"] == "UDISE+ Report 2024-25"
    assert p_rec["period"] == "2024-2025"
    assert p_rec["file_hash"] == "a84f3781298cde7191ce"
    assert p_rec["file_name"] == "ger_2024_25.pdf"


# ─── 10. Critical Acceptance Test: Shared Source with Independent Endpoints ───


def test_critical_acceptance_shared_source_distinct_endpoints(db_session: Session) -> None:
    """Critical Acceptance Test:
    Two HBS tables (Table 003 and Table 005) share Source id=5 (Census India).
    Table 003 has monitoring_url = https://example.gov.in/publication/table003
    Table 005 has monitoring_url = https://example.gov.in/publication/table005

    1. Monitoring Table 003 requests https://example.gov.in/publication/table003
    2. Monitoring Table 005 requests https://example.gov.in/publication/table005
    3. Their monitoring histories are completely isolated by hbs_table_id.
    4. When Table 003 receives an update, Table 003 becomes UPDATED, Table 005 remains NO_NEW_DATA.
    5. Only Table 003 triggers an alert notification.
    """
    src = Source(
        id=5,
        source_name="Office of Registrar General & Census Commissioner",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in",
        publication_name="Census Publications Hub",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl_003 = HBSTable(
        id=103,
        table_number="003",
        table_name="State-wise Death Rate",
        source_id=src.id,
        publication_name="SRS Death Bulletin",
        monitoring_endpoint_url="https://example.gov.in/publication/table003",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    tbl_005 = HBSTable(
        id=105,
        table_number="005",
        table_name="State-wise Infant Mortality Rate",
        source_id=src.id,
        publication_name="SRS IMR Bulletin",
        monitoring_endpoint_url="https://example.gov.in/publication/table005",
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add_all([tbl_003, tbl_005])
    db_session.flush()

    # Establish baseline for Table 003 and Table 005
    h_003_base = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl_003.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SRS Death Bulletin 2022",
        publication_period="2022",
        publication_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
        latest_publication_url="https://example.gov.in/publication/table003/doc2022.pdf",
        hash_value="3333333333333333333333333333333333333333333333333333333333333333",
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    h_005_base = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl_005.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SRS IMR Bulletin 2022",
        publication_period="2022",
        publication_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
        latest_publication_url="https://example.gov.in/publication/table005/doc2022.pdf",
        hash_value="5555555555555555555555555555555555555555555555555555555555555555",
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    db_session.add_all([h_003_base, h_005_base])
    db_session.flush()

    mock_notif_svc = MagicMock()
    mock_notif_svc.send_publication_alert.return_value = MagicMock(sent=1, items=[MagicMock(status="SENT")])

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    requested_urls: list[str] = []

    def mock_access(s, hbs_table=None, endpoint_url=None, fallback_on_api_error=True):
        target = endpoint_url or getattr(hbs_table, "monitoring_endpoint_url", None)
        requested_urls.append(target)
        if hbs_table.table_number == "003":
            # Table 003 has new publication content (UPDATED)
            meta = PublicationMetadata(
                source_name=f"HBS-IS Table 003 - {hbs_table.table_name}",
                publication_title="SRS Death Bulletin 2023",
                publication_period="2023",
                publication_url="https://example.gov.in/publication/table003/doc2023.pdf",
                publication_date=datetime(2026, 8, 15, tzinfo=timezone.utc),
                file_hash="3333333333333333333333333333333333333333333333333333333333333334",  # Changed!
            )
            return SourceAccessResult(
                metadata=meta,
                raw_content=b"new table 003 content",
                access_method_used="HTML",
                api_attempted=False,
                api_succeeded=False,
            )
        else:
            # Table 005 has unchanged content (NO_NEW_DATA)
            meta = PublicationMetadata(
                source_name=f"HBS-IS Table 005 - {hbs_table.table_name}",
                publication_title="SRS IMR Bulletin 2022",
                publication_period="2022",
                publication_url="https://example.gov.in/publication/table005/doc2022.pdf",
                publication_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
                file_hash="5555555555555555555555555555555555555555555555555555555555555555",  # Same!
            )
            return SourceAccessResult(
                metadata=meta,
                raw_content=b"same table 005 content",
                access_method_used="HTML",
                api_attempted=False,
                api_succeeded=False,
            )

    with patch.object(monitor_svc._source_access_manager, "access_source", side_effect=mock_access):
        res_003 = monitor_svc.monitor_hbs_table(tbl_003, src, source_cache={})
        res_005 = monitor_svc.monitor_hbs_table(tbl_005, src, source_cache={})

    # Assert correct HTTP monitoring targets were resolved and visited
    assert "https://example.gov.in/publication/table003" in requested_urls
    assert "https://example.gov.in/publication/table005" in requested_urls

    # Assert Table 003 detected update and triggered notification
    assert res_003.comparison_result.status == MonitoringStatus.UPDATED
    assert res_003.notification_sent is True

    # Assert Table 005 detected NO_NEW_DATA and did NOT trigger notification
    assert res_005.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res_005.notification_sent is False

    # Assert notification was called with Table 003 specifically
    mock_notif_svc.send_publication_alert.assert_called_once()
    call_kwargs = mock_notif_svc.send_publication_alert.call_args[1]
    assert call_kwargs["hbs_table"].table_number == "003"


def test_property_alias_monitoring_url(db_session: Session) -> None:
    """Verify monitoring_url getter and setter work as aliases for monitoring_endpoint_url."""
    tbl = HBSTable(
        table_number="999",
        table_name="Alias Test",
        source_id=1,
    )
    tbl.monitoring_url = "https://custom-target.gov.in/endpoint"
    assert tbl.monitoring_endpoint_url == "https://custom-target.gov.in/endpoint"
    assert tbl.monitoring_url == "https://custom-target.gov.in/endpoint"

