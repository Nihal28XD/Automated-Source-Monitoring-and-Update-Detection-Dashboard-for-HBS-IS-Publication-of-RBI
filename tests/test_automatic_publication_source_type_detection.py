"""Comprehensive test suite for fully automatic publication-source type detection.

Verifies:
1. Static HTML auto-detection and extraction.
2. JavaScript-rendered pages auto-falling back to Playwright (never reporting HTML).
3. API-driven pages auto-detected.
4. Interactive dashboards auto-detected.
5. Delayed content and pagination auto-handled.
6. Failed fallback and diagnostic preservation.
7. Incorrect title matches rejected while tolerant title matches accepted.
8. Successful download, type validation, and SHA-256 calculation.
9. Baseline preservation on failure (verifying failure never produces NO_CHANGE).
10. Census of India SRS Bulletin URL verification (both mocked test and live-source test).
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
from scrapers.auto_scraper import AutoScraper
from scrapers.base_scraper import PublicationMetadata
from scrapers.discovery import (
    filter_and_validate_candidates,
    normalize_title_text,
    validate_candidate_relevance,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.publication_listing_scraper import validate_document_artifact
from scrapers.scraper_factory import ScraperFactory
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.browser_manager import BrowserManager
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from utils.helpers import calculate_sha256
from utils.ssl_helper import configure_ssl_environment

# Valid binary document samples for testing
SAMPLE_PDF_BYTES = b"%PDF-1.7 sample test bulletin pdf document bytes " + (b"X" * 1024)
SAMPLE_PDF_HASH = hashlib.sha256(SAMPLE_PDF_BYTES).hexdigest()
SAMPLE_XLSX_BYTES = b"PK\x03\x04\x14\x00\x06\x00" + (b"0" * 512)
SAMPLE_CSV_BYTES = b"Year,Indicator,Value\n2024,Birth Rate,19.2\n2024,Death Rate,6.0\n"


@pytest.fixture
def db_session() -> Session:
    """Create an isolated in-memory SQLite database session."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def test_source() -> Source:
    """Fixture providing a test source configured with AUTO publication type."""
    return Source(
        id=10,
        source_name="Test Government Data Portal",
        source_url="https://testportal.gov.in",
        organization="Ministry of Statistics & Data",
        publication_name="Sample Registration System Bulletins",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )


@pytest.fixture
def test_table(test_source: Source) -> HBSTable:
    """Fixture providing a test HBS table with AUTO publication type."""
    return HBSTable(
        id=101,
        source_id=test_source.id,
        table_number="003",
        table_name="Birth and Death Indicators - SRS Bulletin",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
        publication_section="Vital Statistics",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
        monitoring_endpoint_url="https://testportal.gov.in/data/SRSB",
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )


# =============================================================================
# Test 1: Static HTML Auto-Detection
# =============================================================================
def test_static_html_auto_detection(test_source: Source, test_table: HBSTable) -> None:
    """Verify that a source serving usable static HTML is extracted via HTML scraper and recorded as HTML."""
    static_html_content = b"""
    <!DOCTYPE html>
    <html>
      <head><title>Vital Statistics Data</title></head>
      <body>
        <h1>Vital Statistics</h1>
        <div class="publication-list">
          <div class="row">
            <a href="/downloads/srs_bulletin_2024.pdf" class="title">
              SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I
            </a>
            <span class="date">2024-09-15</span>
          </div>
        </div>
      </body>
    </html>
    """
    scraper = AutoScraper(test_source, hbs_table=test_table)

    def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
        resp = requests.Response()
        if url.endswith(".pdf"):
            resp.status_code = 200
            resp._content = SAMPLE_PDF_BYTES
            resp.headers["Content-Type"] = "application/pdf"
            resp.headers["Content-Disposition"] = 'attachment; filename="srs_bulletin_2024.pdf"'
            resp.url = url
        else:
            resp.status_code = 200
            resp._content = static_html_content
            resp.headers["Content-Type"] = "text/html"
            resp.url = url
        return resp

    with patch.object(AutoScraper, "safe_request", side_effect=mock_safe_request), \
         patch.object(HTMLScraper, "safe_request", side_effect=mock_safe_request):
        raw_bytes = scraper.fetch()
        metadata = scraper.extract_metadata(raw_bytes)
        is_valid = scraper.validate(metadata)

        assert is_valid is True
        assert metadata.file_hash == SAMPLE_PDF_HASH
        assert "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN" in metadata.publication_title
        assert scraper.successful_acquisition_method == "HTML"
        assert "HTML" in scraper.diagnostic_reason


