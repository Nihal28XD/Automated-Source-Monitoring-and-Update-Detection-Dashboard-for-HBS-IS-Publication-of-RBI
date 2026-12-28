"""Comprehensive test suite for the Refined Publication-Targeting Architecture.

Verifies end-to-end monitoring behavior:
1. Monitoring Endpoint resolution per table.
2. Publication candidate discovery from HTML, PDF, API, and Excel sources.
3. Candidate filtering using publication_target, publication_section, publication_keywords,
   publication_exclude_keywords, and source/domain consistency.
4. Deterministic latest candidate ranking (Date -> Period/End Year -> Version -> DOM Order).
5. Following selected publication/document URL and downloading actual publication file/content.
6. Extraction of publication metadata (title, period, date, year, filename).
7. SHA-256 calculation on actual publication content bytes (not generic catalogue/landing page).
8. Baseline isolation per hbs_table_id.
9. Status classification: NO_NEW_DATA (baseline match/no candidates), UPDATED (hash revised),
   SOURCE_UNAVAILABLE (network/server failure).
10. Notification behavior: Triggered only on UPDATED, suppressed on baseline establishment,
    NO_NEW_DATA, and SOURCE_UNAVAILABLE.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from bs4 import BeautifulSoup
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    APIStatus,
    DeliveryStatus,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    NotificationLog,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.interactive_browser_service import InteractiveBrowserManager
from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    filter_and_validate_candidates,
    is_domain_consistent,
    parse_period_and_years,
    parse_version_edition,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.excel_scraper import ExcelScraper
from scrapers.html_scraper import HTMLScraper
from scrapers.pdf_scraper import PDFScraper
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256


def _mock_response(url: str, content: bytes, content_type: str = "text/html", status_code: int = 200, etag: str = None) -> MagicMock:
    resp = MagicMock()
    resp.url = url
    resp.content = content
    resp.status_code = status_code
    resp.headers = {"Content-Type": content_type}
    if etag:
        resp.headers["ETag"] = etag
    resp.elapsed = timedelta(seconds=0.1)
    return resp


# ============================================================================
# 1. Candidate Discovery, Filtering & Ranking Engine
# ============================================================================


def test_candidate_discovery_and_filtering_rules() -> None:
    """Verify 5-stage filtering pipeline rejects irrelevant candidates and accepts exact target."""
    candidates = [
        # Candidate 0: Excluded keyword match
        {
            "title": "National Multidimensional Poverty Index 2023 - North Eastern Region NER",
            "url": "https://www.niti.gov.in/sites/default/files/2023-07/MPI_NER_2023.pdf",
            "date": datetime(2023, 7, 17, tzinfo=timezone.utc),
            "order_index": 0,
        },
        # Candidate 1: Domain conflict (RBI link on NITI table)
        {
            "title": "Weekly Statistical Supplement - August 2026",
            "url": "https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/WSS2026.pdf",
            "date": datetime(2026, 8, 7, tzinfo=timezone.utc),
            "order_index": 1,
        },
        # Candidate 2: Different publication topic / target (SDG on MPI table)
        {
            "title": "SDG India Index & Dashboard 2023-24",
            "url": "https://www.niti.gov.in/sites/default/files/2024-07/SDG_2024.pdf",
            "date": datetime(2024, 7, 12, tzinfo=timezone.utc),
            "order_index": 2,
        },
        # Candidate 3: Target Match (Older edition)
        {
            "title": "National Multidimensional Poverty Index: Baseline Report 2021",
            "url": "https://www.niti.gov.in/sites/default/files/2021-11/MPI_2021.pdf",
            "date": datetime(2021, 11, 26, tzinfo=timezone.utc),
            "order_index": 3,
        },
        # Candidate 4: Target Match (Newest edition)
        {
            "title": "National Multidimensional Poverty Index: A Progress Review 2023",
            "url": "https://www.niti.gov.in/sites/default/files/2023-07/MPI_2023.pdf",
            "date": datetime(2023, 7, 17, tzinfo=timezone.utc),
            "order_index": 4,
        },
    ]

    accepted, rejected = filter_and_validate_candidates(
        candidates,
        table_name="Multidimensional Poverty Index by State",
        publication_name="National Multidimensional Poverty Index",
        publication_target="National Multidimensional Poverty Index",
        publication_exclude_keywords="NER, North Eastern Region, SDG India Index, WSS",
        organization="NITI Aayog",
        endpoint_url="https://www.niti.gov.in/divisions/division/sustainable-development-goal",
    )

    assert len(accepted) == 2
    assert len(rejected) == 3

    # Latest candidate selection picks the newest 2023 Progress Review
    selected = rank_and_select_latest_candidate(
        candidates,
        table_name="Multidimensional Poverty Index by State",
        publication_name="National Multidimensional Poverty Index",
        publication_target="National Multidimensional Poverty Index",
        publication_exclude_keywords="NER, North Eastern Region, SDG India Index, WSS",
        organization="NITI Aayog",
        endpoint_url="https://www.niti.gov.in/divisions/division/sustainable-development-goal",
    )

    assert selected is not None
    assert selected["title"] == "National Multidimensional Poverty Index: A Progress Review 2023"
    assert selected["url"] == "https://www.niti.gov.in/sites/default/files/2023-07/MPI_2023.pdf"


def test_ranking_hierarchy_prioritizes_date_then_period_then_version() -> None:
    """Verify 4-level deterministic ranking hierarchy: Date -> Period/End Year -> Version -> DOM Order."""
    # Level 1: Publication Date beats Period/Order
    c1 = {"title": "Report A 2024", "url": "http://example.com/a.pdf", "date": datetime(2024, 8, 1, tzinfo=timezone.utc), "order_index": 1}
    c2 = {"title": "Report B 2024", "url": "http://example.com/b.pdf", "date": datetime(2024, 8, 15, tzinfo=timezone.utc), "order_index": 0}
    assert rank_and_select_latest_candidate([c1, c2])["title"] == "Report B 2024"

    # Level 2: End Year of Reporting Period (when dates absent)
    c3 = {"title": "UDISE+ Report 2023-24", "url": "http://example.com/2324.pdf", "order_index": 1}
    c4 = {"title": "UDISE+ Report 2022-23", "url": "http://example.com/2223.pdf", "order_index": 0}
    assert rank_and_select_latest_candidate([c3, c4])["title"] == "UDISE+ Report 2023-24"

    # Level 3: Version/Edition (when dates and periods absent)
    c5 = {"title": "Technical Manual Edition 3.0", "url": "http://example.com/v3.pdf", "order_index": 1}
    c6 = {"title": "Technical Manual Edition 2.0", "url": "http://example.com/v2.pdf", "order_index": 0}
    assert rank_and_select_latest_candidate([c5, c6])["title"] == "Technical Manual Edition 3.0"

    # Level 4: DOM Order (when identical dates/periods)
    c7 = {"title": "Release Part 1", "url": "http://example.com/p1.pdf", "date": datetime(2024, 1, 1, tzinfo=timezone.utc), "order_index": 0}
    c8 = {"title": "Release Part 2", "url": "http://example.com/p2.pdf", "date": datetime(2024, 1, 1, tzinfo=timezone.utc), "order_index": 1}
    assert rank_and_select_latest_candidate([c7, c8])["title"] == "Release Part 1"


# ============================================================================
# 2. HTML Scraper: Following Publication/Document URL & Downloading Actual Bytes
# ============================================================================


def test_html_scraper_follows_subpage_and_downloads_document_for_hashing() -> None:
    """Verify HTMLScraper follows selected candidate subpage, finds direct PDF link, downloads and hashes document bytes."""
    src = Source(
        source_name="Census Data Source",
        organization="Office of the Registrar General",
        source_url="https://censusindia.gov.in/catalogue",
        publication_name="Abridged Life Tables",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        table_number="007",
        table_name="State-wise Life Expectancy",
        publication_target="SRS Based Abridged Life Tables",
        publication_keywords="Abridged Life Tables, Expectation of Life",
        monitoring_endpoint_url="https://censusindia.gov.in/catalogue",
        source=src,
    )

    scraper = HTMLScraper(src, hbs_table=tbl)

    landing_html = b"""
    <html>
      <body>
        <div class="report-list">
          <a href="/nada/catalog/44118">SRS Based Abridged Life Tables 2018-2022</a>
          <a href="/nada/catalog/44000">SRS Based Abridged Life Tables 2017-2021</a>
          <a href="/nada/catalog/43000">SRS Infant Mortality Rate Bulletin 2023</a>
        </div>
      </body>
    </html>
    """

    subpage_html = b"""
    <html>
      <body>
        <h1>SRS Based Abridged Life Tables 2018-2022</h1>
        <div class="download-section">
          <a href="/nada/download/47778/SRS_Life_Tables_2018_2022.pdf">Download Document (PDF)</a>
        </div>
      </body>
    </html>
    """

    actual_pdf_bytes = b"%PDF-1.4 Life Tables 2018-2022 Official Publication Bytes"
    expected_pdf_hash = calculate_sha256(actual_pdf_bytes)

    def mock_safe_request(url, *args, **kwargs):
        if "catalog/44118" in url:
            return _mock_response("https://censusindia.gov.in/nada/catalog/44118", subpage_html, "text/html")
        elif "SRS_Life_Tables_2018_2022.pdf" in url:
            return _mock_response("https://censusindia.gov.in/nada/download/47778/SRS_Life_Tables_2018_2022.pdf", actual_pdf_bytes, "application/pdf", etag="etag_pdf_2022")
        else:
            return _mock_response(url, landing_html, "text/html")

    with patch.object(scraper, "safe_request", side_effect=mock_safe_request):
        meta = scraper.extract_metadata(landing_html)

        assert meta.publication_title == "SRS Based Abridged Life Tables 2018-2022"
        assert meta.publication_period == "2018-2022"
        assert meta.publication_url == "https://censusindia.gov.in/nada/download/47778/SRS_Life_Tables_2018_2022.pdf"
        assert meta.file_hash == expected_pdf_hash
        assert meta.file_name == "SRS_Life_Tables_2018_2022.pdf"
        assert meta.file_hash != calculate_sha256(landing_html)


# ============================================================================
# 3. PDF Scraper: Candidate Discovery, Ranking & Downloading Actual PDF Bytes
# ============================================================================


def test_pdf_scraper_ranks_and_downloads_latest_pdf() -> None:
    """Verify PDFScraper on landing page discovers candidates, ranks newest edition, downloads and hashes PDF."""
    src = Source(
        source_name="Reserve Bank of India WSS",
        organization="Reserve Bank of India",
        source_url="https://www.rbi.org.in/scripts/WSSView.aspx",
        publication_name="Weekly Statistical Supplement",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.WEEKLY,
    )
    tbl = HBSTable(
        table_number="099",
        table_name="Weekly Statistical Supplement Indicators",
        publication_name="Weekly Statistical Supplement",
        publication_target="Weekly Statistical Supplement",
        monitoring_endpoint_url="https://www.rbi.org.in/scripts/WSSView.aspx",
        source=src,
    )

    scraper = PDFScraper(src, hbs_table=tbl)

    landing_html = b"""
    <html>
      <body>
        <div id="pnlMain">
          <a href="https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/08WSS07082026.PDF">WSS Report - August 07, 2026</a>
          <a href="https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/08WSS14082026.PDF">WSS Report - August 14, 2026</a>
          <a href="https://rbidocs.rbi.org.in/rdocs/Wss/PDFs/08WSS01082026.PDF">WSS Report - August 01, 2026</a>
        </div>
      </body>
    </html>
    """

    import fitz
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((50, 50), "Weekly Statistical Supplement August 14, 2026")
    pdf_bytes_14 = doc.tobytes()
    doc.close()

    doc_other = fitz.open()
    page_other = doc_other.new_page()
    page_other.insert_text((50, 50), "Weekly Statistical Supplement Other")
    pdf_bytes_other = doc_other.tobytes()
    doc_other.close()

    expected_hash = calculate_sha256(pdf_bytes_14)

    def mock_safe_request(url, *args, **kwargs):
        if "14082026" in url:
            return _mock_response(url, pdf_bytes_14, "application/pdf")
        elif url.endswith(".PDF") or url.endswith(".pdf"):
            return _mock_response(url, pdf_bytes_other, "application/pdf")
        else:
            return _mock_response(url, landing_html, "text/html")

    with patch.object(scraper, "safe_request", side_effect=mock_safe_request):
        fetched_bytes = scraper.fetch()
        assert fetched_bytes.startswith(b"%PDF-")
        meta = scraper.extract_metadata(fetched_bytes)

        assert meta.file_hash == expected_hash
        assert "14082026" in (meta.publication_url or "")


# ============================================================================
# 4. API Scraper: Candidate Discovery, Ranking & Download Following
# ============================================================================


def test_api_scraper_discovers_and_downloads_latest_candidate() -> None:
    """Verify APIScraper processes API array, filters candidates, and downloads latest file."""
    src = Source(
        source_name="Ministry API",
        organization="MoSPI",
        source_url="https://api.mospi.gov.in/publications",
        api_url="https://api.mospi.gov.in/publications",
        publication_name="National Accounts Statistics",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        table_number="030",
        table_name="Gross State Domestic Product",
        publication_target="State Domestic Product",
        publication_keywords="GSDP, State Domestic Product",
        publication_exclude_keywords="District, Micro",
        source=src,
    )

    scraper = APIScraper(src, hbs_table=tbl)

    api_payload = json.dumps({
        "records": [
            {
                "title": "State Domestic Product Statistics 2022-23",
                "date": "2023-03-15",
                "url": "https://api.mospi.gov.in/downloads/sdp_2022_23.xlsx",
            },
            {
                "title": "State Domestic Product Statistics 2023-24",
                "date": "2024-03-20",
                "url": "https://api.mospi.gov.in/downloads/sdp_2023_24.xlsx",
            },
            {
                "title": "District Level Statistics 2023-24",
                "date": "2024-04-01",
                "url": "https://api.mospi.gov.in/downloads/district_2024.xlsx",
            },
        ]
    }).encode("utf-8")

    doc_bytes = b"PK\x03\x04 Excel Workbook Bytes for 2023-24"
    expected_hash = calculate_sha256(doc_bytes)

    def mock_safe_request(url, *args, **kwargs):
        if "sdp_2023_24.xlsx" in url:
            return _mock_response(url, doc_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        return _mock_response(url, api_payload, "application/json")

    with patch.object(scraper, "safe_request", side_effect=mock_safe_request):
        meta = scraper.extract_metadata(api_payload)

        assert meta.publication_title == "State Domestic Product Statistics 2023-24"
        assert meta.publication_period == "2023-2024"
        assert meta.publication_url == "https://api.mospi.gov.in/downloads/sdp_2023_24.xlsx"
        assert meta.file_hash == expected_hash
        assert meta.file_name == "sdp_2023_24.xlsx"


# ============================================================================
# 5. End-to-End Monitor Flow: Multi-Table Baseline Isolation & Notification
# ============================================================================


def test_monitor_flow_multi_table_baseline_isolation_and_notifications(db_session: Session) -> None:
    """Verify full monitoring loop across 2 tables on same endpoint with distinct targets and baseline isolation.

    Table A: Has new publication -> Status UPDATED -> Notification SENT.
    Table B: Has unchanged publication -> Status NO_NEW_DATA -> Notification SUPPRESSED.
    Table C: No candidate found -> Status NO_NEW_DATA -> Notification SUPPRESSED.
    """
    src = Source(
        source_name="NITI Aayog Portal",
        organization="NITI Aayog",
        source_url="https://www.niti.gov.in/reports",
        publication_name="NITI Reports",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl_sdg = HBSTable(
        table_number="010",
        table_name="State-wise SDG Index",
        publication_name="SDG India Index",
        publication_target="SDG India Index",
        publication_exclude_keywords="Multidimensional Poverty, MPI",
        monitoring_endpoint_url="https://www.niti.gov.in/reports",
        source_id=src.id,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    tbl_mpi = HBSTable(
        table_number="011",
        table_name="State-wise MPI",
        publication_name="Multidimensional Poverty Index",
        publication_target="National Multidimensional Poverty Index",
        publication_exclude_keywords="SDG India Index",
        monitoring_endpoint_url="https://www.niti.gov.in/reports",
        source_id=src.id,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    tbl_unknown = HBSTable(
        table_number="012",
        table_name="Nonexistent Publication Table",
        publication_name="Nonexistent Target",
        publication_target="Unmatched Nonexistent Report XYZ",
        monitoring_endpoint_url="https://www.niti.gov.in/reports",
        source_id=src.id,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add_all([tbl_sdg, tbl_mpi, tbl_unknown])
    db_session.flush()

    # Previous baseline for SDG (2022-23)
    db_session.add(MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl_sdg.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="SDG India Index 2022-23",
        publication_period="2022-2023",
        latest_publication_url="https://www.niti.gov.in/sdg2022.pdf",
        hash_value="sdg_hash_2022_old",
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    ))

    # Previous baseline for MPI (2023)
    db_session.add(MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl_mpi.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="National Multidimensional Poverty Index 2023",
        publication_period="2023",
        latest_publication_year=2023,
        latest_publication_url="https://www.niti.gov.in/mpi2023.pdf",
        hash_value="mpi_hash_2023_current",
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    ))
    db_session.commit()

    mock_notif_svc = MagicMock()
    mock_notif_svc.send_publication_alert.return_value = MagicMock(sent=1, items=[MagicMock(status="SENT")])

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
        notification_recipient="officer@rbi.org.in",
    )

    portal_html = b"""
    <html>
      <body>
        <div class="reports">
          <a href="https://www.niti.gov.in/sdg2024.pdf">SDG India Index & Dashboard 2023-24</a>
          <a href="https://www.niti.gov.in/mpi2023.pdf">National Multidimensional Poverty Index 2023</a>
        </div>
      </body>
    </html>
    """

    sdg_pdf_bytes = b"%PDF-1.5 SDG India Index 2023-24 Brand New Bytes"
    mpi_pdf_bytes = b"%PDF-1.5 MPI 2023 Existing Content Bytes"

    def mock_safe_request(url, *args, **kwargs):
        if "sdg2024.pdf" in url:
            return _mock_response(url, sdg_pdf_bytes, "application/pdf")
        elif "mpi2023.pdf" in url:
            return _mock_response(url, mpi_pdf_bytes, "application/pdf")
        else:
            return _mock_response(url, portal_html, "text/html")

    stage2_mock_res = {
        "success": False,
        "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
        "error": "No relevant publication candidate found on page.",
        "candidates": [],
        "diagnostics": [],
    }

    with patch("scrapers.base_scraper.BaseScraper.safe_request", side_effect=mock_safe_request), \
         patch("scrapers.html_scraper.HTMLScraper.safe_request", side_effect=mock_safe_request), \
         patch("utils.schedule_helper.is_within_monitoring_window", return_value=True), \
         patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=stage2_mock_res):

        # 1. Run monitoring for SDG table (Expect UPDATED)
        res_sdg = monitor_svc.monitor_hbs_table(tbl_sdg, src)
        assert res_sdg.comparison_result.status == MonitoringStatus.UPDATED
        assert res_sdg.notification_sent is True
        assert res_sdg.monitoring_history.hbs_table_id == tbl_sdg.id
        assert res_sdg.monitoring_history.latest_publication_title == "SDG India Index & Dashboard 2023-24"
        assert res_sdg.monitoring_history.hash_value == calculate_sha256(sdg_pdf_bytes)

        # 2. Run monitoring for MPI table (Expect NO_NEW_DATA, baseline match)
        # Set previous hash value to match current bytes
        mpi_base_hist = db_session.scalar(
            select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl_mpi.id)
        )
        mpi_base_hist.hash_value = calculate_sha256(mpi_pdf_bytes)
        db_session.commit()

        res_mpi = monitor_svc.monitor_hbs_table(tbl_mpi, src)
        assert res_mpi.comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert res_mpi.notification_sent is False
        assert res_mpi.monitoring_history.hbs_table_id == tbl_mpi.id

        # 3. Run monitoring for Unknown target table (Expect DISCOVERY_FAILED / NO_NEW_DATA, no candidate matched)
        res_unknown = monitor_svc.monitor_hbs_table(tbl_unknown, src)
        assert res_unknown.comparison_result.status in (MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.NO_NEW_DATA)
        assert res_unknown.notification_sent is False
        assert "No relevant publication candidate found" in (res_unknown.monitoring_history.remarks or "")


# ============================================================================
# 6. Source Unavailable Error Handling
# ============================================================================


def test_monitor_source_unavailable_error_handling(db_session: Session) -> None:
    """Verify HTTP network/server error produces SOURCE_UNAVAILABLE and suppresses notification."""
    src = Source(
        source_name="Failing Server Source",
        organization="Census India",
        source_url="https://failing.gov.in/data",
        publication_name="Birth Rate",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="002",
        table_name="State-wise Birth Rate",
        monitoring_endpoint_url="https://failing.gov.in/data",
        source_id=src.id,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    mock_notif_svc = MagicMock()
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif_svc,
    )

    stage2_503_res = {
        "success": False,
        "status": DiscoveryStageStatus.MONITORING_FAILED.value,
        "error": "503 Service Unavailable",
        "candidates": [],
        "diagnostics": [],
    }

    with patch("scrapers.html_scraper.HTMLScraper.safe_request", side_effect=Exception("503 Service Unavailable")), \
         patch("utils.schedule_helper.is_within_monitoring_window", return_value=True), \
         patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=stage2_503_res):
        res = monitor_svc.monitor_hbs_table(tbl, src)

        assert res.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
        assert res.notification_sent is False
        assert "503 Service Unavailable" in (res.monitoring_history.remarks or "")
        mock_notif_svc.send_publication_alert.assert_not_called()
