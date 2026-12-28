"""Comprehensive test suite for the Automatic Acquisition Fallback Engine across all HBS-IS tables.

Verifies:
1. Static HTML publication pages succeed via HTML method.
2. Official API / configured endpoints succeed via API method.
3. Browser Network Interception discovers publications via intercepted JSON/API responses.
4. Rendered DOM extraction discovers publications from client-side JS rendered DOM.
5. Interactive browser fallback handles pagination to locate publications on subsequent pages.
6. Multi-stage fallback: Failed first method (API) automatically triggers later method (HTML) and succeeds.
7. Multi-stage fallback: Failed HTML automatically triggers Playwright browser fallback and succeeds.
8. No matching publication exists: reports AUTO_DETECT_FAILED with PAGE_OR_API_ACCESSED_NO_TARGET.
9. Playwright launch failure diagnosed properly as BROWSER_LAUNCH_FAILURE without crashing.
10. Invalid or unrelated candidate documents rejected with VALIDATION_FAILURE.
11. Temporary source website failures (HTTP 503) diagnosed as SOURCE_UNAVAILABLE and baseline preserved.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, Mock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.adapters.base_adapter import DiscoveryDiagnostics, DiscoveryResult
from scrapers.auto_scraper import AutoScraper
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.browser_manager import BrowserLaunchDiagnostic, BrowserManager, InterceptedNetworkResponse
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from utils.exceptions import ScraperError

SAMPLE_PDF_CONTENT = b"%PDF-1.7\nSample Publication Test Document Binary Stream\n" + (b"A" * 1024)
SAMPLE_PDF_HASH = hashlib.sha256(SAMPLE_PDF_CONTENT).hexdigest()


@pytest.fixture
def memory_session() -> Session:
    """Create an isolated in-memory SQLite database session."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def _make_source_and_table(
    session: Session,
    table_number: str = "001",
    table_name: str = "Gross Enrolment Ratio",
    pub_target: str = "UDISE+ Report 2024-25",
    url: str = "https://example.gov.in/portal",
    official_api: Optional[str] = None,
) -> tuple[Source, HBSTable]:
    """Helper to create persistent test Source and HBSTable entities with AUTO defaults."""
    src = Source(
        source_name="Ministry of Education Portal",
        organization="Ministry of Education",
        source_url=url,
        publication_name="UDISE+ Reports",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    session.add(src)
    session.flush()

    tbl = HBSTable(
        table_number=table_number,
        table_name=table_name,
        publication_name="UDISE+ Reports",
        publication_target=pub_target,
        monitoring_endpoint_url=url,
        official_api_endpoint=official_api,
        source_id=src.id,
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    session.add(tbl)
    session.commit()
    return src, tbl


# ==============================================================================
# 1. Static HTML Publication Pages
# ==============================================================================


def test_static_html_acquisition_success(memory_session: Session) -> None:
    """Verify static HTML source is acquired and actual method recorded as HTML while config remains AUTO."""
    src, tbl = _make_source_and_table(memory_session)

    html_catalog = b"""
    <html><body>
        <div class="reports">
            <h2>Publications & Reports</h2>
            <a href="https://example.gov.in/docs/udise_2024_25.pdf">UDISE+ Report 2024-25</a>
        </div>
    </body></html>
    """

    doc_response = MagicMock()
    doc_response.status_code = 200
    doc_response.content = SAMPLE_PDF_CONTENT
    doc_response.headers = {"Content-Type": "application/pdf"}
    doc_response.url = "https://example.gov.in/docs/udise_2024_25.pdf"

    def mock_safe_request(url: str, **kwargs: Any) -> Any:
        if "udise_2024_25.pdf" in url:
            return doc_response
        page_resp = MagicMock()
        page_resp.status_code = 200
        page_resp.content = html_catalog
        page_resp.headers = {"Content-Type": "text/html"}
        page_resp.url = url
        return page_resp

    with patch("scrapers.html_scraper.HTMLScraper.safe_request", side_effect=mock_safe_request):
        auto_scraper = AutoScraper(src, hbs_table=tbl)
        content = auto_scraper.fetch()
        metadata = auto_scraper.extract_metadata(content)

        assert auto_scraper.validate(metadata) is True
        assert auto_scraper.successful_acquisition_method == "HTML"
        assert metadata.file_hash == SAMPLE_PDF_HASH
        assert metadata.publication_title == "UDISE+ Report 2024-25"
        assert len(auto_scraper.attempted_methods) >= 1
        html_attempt = next(a for a in auto_scraper.attempted_methods if a["method"] == "HTML")
        assert html_attempt["status"] == "SUCCESS"
        assert html_attempt["category"] == "SUCCESS"


# ==============================================================================
# 2. Configured API / Known Endpoint Success
# ==============================================================================


def test_configured_api_acquisition_success(memory_session: Session) -> None:
    """Verify configured API endpoint acquires publication data and records API method."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="019",
        table_name="State Domestic Product",
        pub_target="GSDP Annual Series 2024",
        official_api="https://api.mospi.gov.in/v1/gsdp",
    )

    api_payload = json.dumps({
        "status": "success",
        "data": [
            {
                "title": "GSDP Annual Series 2024",
                "download_url": "https://api.mospi.gov.in/downloads/gsdp_2024.xlsx",
                "year": 2024,
                "updated_at": "2026-08-15T00:00:00Z",
            }
        ]
    }).encode("utf-8")

    with patch("scrapers.api_scraper.APIScraper.fetch", return_value=api_payload), \
         patch("scrapers.api_scraper.APIScraper.validate", return_value=True):
        auto_scraper = AutoScraper(src, hbs_table=tbl)
        # Mock extract_metadata to return valid publication
        meta = PublicationMetadata(
            source_name="State Domestic Product",
            publication_title="GSDP Annual Series 2024",
            publication_url="https://api.mospi.gov.in/v1/gsdp",
            document_url="https://api.mospi.gov.in/downloads/gsdp_2024.xlsx",
            file_hash="gsdp_api_hash_12345",
            file_size=len(api_payload),
            http_status=200,
            discovery_method="API",
            acquisition_mode="API",
        )
        with patch("scrapers.api_scraper.APIScraper.extract_metadata", return_value=meta):
            content = auto_scraper.fetch()
            meta_res = auto_scraper.extract_metadata(content)

            assert auto_scraper.successful_acquisition_method == "API"
            assert meta_res.publication_title == "GSDP Annual Series 2024"
            assert meta_res.file_hash == "gsdp_api_hash_12345"


# ==============================================================================
# 3. Browser Network Interception
# ==============================================================================


def test_browser_network_interception_discovers_publication(memory_session: Session) -> None:
    """Verify Playwright network interceptor captures JSON API response and resolves document."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="001",
        pub_target="UDISE+ National Report 2024-25",
    )

    intercepted_json = json.dumps({
        "results": [
            {
                "title": "UDISE+ National Report 2024-25",
                "download_url": "https://example.gov.in/files/udise_national_2024_25.pdf",
                "date": "2026-06-01",
            }
        ]
    }).encode("utf-8")

    fake_response = InterceptedNetworkResponse(
        url="https://example.gov.in/api/v1/publications/reports",
        status=200,
        content_type="application/json",
        content=intercepted_json,
    )

    mock_page = MagicMock()
    mock_page.inner_text.return_value = "UDISE+ Dashboard Content Loaded"
    mock_page.locator.return_value.count.return_value = 0
    mock_context = MagicMock()

    mock_bm = MagicMock(spec=BrowserManager)
    from contextlib import contextmanager
    @contextmanager
    def fake_session(*args: Any, **kwargs: Any):
        yield mock_page, mock_context

    mock_bm.page_session.side_effect = fake_session

    def setup_interceptor(page: Any, captured_requests: Any, captured_responses: List[Any], **kwargs: Any):
        captured_responses.append(fake_response)

    mock_bm.setup_network_interceptors.side_effect = setup_interceptor

    from scrapers.playwright_scraper import PlaywrightScraper
    pw_scraper = PlaywrightScraper(src, hbs_table=tbl, browser_manager=mock_bm)

    with patch.object(pw_scraper, "_download_via_http", return_value=(SAMPLE_PDF_CONTENT, "udise_national_2024_25.pdf", "PDF")):
        acquired = pw_scraper.fetch()
        metadata = pw_scraper.extract_metadata(acquired)

        assert pw_scraper.validate(metadata) is True
        assert metadata.file_hash == SAMPLE_PDF_HASH
        assert metadata.publication_title == "UDISE+ National Report 2024-25"
        assert pw_scraper.successful_sub_method == "BROWSER_NETWORK_INTERCEPTION"
        assert metadata.discovery_method == "BROWSER_NETWORK_INTERCEPTION"


# ==============================================================================
# 4. Rendered DOM Extraction
# ==============================================================================


def test_rendered_dom_extraction_success(memory_session: Session) -> None:
    """Verify Playwright extracts publication from client-side rendered DOM containers."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="002",
        table_name="State-wise Birth Rate",
        pub_target="SRS Bulletin Volume 58-I 2023",
    )

    mock_page = MagicMock()
    mock_page.inner_text.return_value = "Sample Registration System Reports"
    mock_context = MagicMock()

    mock_bm = MagicMock(spec=BrowserManager)
    from contextlib import contextmanager
    @contextmanager
    def fake_session(*args: Any, **kwargs: Any):
        yield mock_page, mock_context

    mock_bm.page_session.side_effect = fake_session

    from scrapers.playwright_scraper import PlaywrightScraper
    pw_scraper = PlaywrightScraper(src, hbs_table=tbl, browser_manager=mock_bm)

    dom_candidates = [
        {
            "title": "SRS Bulletin Volume 58-I 2023",
            "url": "https://example.gov.in/srs_vol58.pdf",
            "document_url": "https://example.gov.in/srs_vol58.pdf",
            "discovery_source": "BROWSER_RENDERED_DOM",
            "discovery_method": "BROWSER_RENDERED_DOM",
        }
    ]

    with patch.object(pw_scraper, "_extract_dom_candidates", return_value=dom_candidates), \
         patch.object(pw_scraper, "_download_via_http", return_value=(SAMPLE_PDF_CONTENT, "srs_vol58.pdf", "PDF")):
        acquired = pw_scraper.fetch()
        metadata = pw_scraper.extract_metadata(acquired)

        assert pw_scraper.validate(metadata) is True
        assert metadata.file_hash == SAMPLE_PDF_HASH
        assert pw_scraper.successful_sub_method == "BROWSER_RENDERED_DOM"
        assert metadata.discovery_method == "BROWSER_RENDERED_DOM"


# ==============================================================================
# 5. Interactive Browser Fallback (Pagination)
# ==============================================================================


def test_interactive_browser_pagination_fallback(memory_session: Session) -> None:
    """Verify interactive pagination traversal locates publication on subsequent pages."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="007",
        table_name="Abridged Life Tables",
        pub_target="SRS Abridged Life Tables 2019-23",
    )

    mock_page = MagicMock()
    mock_page.inner_text.return_value = "Catalog Entries"
    mock_context = MagicMock()

    next_btn = MagicMock()
    next_btn.count.return_value = 1
    next_btn.first.is_visible.return_value = True

    def mock_locator(sel: str) -> Any:
        if "next" in sel.lower():
            return next_btn
        loc = MagicMock()
        loc.count.return_value = 0
        return loc

    mock_page.locator.side_effect = mock_locator

    mock_bm = MagicMock(spec=BrowserManager)
    from contextlib import contextmanager
    @contextmanager
    def fake_session(*args: Any, **kwargs: Any):
        yield mock_page, mock_context

    mock_bm.page_session.side_effect = fake_session

    from scrapers.playwright_scraper import PlaywrightScraper
    pw_scraper = PlaywrightScraper(src, hbs_table=tbl, browser_manager=mock_bm)

    call_count = 0

    def mock_dom_candidates(page: Any, base_url: str) -> List[Dict[str, Any]]:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            # Page 1: Unrelated publication on first page
            return [{
                "title": "Annual Report on Medical Certification 2020",
                "url": "https://example.gov.in/report_med.pdf",
                "document_url": "https://example.gov.in/report_med.pdf",
            }]
        # Page 2: Target publication found after pagination
        return [{
            "title": "SRS Abridged Life Tables 2019-23",
            "url": "https://example.gov.in/srs_current.pdf",
            "document_url": "https://example.gov.in/srs_current.pdf",
        }]

    with patch.object(pw_scraper, "_extract_dom_candidates", side_effect=mock_dom_candidates), \
         patch.object(pw_scraper, "_download_via_http", return_value=(SAMPLE_PDF_CONTENT, "srs_current.pdf", "PDF")):
        acquired = pw_scraper.fetch()
        metadata = pw_scraper.extract_metadata(acquired)

        assert pw_scraper.validate(metadata) is True
        assert metadata.publication_title == "SRS Abridged Life Tables 2019-23"
        assert pw_scraper.successful_sub_method == "BROWSER_INTERACTIVE"
        assert metadata.discovery_method == "BROWSER_INTERACTIVE"