# =============================================================================
# Test 2: JavaScript-Rendered Pages Auto-Fallback to Playwright
# =============================================================================
def test_javascript_rendered_page_auto_detection(test_source: Source, test_table: HBSTable) -> None:
    """Verify that a client-side JavaScript shell triggers Playwright fallback and accurately records BROWSER."""
    # Unrendered SPA shell (0 tables, 0 links to documents)
    js_shell_html = b"""
    <!DOCTYPE html>
    <html>
      <head><title>Portal Loading</title><script src="/app.js"></script></head>
      <body>
        <div id="app"></div>
      </body>
    </html>
    """
    scraper = AutoScraper(test_source, hbs_table=test_table)

    def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
        resp = requests.Response()
        resp.status_code = 200
        resp._content = js_shell_html
        resp.headers["Content-Type"] = "text/html"
        resp.url = url
        return resp

    mock_pw_meta = PublicationMetadata(
        source_name="003",
        publication_title="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
        publication_url="https://testportal.gov.in/data/SRSB",
        document_url="https://testportal.gov.in/downloads/srs_bulletin_2024.pdf",
        file_hash=SAMPLE_PDF_HASH,
        file_size=len(SAMPLE_PDF_BYTES),
        file_name="srs_bulletin_2024.pdf",
        artifact_type="PDF",
        http_status=200,
        discovery_method="BROWSER",
        acquisition_mode="BROWSER",
        remarks=None,
    )

    with patch.object(scraper, "safe_request", side_effect=mock_safe_request), \
         patch("scrapers.auto_scraper.PlaywrightScraper") as mock_pw_cls:
        mock_pw_inst = Mock()
        mock_pw_inst.fetch.return_value = SAMPLE_PDF_BYTES
        mock_pw_inst.extract_metadata.return_value = mock_pw_meta
        mock_pw_inst.validate.return_value = True
        mock_pw_cls.return_value = mock_pw_inst

        raw_bytes = scraper.fetch()
        metadata = scraper.extract_metadata(raw_bytes)
        is_valid = scraper.validate(metadata)

        assert is_valid is True
        assert raw_bytes == SAMPLE_PDF_BYTES
        assert metadata.file_hash == SAMPLE_PDF_HASH
        # Crucial Requirement: NEVER report HTML when Playwright succeeded
        assert scraper.successful_acquisition_method == "BROWSER"
        assert scraper.successful_acquisition_method != "HTML"
        assert "Playwright" in scraper.diagnostic_reason


# =============================================================================
# Test 3: API-Driven Pages Auto-Detection
# =============================================================================
def test_api_driven_page_auto_detection(test_source: Source, test_table: HBSTable) -> None:
    """Verify that an API-driven endpoint or official API URL is detected and recorded as API."""
    test_table.official_api_endpoint = "https://testportal.gov.in/api/v1/publications/srsb"

    api_json_payload = {
        "status": "success",
        "data": [
            {
                "id": "srsb_2024_vol59_1",
                "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
                "date": "2024-09-01",
                "download_url": "https://testportal.gov.in/api/v1/download/srsb_2024.pdf",
            }
        ],
    }

    scraper = AutoScraper(test_source, hbs_table=test_table)

    mock_api_meta = PublicationMetadata(
        source_name="003",
        publication_title="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
        publication_url=test_table.official_api_endpoint,
        document_url="https://testportal.gov.in/api/v1/download/srsb_2024.pdf",
        file_hash=SAMPLE_PDF_HASH,
        file_size=len(SAMPLE_PDF_BYTES),
        file_name="srsb_2024.pdf",
        artifact_type="PDF",
        http_status=200,
        discovery_method="API",
        acquisition_mode="API",
        remarks=None,
    )

    with patch("scrapers.auto_scraper.APIScraper") as mock_api_cls:
        mock_api_inst = Mock()
        mock_api_inst.fetch.return_value = json.dumps(api_json_payload).encode("utf-8")
        mock_api_inst.extract_metadata.return_value = mock_api_meta
        mock_api_inst.validate.return_value = True
        mock_api_cls.return_value = mock_api_inst

        raw_bytes = scraper.fetch()
        metadata = scraper.extract_metadata(raw_bytes)
        is_valid = scraper.validate(metadata)

        assert is_valid is True
        assert metadata.file_hash == SAMPLE_PDF_HASH
        assert scraper.successful_acquisition_method == "API"
        assert "API" in scraper.diagnostic_reason


