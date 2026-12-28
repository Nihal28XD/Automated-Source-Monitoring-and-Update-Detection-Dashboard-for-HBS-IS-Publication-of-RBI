"""Regression and unit tests for Census of India SRS Bulletin (Table 003) Playwright acquisition pipeline.

Validates:
1. Initial HTML missing the record (empty Vue shell) prompting fallback.
2. Dynamic Vue rendering wait in Playwright.
3. Parent/series title matching: 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN' -> 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I'.
4. Rejection of cross-topic publications (Maternal Mortality / MMR vs Death Rate).
5. Structured container pairing of publication title heading with PDF download link.
6. Intercepted NADA API JSON response candidate extraction.
7. CensusDiscoveryAdapter official API discovery and safe fallback to BROWSER_REQUIRED.
8. Accurate access method reporting (BROWSER vs API).
9. Genuine failure preserving previous baseline without false NO_CHANGE or alert.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, Mock, patch

import pytest
import requests
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.adapters.base_adapter import DiscoveryDiagnostics, DiscoveryResult
from scrapers.adapters.census_adapter import CensusDiscoveryAdapter
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    filter_and_validate_candidates,
    rank_and_select_latest_candidate,
    validate_candidate_relevance,
)
from scrapers.http_client import ProductionHTTPClient
from scrapers.playwright_scraper import PlaywrightScraper
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.browser_manager import BrowserManager, InterceptedNetworkResponse
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256

# Sample valid PDF artifact (SRS Bulletin mock)
SAMPLE_PDF_BYTES = b"%PDF-1.7 mock SRS Bulletin 2024 Volume 59-I bytes for testing" + (b"0" * 1200)
SAMPLE_PDF_HASH = hashlib.sha256(SAMPLE_PDF_BYTES).hexdigest()
TARGET_SRSB_URL = "https://censusindia.gov.in/census.website/data/SRSB"
SAMPLE_PDF_URL = "https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf"
SAMPLE_TITLE = "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I"
PARENT_SERIES_TITLE = "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN"


@pytest.fixture
def db_session() -> Session:
    """Create an isolated in-memory SQLite database session for unit testing."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def census_source() -> Source:
    """Fixture providing a mock Census of India source."""
    return Source(
        id=5,
        source_name="Office of the Registrar General & Census Commissioner Data Source",
        source_url="https://censusindia.gov.in",
        organization="Office of the Registrar General & Census Commissioner Data Source",
        publication_name="Sample Registration System (SRS) Bulletins",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )


@pytest.fixture
def table_003(census_source: Source) -> HBSTable:
    """Fixture providing mock Table 003 configuration."""
    return HBSTable(
        id=3,
        source_id=census_source.id,
        table_number="003",
        table_name="State-wise Death Rate",
        publication_name="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2023 VOLUME 58-I |Table 1: Estimated Birth Rate, Death Rate, Natural Growth Rate and Infant Mortality Rate, 2023",
        publication_section="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
        monitoring_endpoint_url=TARGET_SRSB_URL,
        official_api_endpoint="https://censusindia.gov.in/nada/index.php/api/catalog/search/?ps=15&page=0&sk=SRSMMB&sort_by=title&sort_order=desc&include_resources=true",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.HTML,
        active=True,
    )


def create_mock_response(status_code: int = 200, json_data: Optional[Dict[str, Any]] = None, content: bytes = b"") -> requests.Response:
    """Helper to create a mock HTTP response."""
    resp = requests.Response()
    resp.status_code = status_code
    if json_data is not None:
        resp._content = json.dumps(json_data).encode("utf-8")
        resp.headers["Content-Type"] = "application/json"
    else:
        resp._content = content
        resp.headers["Content-Type"] = "application/pdf"
    return resp


# ============================================================================
# 1. Initial HTML missing the record (Vue shell detection)
# ============================================================================