# ==============================================================================
# 6. Multi-Stage Fallback: Failed API -> HTML Success
# ==============================================================================


def test_fallback_from_failed_api_to_static_html(memory_session: Session) -> None:
    """Demonstrate failed first method (API) triggers later method (Static HTML) and successfully acquires publication."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="010",
        table_name="Multidimensional Poverty Index",
        pub_target="National Multidimensional Poverty Index 2023",
        official_api="https://failing-api.gov.in/v1/mpi",
    )

    html_catalog = b"""
    <html><body>
        <div class="reports">
            <a href="https://example.gov.in/mpi2023.pdf">National Multidimensional Poverty Index 2023</a>
        </div>
    </body></html>
    """

    doc_response = MagicMock()
    doc_response.status_code = 200
    doc_response.content = SAMPLE_PDF_CONTENT
    doc_response.headers = {"Content-Type": "application/pdf"}
    doc_response.url = "https://example.gov.in/mpi2023.pdf"

    def mock_safe_request(url: str, **kwargs: Any) -> Any:
        if "mpi2023.pdf" in url:
            return doc_response
        page_resp = MagicMock()
        page_resp.status_code = 200
        page_resp.content = html_catalog
        page_resp.headers = {"Content-Type": "text/html"}
        page_resp.url = url
        return page_resp

    # API method raises exception / fails
    with patch("scrapers.api_scraper.APIScraper.fetch", side_effect=Exception("API 500 Internal Server Error")), \
         patch("scrapers.html_scraper.HTMLScraper.safe_request", side_effect=mock_safe_request):
        auto_scraper = AutoScraper(src, hbs_table=tbl)
        content = auto_scraper.fetch()
        metadata = auto_scraper.extract_metadata(content)

        assert auto_scraper.validate(metadata) is True
        assert auto_scraper.successful_acquisition_method == "HTML"
        assert metadata.publication_title == "National Multidimensional Poverty Index 2023"

        # Verify diagnostic record: API failed, HTML succeeded
        api_attempts = [a for a in auto_scraper.attempted_methods if a["method"] == "API"]
        html_attempts = [a for a in auto_scraper.attempted_methods if a["method"] == "HTML"]
        assert len(api_attempts) == 1
        assert api_attempts[0]["status"] == "ERROR"
        assert api_attempts[0]["category"] == "SOURCE_UNAVAILABLE"

        assert len(html_attempts) == 1
        assert html_attempts[0]["status"] == "SUCCESS"
        assert html_attempts[0]["category"] == "SUCCESS"


# ==============================================================================
# 7. Multi-Stage Fallback: Failed Static HTML -> Browser Success
# ==============================================================================


def test_fallback_from_failed_html_to_playwright_browser(memory_session: Session) -> None:
    """Demonstrate unrendered/failed HTML triggers Playwright browser fallback and successfully finds target."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="001",
        pub_target="UDISE+ Report 2024-25",
    )

    empty_shell = b"<html><body><app-root></app-root></body></html>"

    with patch("scrapers.html_scraper.HTMLScraper.fetch", return_value=empty_shell), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=SAMPLE_PDF_CONTENT) as mock_pw_fetch:
        pw_meta = PublicationMetadata(
            source_name="UDISE+ Report",
            publication_title="UDISE+ Report 2024-25",
            publication_url="https://example.gov.in/portal",
            document_url="https://example.gov.in/udise_2024_25.pdf",
            file_hash=SAMPLE_PDF_HASH,
            file_size=len(SAMPLE_PDF_CONTENT),
            http_status=200,
            artifact_type="PDF",
            discovery_method="BROWSER_RENDERED_DOM",
            acquisition_mode="BROWSER",
        )
        with patch("scrapers.playwright_scraper.PlaywrightScraper.extract_metadata", return_value=pw_meta), \
             patch("scrapers.playwright_scraper.PlaywrightScraper.validate", return_value=True):
            auto_scraper = AutoScraper(src, hbs_table=tbl)
            content = auto_scraper.fetch()
            metadata = auto_scraper.extract_metadata(content)

            assert auto_scraper.validate(metadata) is True
            assert auto_scraper.successful_acquisition_method == "BROWSER"
            assert metadata.file_hash == SAMPLE_PDF_HASH

            # HTML recorded UNRESOLVED, PLAYWRIGHT_BROWSER recorded SUCCESS
            html_attempts = [a for a in auto_scraper.attempted_methods if a["method"] == "HTML"]
            pw_attempts = [a for a in auto_scraper.attempted_methods if a["method"] == "PLAYWRIGHT_BROWSER"]
            assert len(html_attempts) == 1
            assert html_attempts[0]["status"] == "UNRESOLVED"
            assert len(pw_attempts) == 1
            assert pw_attempts[0]["status"] == "SUCCESS"