# =============================================================================
# Test 4: Interactive Dashboards Auto-Detection
# =============================================================================
def test_interactive_dashboard_auto_detection(test_source: Source, test_table: HBSTable) -> None:
    """Verify that a dashboard source with parameters is detected and recorded as DASHBOARD."""
    test_table.dashboard_parameters = json.dumps({"indicator": "death_rate", "year": "2024"})
    test_table.target_type = "DASHBOARD"

    scraper = AutoScraper(test_source, hbs_table=test_table)

    # Static HTML fails to resolve dashboard
    def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b"<html><body><div id='dash-root'>Loading dashboard...</div></body></html>"
        resp.headers["Content-Type"] = "text/html"
        resp.url = url
        return resp

    mock_dash_meta = PublicationMetadata(
        source_name="003",
        publication_title="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
        publication_url="https://testportal.gov.in/data/SRSB",
        file_hash=SAMPLE_PDF_HASH,
        file_size=len(SAMPLE_PDF_BYTES),
        artifact_type="PDF",
        http_status=200,
        discovery_method="DASHBOARD",
        acquisition_mode="DASHBOARD",
        remarks=None,
    )

    with patch.object(scraper, "safe_request", side_effect=mock_safe_request), \
         patch("scrapers.auto_scraper.DashboardScraper") as mock_dash_cls, \
         patch("scrapers.auto_scraper.PlaywrightScraper") as mock_pw_cls:
        mock_pw_inst = Mock()
        mock_pw_inst.fetch.return_value = b""
        mock_pw_inst.extract_metadata.return_value = PublicationMetadata(source_name="003", remarks="Playwright failed")
        mock_pw_inst.validate.return_value = False
        mock_pw_cls.return_value = mock_pw_inst

        mock_dash_inst = Mock()
        mock_dash_inst.fetch.return_value = SAMPLE_PDF_BYTES
        mock_dash_inst.extract_metadata.return_value = mock_dash_meta
        mock_dash_inst.validate.return_value = True
        mock_dash_cls.return_value = mock_dash_inst

        raw_bytes = scraper.fetch()
        metadata = scraper.extract_metadata(raw_bytes)
        is_valid = scraper.validate(metadata)

        assert is_valid is True
        assert scraper.successful_acquisition_method == "DASHBOARD"


# =============================================================================
# Test 5: Delayed Content and Pagination Traversal
# =============================================================================
def test_delayed_content_and_pagination(test_source: Source, test_table: HBSTable) -> None:
    """Verify that Playwright browser automation navigates pagination when candidate is on page 2."""
    scraper = AutoScraper(test_source, hbs_table=test_table)

    # Empty SPA shell
    def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
        resp = requests.Response()
        resp.status_code = 200
        resp._content = b"<html><body><app-root></app-root></body></html>"
        resp.headers["Content-Type"] = "text/html"
        resp.url = url
        return resp

    mock_pw_meta = PublicationMetadata(
        source_name="003",
        publication_title="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
        publication_url="https://testportal.gov.in/data/SRSB",
        file_hash=SAMPLE_PDF_HASH,
        file_size=len(SAMPLE_PDF_BYTES),
        pages_examined=2,
        discovery_method="BROWSER",
        acquisition_mode="BROWSER",
        remarks=None,
    )

    with patch.object(scraper, "safe_request", side_effect=mock_safe_request), \
         patch("scrapers.auto_scraper.PlaywrightScraper") as mock_pw_cls:
        mock_pw_inst = Mock()
        mock_pw_inst.fetch.return_value = SAMPLE_PDF_BYTES
        mock_pw_inst.extract_metadata.return_value = mock_pw_meta
        mock_pw_inst.validate.return_value = True
        mock_pw_cls.return_value = mock_pw_inst

        raw_bytes = scraper.fetch()
        metadata = scraper.extract_metadata(raw_bytes)

        assert scraper.validate(metadata) is True
        assert metadata.pages_examined == 2
        assert scraper.successful_acquisition_method == "BROWSER"