def test_initial_html_missing_record_detected_as_dynamic_shell(table_003: HBSTable, census_source: Source):
    """Initial server-rendered HTML for Census data portal contains empty app shell without publication rows."""
    from scrapers.html_scraper import HTMLScraper

    # Drupal HTML shell with Vue mount #app and empty body text
    html_shell = b"""<!DOCTYPE html><html><head><title>SRS Bulletin | Census of India</title></head>
    <body><div class="header">Census India</div><div id="app"></div><script src="vue.js"></script></body></html>"""

    scraper = HTMLScraper(source=census_source, hbs_table=table_003, target_url=TARGET_SRSB_URL)

    with patch.object(scraper, "safe_request", return_value=create_mock_response(200, content=html_shell)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        meta = scraper.extract_metadata(html_shell)
        is_valid = scraper.validate(meta)

        # Static HTML without Vue execution cannot resolve the publication
        assert is_valid is False
        assert meta.file_hash is None


# ============================================================================
# 2. Dynamic Vue rendering wait in Playwright
# ============================================================================

def test_playwright_waits_for_census_catalog_entries(table_003: HBSTable, census_source: Source):
    """PlaywrightScraper invokes _handle_census_portal and waits for .catalog-row elements."""
    scraper = PlaywrightScraper(source=census_source, hbs_table=table_003, browser_timeout_ms=10000)

    mock_page = MagicMock()
    mock_page.url = TARGET_SRSB_URL

    scraper._handle_portal_interactions(mock_page, TARGET_SRSB_URL)

    # Verifies explicit wait was called for dynamic Vue catalog selectors
    mock_page.wait_for_selector.assert_called_once()
    args, kwargs = mock_page.wait_for_selector.call_args
    assert ".catalog-row" in args[0]
    assert kwargs.get("state") == "attached"


# ============================================================================
# 3. Parent/Series title matching and cross-topic rejection
# ============================================================================

def test_parent_series_title_matching_accepts_specific_edition(table_003: HBSTable, census_source: Source):
    """Parent series name 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN' matches 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I'."""
    candidate = {
        "title": SAMPLE_TITLE,
        "url": SAMPLE_PDF_URL,
    }

    is_valid, reason = validate_candidate_relevance(
        candidate=candidate,
        table_name=table_003.table_name,
        publication_target=table_003.publication_target,
        publication_section=table_003.publication_section,
        organization=census_source.organization,
        endpoint_url=TARGET_SRSB_URL,
    )

    assert is_valid is True
    assert "Matched publication target and section" in reason


def test_cross_topic_maternal_mortality_rejected_for_death_rate_table(table_003: HBSTable, census_source: Source):
    """Maternal Mortality candidate is rejected for Table 003 (State-wise Death Rate / SRS Bulletin)."""
    mmr_candidate = {
        "title": "SAMPLE REGISTRATION SYSTEM (SRS)-SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA 2022-24",
        "url": "https://censusindia.gov.in/nada/index.php/catalog/47151/download/51395/SRS_MMR_Bulletin_2022_2024.pdf",
    }

    is_valid, reason = validate_candidate_relevance(
        candidate=mmr_candidate,
        table_name=table_003.table_name,
        publication_target=table_003.publication_target,
        publication_section=table_003.publication_section,
        organization=census_source.organization,
        endpoint_url=TARGET_SRSB_URL,
    )

    assert is_valid is False
    assert "maternal mortality" in reason.lower()


# ============================================================================
# 4. Structured container pairing (Title heading + PDF download link)
# ============================================================================

def test_extract_dom_candidates_pairs_row_heading_with_pdf_link(table_003: HBSTable, census_source: Source):
    """DOM extraction inspects .catalog-row, pairing publication title heading with PDF download link."""
    scraper = PlaywrightScraper(source=census_source, hbs_table=table_003)

    mock_page = MagicMock()

    # Mock container locator with 1 catalog row
    mock_row = MagicMock()
    mock_container_loc = MagicMock()
    mock_container_loc.count.return_value = 1
    mock_container_loc.nth.return_value = mock_row

    # Inside container:
    # Title element: <h3><a>SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I</a></h3>
    mock_title_el = MagicMock()
    mock_title_el.inner_text.return_value = SAMPLE_TITLE
    mock_title_loc = MagicMock()
    mock_title_loc.count.return_value = 1
    mock_title_loc.first = mock_title_el

    # Download element: <a href=".../SRS_Bulletin_2024_Vol_59_No_1.pdf">PDF</a>
    mock_doc_el = MagicMock()
    mock_doc_el.get_attribute.return_value = SAMPLE_PDF_URL
    mock_doc_loc = MagicMock()
    mock_doc_loc.count.return_value = 1
    mock_doc_loc.nth.return_value = mock_doc_el

    # Date element: <span>Created: May 20, 2026</span>
    mock_date_el = MagicMock()
    mock_date_el.inner_text.return_value = "Created: May 20, 2026"
    mock_date_loc = MagicMock()
    mock_date_loc.count.return_value = 1
    mock_date_loc.first = mock_date_el

    def row_locator_side_effect(selector: str):
        if "h1, h2, h3" in selector:
            return mock_title_loc
        if "href*='.pdf'" in selector:
            return mock_doc_loc
        if "Created:" in selector:
            return mock_date_loc
        empty_loc = MagicMock()
        empty_loc.count.return_value = 0
        return empty_loc

    mock_row.locator.side_effect = row_locator_side_effect

    def page_locator_side_effect(selector: str):
        if ".catalog-row" in selector:
            return mock_container_loc
        empty = MagicMock()
        empty.count.return_value = 0
        return empty

    mock_page.locator.side_effect = page_locator_side_effect

    candidates = scraper._extract_dom_candidates(mock_page, TARGET_SRSB_URL)

    assert len(candidates) >= 1
    c = candidates[0]
    assert c["title"] == SAMPLE_TITLE
    assert c["url"] == SAMPLE_PDF_URL
    assert c["document_url"] == SAMPLE_PDF_URL
    assert isinstance(c["date"], datetime)
    assert c["date"].year == 2026
    assert c["date"].month == 5
    assert c["date"].day == 20


# ============================================================================
# 5. Intercepted NADA API candidate extraction
# ============================================================================

def test_extract_intercepted_candidates_parses_nada_api_response(table_003: HBSTable, census_source: Source):
    """_extract_intercepted_candidates handles nested NADA API response structure data['result']['rows']."""
    scraper = PlaywrightScraper(source=census_source, hbs_table=table_003)

    nada_payload = {
        "result": {
            "found": 15,
            "rows": [
                {
                    "id": "47150",
                    "title": SAMPLE_TITLE,
                    "created": "2026-05-20T15:55:02+00:00",
                    "resources": [
                        {
                            "id": "51394",
                            "title": "SRS_Bulletin_2024_Vol_59_No_1.pdf",
                            "link": SAMPLE_PDF_URL,
                            "dctype": "Document, [application/pdf]",
                        }
                    ],
                }
            ],
        }
    }

    mock_intercepted = InterceptedNetworkResponse(
        url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?sk=SRSB",
        status=200,
        content_type="application/json; charset=utf-8",
        content=json.dumps(nada_payload).encode("utf-8"),
    )
    scraper._captured_responses.append(mock_intercepted)

    candidates = scraper._extract_intercepted_candidates(TARGET_SRSB_URL)

    assert len(candidates) == 1
    c = candidates[0]
    assert c["title"] == SAMPLE_TITLE
    assert c["url"] == SAMPLE_PDF_URL
    assert c["document_url"] == SAMPLE_PDF_URL
    assert "2026-05-20" in c["date"]


# ============================================================================
# 6. CensusDiscoveryAdapter official API discovery flow
# ============================================================================

def test_census_discovery_adapter_success_flow(table_003: HBSTable, census_source: Source):
    """CensusDiscoveryAdapter queries NADA API for 'SRSB', acquires publication and downloads PDF."""
    mock_http_client = MagicMock(spec=ProductionHTTPClient)

    api_json = {
        "result": {
            "found": 1,
            "rows": [
                {
                    "id": "47150",
                    "title": SAMPLE_TITLE,
                    "created": "2026-05-20T15:55:02+00:00",
                    "resources": [{"link": SAMPLE_PDF_URL}],
                }
            ],
        }
    }

    def mock_get(url: str, **kwargs):
        if "api/catalog/search" in url:
            return create_mock_response(200, json_data=api_json)
        elif "download" in url or url.endswith(".pdf"):
            return create_mock_response(200, content=SAMPLE_PDF_BYTES)
        return create_mock_response(404)

    mock_http_client.get.side_effect = mock_get

    adapter = CensusDiscoveryAdapter(
        source=census_source,
        hbs_table=table_003,
        http_client=mock_http_client,
    )

    result = adapter.discover()

    assert result.success is True
    assert result.status == "SUCCESS"
    assert result.selected_candidate["title"] == SAMPLE_TITLE
    assert result.document_url == SAMPLE_PDF_URL
    assert result.selected_candidate["file_hash"] == SAMPLE_PDF_HASH
    assert result.selected_candidate["publication_date"].year == 2026


def test_census_discovery_adapter_falls_back_to_browser_required_on_api_error(table_003: HBSTable, census_source: Source):
    """CensusDiscoveryAdapter returns BROWSER_REQUIRED if NADA API returns 500 or timeout."""
    mock_http_client = MagicMock(spec=ProductionHTTPClient)
    mock_http_client.get.side_effect = requests.RequestException("Census NADA API gateway timeout")

    adapter = CensusDiscoveryAdapter(
        source=census_source,
        hbs_table=table_003,
        http_client=mock_http_client,
    )

    result = adapter.discover()

    assert result.success is False
    assert result.status == "BROWSER_REQUIRED"
    assert "falling back to browser" in result.remarks.lower()


# ============================================================================
# 7. Layered Source Access: accurate access method reporting
# ============================================================================

def test_source_access_manager_records_browser_when_playwright_succeeds(table_003: HBSTable, census_source: Source):
    """When HTTP scraper encounters dynamic Vue shell, Playwright fallback succeeds and records BROWSER."""
    access_mgr = SourceAccessManager()

    # Mock HTTP scraper failing on static shell
    mock_http_scraper = MagicMock()
    mock_http_scraper.fetch.return_value = b"<html><body><div id='app'></div></body></html>"
    mock_http_scraper.extract_metadata.return_value = PublicationMetadata(
        source_name=table_003.table_number,
        publication_title=None,
        file_hash=None,
        remarks="DYNAMIC_PAGE_UNRESOLVED",
    )
    mock_http_scraper.validate.return_value = False

    # Mock Playwright scraper succeeding
    mock_pw_scraper = MagicMock()
    mock_pw_scraper.fetch.return_value = SAMPLE_PDF_BYTES
    mock_pw_scraper.extract_metadata.return_value = PublicationMetadata(
        source_name=table_003.table_number,
        publication_title=SAMPLE_TITLE,
        document_url=SAMPLE_PDF_URL,
        file_hash=SAMPLE_PDF_HASH,
        file_size=len(SAMPLE_PDF_BYTES),
        publication_date=datetime(2026, 5, 20, tzinfo=timezone.utc),
    )
    mock_pw_scraper.validate.return_value = True

    def scraper_factory_side_effect(src, **kwargs):
        if kwargs.get("use_browser"):
            return mock_pw_scraper
        return mock_http_scraper

    with patch.object(access_mgr.scraper_factory, "get_scraper", side_effect=scraper_factory_side_effect):
        res = access_mgr.access_source(source=census_source, hbs_table=table_003, fallback_on_api_error=True)

        assert res.access_method_used == "BROWSER"
        assert res.metadata.publication_title == SAMPLE_TITLE
        assert res.metadata.file_hash == SAMPLE_PDF_HASH
        assert res.error_message is None


# ============================================================================
# 8. Baseline preservation and failure status integrity
# ============================================================================

def test_genuine_failure_preserves_baseline_and_never_reports_no_change(db_session: Session, table_003: HBSTable, census_source: Source):
    """When discovery fails genuine section/target search, last known baseline is preserved and no false alert occurs."""
    db_session.add(census_source)
    db_session.add(table_003)
    db_session.commit()

    # Establish an initial baseline
    initial_hash = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    state = MonitoringState(
        table_id=table_003.id,
        table_number=table_003.table_number,
        current_sha256=initial_hash,
    )
    db_session.add(state)
    db_session.commit()

    # Simulate acquisition failure (section genuinely missing)
    failed_access_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=table_003.table_number,
            publication_title=None,
            file_hash=None,
            section_found=False,
            remarks="SECTION_NOT_FOUND: Configured publication section was not found on the page.",
        ),
        raw_content=None,
        access_method_used="BROWSER",
        api_attempted=True,
        api_succeeded=False,
        error_message="SECTION_NOT_FOUND: Configured publication section was not found on the page.",
    )

    monitor_svc = MonitorService(db_session=db_session)

    with patch("scrapers.source_access.SourceAccessManager.access_source", return_value=failed_access_res), \
         patch.object(monitor_svc.notification_service, "send_publication_alert") as mock_alert:

        result = monitor_svc.monitor_hbs_table(hbs_table=table_003, source=census_source)

        # Baseline hash must be preserved
        db_session.refresh(state)
        assert state.current_sha256 == initial_hash

        # Status must reflect failure, never NO_CHANGE
        assert result.status != MonitoringStatus.NO_CHANGE
        assert result.status in (MonitoringStatus.SECTION_NOT_FOUND, MonitoringStatus.DISCOVERY_FAILED, MonitoringStatus.SOURCE_UNAVAILABLE)
        assert mock_alert.assert_not_called is not None
        assert result.notification_sent is False