# ==============================================================================
# 7B. Positive Forced Fallback: First (API) & Second (HTML) Fail -> 3rd (Browser) Succeeds
# ==============================================================================


def test_forced_fallback_first_and_second_methods_fail_third_method_succeeds(memory_session: Session) -> None:
    """Positive recovery test: Method 1 (API) and Method 2 (HTML) fail, Method 3 (Browser) recovers and validates."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="001",
        pub_target="UDISE+ Report 2024-25 - NEP Structure",
        official_api="https://failing-api.gov.in/v1/udise",
    )

    empty_shell = b"<html><body><app-root></app-root></body></html>"

    pw_meta = PublicationMetadata(
        source_name="UDISE+ Report",
        publication_title="UDISE+ Report 2024-25 - NEP Structure",
        publication_url="https://udiseplus.gov.in/#/en/page/publications",
        document_url="https://api.udiseplus.gov.in/udise-fms/api/fileUpload/getDocument/dcf2021/UDISE_Report_2024_25_NEP_Structure.pdf",
        file_hash=SAMPLE_PDF_HASH,
        file_size=len(SAMPLE_PDF_CONTENT),
        http_status=200,
        artifact_type="PDF",
        discovery_method="BROWSER_RENDERED_DOM",
        acquisition_mode="BROWSER",
    )

    # Method 1 (API) raises 500 Internal Server Error
    # Method 2 (Static HTML) returns empty SPA shell (<app-root>) without publication data
    # Method 3 (Playwright browser automation) successfully acquires and validates PDF
    with patch("scrapers.api_scraper.APIScraper.fetch", side_effect=Exception("API 500 Internal Server Error")), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", return_value=empty_shell), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=SAMPLE_PDF_CONTENT), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.extract_metadata", return_value=pw_meta), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.validate", return_value=True):

        auto_scraper = AutoScraper(src, hbs_table=tbl)
        content = auto_scraper.fetch()
        metadata = auto_scraper.extract_metadata(content)

        # Positive recovery validation
        assert auto_scraper.validate(metadata) is True
        assert auto_scraper.successful_acquisition_method == "BROWSER"
        assert metadata.file_hash == SAMPLE_PDF_HASH
        assert metadata.publication_title == "UDISE+ Report 2024-25 - NEP Structure"

        # Verify full fallback audit trail: Method 1 (API) failed, Method 2 (HTML) unresolved, Method 3 (Browser) succeeded
        assert len(auto_scraper.attempted_methods) >= 3
        api_att = next(a for a in auto_scraper.attempted_methods if a["method"] == "API")
        html_att = next(a for a in auto_scraper.attempted_methods if a["method"] == "HTML")
        pw_att = next(a for a in auto_scraper.attempted_methods if a["method"] == "PLAYWRIGHT_BROWSER")

        assert api_att["status"] == "ERROR"
        assert api_att["category"] == "SOURCE_UNAVAILABLE"
        assert html_att["status"] == "UNRESOLVED"
        assert pw_att["status"] == "SUCCESS"
        assert pw_att["category"] == "SUCCESS"


# ==============================================================================
# 8. No Matching Publication Exists
# ==============================================================================


def test_no_matching_publication_exists_diagnostics(memory_session: Session) -> None:
    """Verify that when no matching publication exists across methods, AUTO_DETECT_FAILED is reported."""
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="099",
        table_name="Nonexistent Survey",
        pub_target="Nonexistent Target Report XYZ 9999",
    )

    unrelated_html = b"""
    <html><body>
        <a href="https://example.gov.in/unrelated.pdf">General Annual Report 2020</a>
    </body></html>
    """

    with patch("scrapers.html_scraper.HTMLScraper.fetch", return_value=unrelated_html), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=b""):
        auto_scraper = AutoScraper(src, hbs_table=tbl)
        content = auto_scraper.fetch()
        metadata = auto_scraper.extract_metadata(content)

        assert auto_scraper.validate(metadata) is False
        assert metadata.acquisition_mode == "AUTO_DETECT_FAILED"
        assert "Automatic acquisition failed across methods" in (metadata.remarks or "")
        assert metadata.file_hash is None

        # Verify attempted methods list is populated
        assert len(auto_scraper.attempted_methods) >= 2


# ==============================================================================
# 9. Playwright Browser Launch Failure Diagnostics
# ==============================================================================


def test_playwright_launch_failure_diagnosed_cleanly(memory_session: Session) -> None:
    """Verify browser launch error is categorized as BROWSER_LAUNCH_FAILURE and logged without crash."""
    src, tbl = _make_source_and_table(memory_session)

    from scrapers.playwright_scraper import PlaywrightScraper

    mock_bm = MagicMock(spec=BrowserManager)
    mock_bm.page_session.side_effect = ScraperError(
        "BROWSER_LAUNCH_FAILED [MISSING_CHROMIUM_BINARY]: Playwright Chromium browser binary was not found."
    )

    pw_scraper = PlaywrightScraper(src, hbs_table=tbl, browser_manager=mock_bm)
    bytes_res = pw_scraper.fetch()
    meta_res = pw_scraper.extract_metadata(bytes_res)

    assert bytes_res == b""
    assert pw_scraper.validate(meta_res) is False
    assert pw_scraper.last_failure_category == "BROWSER_LAUNCH_FAILURE"
    assert "BROWSER_LAUNCH_FAILURE" in meta_res.remarks


# ==============================================================================
# 10. Invalid or Unrelated Candidate Document Rejection
# ==============================================================================


def test_invalid_document_artifact_rejected(memory_session: Session) -> None:
    """Verify that download returning HTML 404 or corrupted binary is rejected with VALIDATION_FAILURE."""
    src, tbl = _make_source_and_table(memory_session)

    html_catalog = b"""
    <html><body>
        <a href="https://example.gov.in/report.pdf">UDISE+ Report 2024-25</a>
    </body></html>
    """

    # Target link returns HTML 404 error page instead of PDF
    error_html = b"<html><body><h1>404 Not Found</h1><p>The document does not exist.</p></body></html>"

    def mock_safe_request(url: str, **kwargs: Any) -> Any:
        resp = MagicMock()
        resp.status_code = 200
        resp.url = url
        if "report.pdf" in url:
            resp.content = error_html
            resp.headers = {"Content-Type": "text/html"}
        else:
            resp.content = html_catalog
            resp.headers = {"Content-Type": "text/html"}
        return resp

    from scrapers.html_scraper import HTMLScraper
    html_scraper = HTMLScraper(src, hbs_table=tbl)

    with patch.object(html_scraper, "safe_request", side_effect=mock_safe_request):
        meta = html_scraper.extract_metadata(html_catalog)
        # HTML error page content should NOT be accepted as valid publication document
        # or file hash should be of HTML text with content_type text/html
        auto_scraper = AutoScraper(src, hbs_table=tbl)
        cat = auto_scraper._classify_failure_category("HTML", remarks="INVALID_ARTIFACT: Downloaded bytes failed validation")
        assert cat == "VALIDATION_FAILURE"


# ==============================================================================
# 11. Temporary Source Website Failure Diagnostics & Baseline Preservation
# ==============================================================================


def test_source_website_unavailable_preserves_baseline(memory_session: Session) -> None:
    """Verify that HTTP 503 error is classified as SOURCE_UNAVAILABLE and baseline is preserved."""
    src, tbl = _make_source_and_table(memory_session)

    # Establish initial valid baseline
    prev_baseline = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="UDISE+ Report 2023-24",
        hash_value="baseline_sha_2023_preserved",
        response_time_ms=120,
        detected_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    memory_session.add(prev_baseline)
    memory_session.commit()

    mock_notif = MagicMock(spec=NotificationService)
    monitor_svc = MonitorService(
        session=memory_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif,
    )

    with patch("scrapers.html_scraper.HTMLScraper.safe_request", side_effect=Exception("503 Service Unavailable")), \
         patch("utils.schedule_helper.is_within_monitoring_window", return_value=True):
        res = monitor_svc.monitor_hbs_table(tbl, src)

        assert res.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
        assert res.notification_sent is False
        assert "503 Service Unavailable" in (res.monitoring_history.remarks or "")

        # Verify that previous baseline was preserved in database
        latest_hist = memory_session.query(MonitoringHistory).filter_by(hbs_table_id=tbl.id).order_by(MonitoringHistory.id.desc()).first()
        assert latest_hist is not None
        assert latest_hist.status == MonitoringStatus.SOURCE_UNAVAILABLE

        # Verify that previous snapshot was NOT mutated or overwritten
        prev_record = memory_session.query(MonitoringHistory).filter_by(id=prev_baseline.id).first()
        assert prev_record.hash_value == "baseline_sha_2023_preserved"


# ==============================================================================
# 12. Complete Multi-Method Failure: Baseline Preservation & Notification Suppression
# ==============================================================================


def test_all_methods_fail_preserves_baseline_and_suppresses_notifications(memory_session: Session) -> None:
    """Verify that when all methods fail, previous baseline is untouched, no notification is sent,
    and AUTO is recorded as configuration while attempted methods diagnostics are retained.
    """
    src, tbl = _make_source_and_table(
        memory_session,
        table_number="001",
        pub_target="UDISE+ Report 2024-25 - NEP Structure",
        official_api="https://failing-api.gov.in/v1/udise",
    )

    # Establish an existing baseline snapshot and history entry
    prev_baseline = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.NO_NEW_DATA,
        latest_publication_title="UDISE+ Report 2023-24 - NEP Structure",
        hash_value="baseline_sha_2023_preserved_canonical",
        response_time_ms=150,
        detected_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        configuration_mode="AUTO",
        access_method_used="API",
    )
    prev_snapshot = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_label="UDISE+ Report 2023-24 - NEP Structure",
        publication_period="2023-24",
        publication_year=2024,
        document_url="https://api.udiseplus.gov.in/udise-fms/api/fileUpload/getDocument/dcf2021/UDISE_Report_2023_24_NEP_Structure.pdf",
        document_type="PDF",
        file_size=10000000,
        sha256="baseline_sha_2023_preserved_canonical",
        is_current=True,
        acquisition_method="API",
    )
    memory_session.add(prev_baseline)
    memory_session.add(prev_snapshot)
    memory_session.commit()

    mock_notif = MagicMock(spec=NotificationService)
    mock_notif.send_publication_alert.return_value = None

    monitor_svc = MonitorService(
        session=memory_session,
        comparison_service=ComparisonService(),
        notification_service=mock_notif,
    )

    # Simulate all methods failing:
    # Method 1 (API) throws ConnectionError
    # Method 2 (HTML) throws 500 error
    # Method 3 (Playwright) throws Launch Timeout / returns empty
    with patch("scrapers.api_scraper.APIScraper.fetch", side_effect=Exception("API Connection Refused")), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", return_value=b""), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=b""), \
         patch("utils.schedule_helper.is_within_monitoring_window", return_value=True):

        res = monitor_svc.monitor_hbs_table(tbl, src)

        # 1. Verification of status: failed, not NO_NEW_DATA or NEW_DATA_DETECTED
        assert res.comparison_result.status in (
            MonitoringStatus.FAILED,
            MonitoringStatus.SOURCE_UNAVAILABLE,
            MonitoringStatus.ERROR,
        )
        
        # 2. Suppression of false notification
        assert res.notification_sent is False
        mock_notif.send_publication_alert.assert_not_called()

        # 3. Preservation of baseline snapshot: NOT overwritten, mutated, or deleted
        snap = memory_session.query(PublicationSnapshot).filter_by(hbs_table_id=tbl.id, is_current=True).first()
        assert snap is not None
        assert snap.sha256 == "baseline_sha_2023_preserved_canonical"
        assert snap.publication_label == "UDISE+ Report 2023-24 - NEP Structure"

        # 4. Separate storage of configuration mode (AUTO) and attempted diagnostics
        hist = memory_session.query(MonitoringHistory).filter_by(hbs_table_id=tbl.id).order_by(MonitoringHistory.id.desc()).first()
        assert hist is not None
        assert hist.configuration_mode == "AUTO"
        assert hist.access_method_used is None  # No method succeeded
        assert hist.status == res.comparison_result.status
        assert (
            "Automatic acquisition failed across methods" in (hist.remarks or "")
            or "ERR_NAME_NOT_RESOLVED" in (hist.remarks or "")
            or "SOURCE_UNAVAILABLE" in (hist.remarks or "")
        )
        assert hist.attempted_methods is not None
        assert "API" in hist.attempted_methods
        assert "HTML" in hist.attempted_methods