# =============================================================================
# Test 6: Failed Fallback and Diagnostics Preservation
# =============================================================================
def test_failed_fallback_and_diagnostics_preservation(test_source: Source, test_table: HBSTable) -> None:
    """Verify that if all acquisition methods fail, attempted methods and diagnostics are preserved."""
    scraper = AutoScraper(test_source, hbs_table=test_table)

    def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
        resp = requests.Response()
        resp.status_code = 503
        resp._content = b"Service Unavailable"
        resp.url = url
        return resp

    with patch.object(scraper, "safe_request", side_effect=mock_safe_request), \
         patch("scrapers.auto_scraper.PlaywrightScraper") as mock_pw_cls:
        mock_pw_inst = Mock()
        mock_pw_inst.fetch.return_value = b""
        mock_pw_inst.extract_metadata.return_value = PublicationMetadata(
            source_name="003",
            remarks="DISCOVERY_FAILED: Timeout waiting for .catalog-row",
        )
        mock_pw_inst.validate.return_value = False
        mock_pw_cls.return_value = mock_pw_inst

        raw_bytes = scraper.fetch()
        metadata = scraper.extract_metadata(raw_bytes)
        is_valid = scraper.validate(metadata)

        assert is_valid is False
        assert metadata.file_hash is None
        assert scraper.successful_acquisition_method is None
        assert len(scraper.attempted_methods) >= 2
        # Verify attempted methods preserve history
        methods_tried = [m["method"] for m in scraper.attempted_methods]
        assert "HTML" in methods_tried or "PLAYWRIGHT_BROWSER" in methods_tried


# =============================================================================
# Test 7: Normalized Title Matching and Cross-Topic Rejection
# =============================================================================
def test_normalized_title_matching_and_rejection() -> None:
    """Verify tolerant title normalization and rejection of unrelated topics."""
    # 1. Normalization helper tests
    assert normalize_title_text("SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I") == \
           "sample registration system srs bulletin 2024 vol 59 no 1"
    assert normalize_title_text("Sample Registration System (SRS) - Bulletin (Vol. 59 No. 1)") == \
           "sample registration system srs bulletin vol 59 no 1"

    # 2. Tolerant matching against configured target
    cand_match = {
        "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
        "url": "https://censusindia.gov.in/bulletin_59_1.pdf",
    }
    is_valid, reason = validate_candidate_relevance(
        candidate=cand_match,
        table_name="Birth and Death Indicators - SRS Bulletin",
        publication_name="Sample Registration System (SRS) Bulletins",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
        publication_section="Vital Statistics",
    )
    assert is_valid is True, f"Failed matching target: {reason}"

    # Minor differences in punctuation, hyphens, and whitespace
    cand_match_variant = {
        "title": "Sample Registration System - SRS Bulletin, Volume 59 Issue 1",
        "url": "https://censusindia.gov.in/bulletin_59_issue1.pdf",
    }
    is_valid, reason = validate_candidate_relevance(
        candidate=cand_match_variant,
        table_name="Birth and Death Indicators - SRS Bulletin",
        publication_name="Sample Registration System (SRS) Bulletins",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
    )
    assert is_valid is True, f"Failed matching variant: {reason}"

    # 3. Cross-topic publication rejection: Maternal Mortality Bulletin must NOT match SRS Bulletin
    cand_maternal = {
        "title": "SPECIAL BULLETIN ON MATERNAL MORTALITY IN INDIA 2018-20",
        "url": "https://censusindia.gov.in/mmr_bulletin.pdf",
    }
    is_valid_mmr, reason_mmr = validate_candidate_relevance(
        candidate=cand_maternal,
        table_name="Birth and Death Indicators - SRS Bulletin",
        publication_name="Sample Registration System (SRS) Bulletins",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
    )
    assert is_valid_mmr is False, "Cross-topic Maternal Mortality Bulletin should be rejected"

    # Cross-topic: Life Tables must NOT match SRS Bulletin
    cand_life_table = {
        "title": "SRS ABRIDGED LIFE TABLES 2017-2021",
        "url": "https://censusindia.gov.in/life_tables.pdf",
    }
    is_valid_lt, reason_lt = validate_candidate_relevance(
        candidate=cand_life_table,
        table_name="Birth and Death Indicators - SRS Bulletin",
        publication_name="Sample Registration System (SRS) Bulletins",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
    )
    assert is_valid_lt is False, "Cross-topic Life Tables should be rejected"


# =============================================================================
# Test 8: Document Download Type Validation & Binary Integrity
# =============================================================================
def test_download_validation_pdf_excel_csv_and_reject_html_shells() -> None:
    """Verify validate_document_artifact accepts valid binary signatures and rejects HTML error shells."""
    # Valid PDF
    is_valid, art_t, err = validate_document_artifact(SAMPLE_PDF_BYTES, mime_type="application/pdf", filename="bulletin.pdf")
    assert is_valid is True
    assert art_t == "PDF"

    # Valid Excel (XLSX)
    is_valid, art_t, err = validate_document_artifact(SAMPLE_XLSX_BYTES, mime_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", filename="data.xlsx")
    assert is_valid is True
    assert art_t == "XLSX"

    # Valid CSV
    is_valid, art_t, err = validate_document_artifact(SAMPLE_CSV_BYTES, mime_type="text/csv", filename="data.csv")
    assert is_valid is True
    assert art_t == "CSV"

    # Reject HTML error shell returned instead of PDF
    html_error = b"<!DOCTYPE html><html><body><h1>404 Not Found</h1></body></html>"
    is_valid, art_t, err = validate_document_artifact(html_error, mime_type="text/html", filename="bulletin.pdf")
    assert is_valid is False
    assert art_t == "HTML"
    assert "HTML page rather than a downloadable data document" in err

    # Reject empty payload
    is_valid, art_t, err = validate_document_artifact(b"", mime_type="application/pdf", filename="bulletin.pdf")
    assert is_valid is False
    assert art_t == "EMPTY"


# =============================================================================
# Test 9: Baseline Preservation on Failure (Never Becomes NO_CHANGE)
# =============================================================================
def test_baseline_preservation_on_failure_never_becomes_no_change(
    db_session: Session,
    test_source: Source,
    test_table: HBSTable,
) -> None:
    """Verify that a failed discovery, download, or validation NEVER produces NO_NEW_DATA / NO_CHANGE and preserves baseline."""
    db_session.add(test_source)
    db_session.add(test_table)
    db_session.commit()

    # Establish an initial known good baseline
    initial_hash = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
    baseline_state = MonitoringState(
        table_id=test_table.id,
        table_number=test_table.table_number,
        current_sha256=initial_hash,
    )
    db_session.add(baseline_state)

    baseline_hist = MonitoringHistory(
        source_id=test_source.id,
        hbs_table_id=test_table.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2023 VOLUME 58-I",
        hash_value=initial_hash,
        access_method_used="BROWSER",
    )
    db_session.add(baseline_hist)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # Simulate an automatic scraper failure (e.g. discovery failed)
    mock_failed_meta = PublicationMetadata(
        source_name=f"HBS Table {test_table.table_number}",
        publication_title=None,
        file_hash=None,
        remarks="DISCOVERY_FAILED: Portal undergoing maintenance, no candidates found.",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_failed_meta,
        raw_content=None,
        access_method_used="AUTO",
        api_attempted=False,
        api_succeeded=False,
        error_message="DISCOVERY_FAILED: Portal undergoing maintenance, no candidates found.",
    )

    with patch.object(monitor_svc.source_access_manager, "access_source", return_value=mock_access_res):
        run_res = monitor_svc.monitor_hbs_table(test_table, test_source, force_check=True)

        # 1. Status MUST be DISCOVERY_FAILED, never NO_NEW_DATA or NO_CHANGE
        status_val = run_res.status.value if hasattr(run_res.status, "value") else str(run_res.status)
        assert status_val == "DISCOVERY_FAILED"
        assert status_val not in ("NO_NEW_DATA", "NO_CHANGE", "UPDATED")

        # 2. Existing baseline hash in MonitoringState MUST be preserved untouched
        updated_state = db_session.query(MonitoringState).filter_by(table_id=test_table.id).first()
        assert updated_state is not None
        assert updated_state.current_sha256 == initial_hash

        # 3. Notification should NOT be sent for standard discovery failure
        assert run_res.notification_sent is False


# =============================================================================
# Test 10: Census of India SRS Bulletin URL Verification (Mocked)
# =============================================================================
def test_census_srsb_mocked_auto_detection() -> None:
    """Verify Census SRSB URL discovers publication and downloads PDF without specifying website type."""
    census_source = Source(
        id=5,
        source_name="Office of the Registrar General & Census Commissioner Data Source",
        source_url="https://censusindia.gov.in",
        publication_name="Sample Registration System (SRS) Bulletins",
        publication_type=PublicationType.AUTO,  # Automatic detection: NO manual type!
        access_method=AccessMethod.AUTO,
    )
    census_table = HBSTable(
        id=3,
        source_id=5,
        table_number="003",
        table_name="Birth and Death Indicators - SRS Bulletin",
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/SRSB",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
    )

    factory = ScraperFactory()
    scraper = factory.get_scraper(census_source, hbs_table=census_table)

    # ScraperFactory must return AutoScraper for AUTO
    assert isinstance(scraper, AutoScraper)

    # Mock Census NADA API discovery result
    mock_cand = {
        "title": "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I",
        "url": "https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf",
        "document_url": "https://censusindia.gov.in/nada/index.php/catalog/47150/download/51394/SRS_Bulletin_2024_Vol_59_No_1.pdf",
        "date": "2024-09-01",
    }
    mock_discovery = DiscoveryResult(
        status="SUCCESS",
        success=True,
        candidates=[mock_cand],
        selected_candidate=mock_cand,
        document_url=mock_cand["document_url"],
        discovery_method="API",
        remarks="Matched candidate 'SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I' via NADA catalog API.",
    )

    def mock_safe_request(url: str, **kwargs: Any) -> requests.Response:
        resp = requests.Response()
        resp.status_code = 200
        resp._content = SAMPLE_PDF_BYTES
        resp.headers["Content-Type"] = "application/pdf"
        resp.url = url
        return resp

    with patch("scrapers.auto_scraper.get_discovery_adapter") as mock_adapter_getter, \
         patch.object(scraper, "safe_request", side_effect=mock_safe_request):
        mock_adapter = Mock()
        mock_adapter.discover.return_value = mock_discovery
        mock_adapter_getter.return_value = mock_adapter

        raw_bytes = scraper.fetch()
        metadata = scraper.extract_metadata(raw_bytes)
        is_valid = scraper.validate(metadata)

        assert is_valid is True
        assert metadata.file_hash == SAMPLE_PDF_HASH
        assert metadata.publication_title == "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I"
        assert scraper.successful_acquisition_method == "API"
        assert "API" in scraper.diagnostic_reason


# =============================================================================
# Test 11: Census of India SRS Bulletin Live Source Verification
# =============================================================================
@pytest.mark.live
def test_census_srsb_live_source_verification() -> None:
    """Live network verification of Census of India SRS Bulletin URL without specifying website type.

    Distinguishes mocked unit tests from real live-portal acquisition.
    Validates:
    - Connecting to https://censusindia.gov.in/census.website/data/SRSB
    - Automatic SSL integration
    - Discovering SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN 2024 VOLUME 59-I
    - Downloading real PDF binary
    - Calculating genuine SHA-256
    """
    configure_ssl_environment()

    # Quick connectivity pre-check
    try:
        ping = requests.head("https://censusindia.gov.in", timeout=6, verify=False)
    except Exception as net_err:
        pytest.skip(f"Live network test skipped: censusindia.gov.in is unreachable from current environment ({net_err}).")

    census_source = Source(
        id=5,
        source_name="Office of the Registrar General & Census Commissioner Data Source",
        source_url="https://censusindia.gov.in",
        publication_name="Sample Registration System (SRS) Bulletins",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
    )
    census_table = HBSTable(
        id=3,
        source_id=5,
        table_number="003",
        table_name="Birth and Death Indicators - SRS Bulletin",
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/SRSB",
        publication_target="SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
    )

    scraper = AutoScraper(census_source, hbs_table=census_table, timeout_seconds=30)
    raw_bytes = scraper.fetch()
    metadata = scraper.extract_metadata(raw_bytes)

    # Report actual live verification results clearly
    assert scraper.validate(metadata) is True, f"Live acquisition failed: {metadata.remarks}"
    assert metadata.file_hash is not None and len(metadata.file_hash) == 64
    assert "SAMPLE REGISTRATION SYSTEM (SRS)-BULLETIN" in metadata.publication_title.upper()
    assert metadata.document_url is not None and metadata.document_url.endswith(".pdf")
    assert metadata.file_size is not None and metadata.file_size > 100000
    assert scraper.successful_acquisition_method in ("API", "BROWSER")

    print(
        f"\n[LIVE VERIFICATION SUCCESS] Acquired Census SRS Bulletin:"
        f"\n  Method: {scraper.successful_acquisition_method}"
        f"\n  Title: {metadata.publication_title}"
        f"\n  Document URL: {metadata.document_url}"
        f"\n  Size: {metadata.file_size:,} bytes"
        f"\n  SHA-256: {metadata.file_hash}"
        f"\n  Diagnostics: {scraper.diagnostic_reason}"
    )
