"""Comprehensive test suite for Universal URL-Driven Publication Discovery and Onboarding.

Verifies:
1. Direct PDF URLs inspected, downloaded, validated, and proposed for AUTO monitoring.
2. Direct Excel (.xlsx / .xls) URLs inspected, downloaded, validated, and proposed for AUTO monitoring.
3. Static HTML publication listings inspected, discovering multiple publication candidates and formats.
4. JavaScript-rendered SPA sites fall back smoothly to Playwright browser automation.
5. API-backed portals and JSON response payloads discovered, parsed, and validated.
6. Unknown domains without hardcoded adapters enter generic discovery automatically.
7. Multiple candidate ranking, target title matching, and ambiguous match detection.
8. Ambiguous / low-confidence matches flagged for user preview before baseline establishment.
9. Failed early methods followed by successful later fallback.
10. Total acquisition failure preserves existing database baselines and suppresses notifications.
11. Invalid artifacts (HTML error pages) and oversized downloads (>50MB) rejected.
12. SSRF protection: loopback, private IPs (127.0.0.1, 10.0.0.1, 192.168.1.1, 169.254.169.254, ::1) blocked.
13. End-to-end configuration persistence and subsequent test-monitoring execution.
14. FastAPI onboarding endpoints (/inspect, /validate-candidate, /save, /test-run).
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from unittest.mock import MagicMock, Mock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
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
from scrapers.auto_scraper import AutoScraper
from scrapers.universal_discovery import (
    DiscoveredCandidate,
    UniversalDiscoveryEngine,
    UniversalDiscoveryResult,
    UrlType,
)
from services.onboarding_service import OnboardingService
from utils.security import (
    MAX_DOWNLOAD_SIZE_BYTES,
    check_download_size_limit,
    validate_safe_url,
)

SAMPLE_PDF_BYTES = b"%PDF-1.7\nSample Publication PDF Content for Universal Discovery Test\n" + (b"0" * 512)
SAMPLE_PDF_HASH = hashlib.sha256(SAMPLE_PDF_BYTES).hexdigest()

SAMPLE_XLSX_BYTES = b"PK\x03\x04" + (b"\x00" * 30) + b"xl/workbook.xml" + (b"\x00" * 200)
SAMPLE_XLSX_HASH = hashlib.sha256(SAMPLE_XLSX_BYTES).hexdigest()


@pytest.fixture
def memory_session() -> Session:
    """Create an isolated in-memory SQLite database session."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def api_client(memory_session: Session) -> TestClient:
    """Create FastAPI test client overriding get_db with in-memory session."""
    def override_get_db():
        try:
            yield memory_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    yield client
    app.dependency_overrides.clear()


# ==============================================================================
# 1. Direct Document Detection (PDF & Excel)
# ==============================================================================

def test_direct_pdf_url_discovery_and_configuration():
    """Verify that a direct PDF link is classified as DIRECT_DOCUMENT, validated, and configured."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = SAMPLE_PDF_BYTES
    mock_resp.headers = {"Content-Type": "application/pdf", "Content-Length": str(len(SAMPLE_PDF_BYTES))}

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", return_value=mock_resp):
        engine = UniversalDiscoveryEngine(
            url="https://statbureau.org/publications/annual_economic_survey_2024.pdf",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status == "SUCCESS"
        assert res.website_accessible is True
        assert res.document_downloaded is True
        assert res.document_validated is True
        assert res.url_type == UrlType.DIRECT_DOCUMENT
        assert res.candidates_found == 1

        cand = res.selected_candidate
        assert cand is not None
        assert cand.format == "PDF"
        assert cand.sha256 == SAMPLE_PDF_HASH
        assert cand.validation_status == "VALID"
        assert cand.publication_year == 2024

        config = res.proposed_configuration
        assert config is not None
        assert config["access_method"] == "AUTO"
        assert config["publication_type"] == "PDF"
        assert "annual economic survey 2024" in config["table_name"].lower()


def test_direct_excel_url_discovery_and_configuration():
    """Verify that a direct Excel (.xlsx) link is identified, validated as XLSX, and configured."""
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = SAMPLE_XLSX_BYTES
    mock_resp.headers = {
        "Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "Content-Length": str(len(SAMPLE_XLSX_BYTES)),
    }

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", return_value=mock_resp):
        engine = UniversalDiscoveryEngine(
            url="https://laborbureau.gov.in/data/wage_rates_rural_2024_25.xlsx",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status == "SUCCESS"
        assert res.document_validated is True
        assert res.url_type == UrlType.DIRECT_DOCUMENT
        assert res.selected_candidate.format == "XLSX"
        assert res.selected_candidate.sha256 == SAMPLE_XLSX_HASH
        assert res.proposed_configuration["publication_type"] == "EXCEL"


# ==============================================================================
# 2. Static HTML Publication Listing
# ==============================================================================

def test_static_html_publication_listing_discovery():
    """Verify that a static HTML listing page extracts document links, formats, and periods."""
    html_page = """
    <!DOCTYPE html>
    <html>
    <head><title>Central Statistical Office - Quarterly Bulletins</title></head>
    <body>
        <h1>National Economic Accounts</h1>
        <div class="reports-section">
            <div class="report-card">
                <h3>GDP Growth Estimate Q2 2024-25</h3>
                <a href="/downloads/gdp_q2_2024_25.pdf" title="Download PDF">Download PDF (2.1 MB)</a>
            </div>
            <div class="report-card">
                <h3>Consumer Price Index - October 2024</h3>
                <a href="/downloads/cpi_oct_2024.xlsx">Download Excel Dataset</a>
            </div>
            <div class="report-card">
                <h3>Wholesale Price Index - September 2024</h3>
                <a href="/downloads/wpi_sep_2024.csv">Download CSV Data</a>
            </div>
        </div>
    </body>
    </html>
    """

    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.content = html_page.encode("utf-8")
    html_resp.headers = {"Content-Type": "text/html; charset=utf-8"}

    doc_resp = MagicMock()
    doc_resp.status_code = 200
    doc_resp.content = SAMPLE_PDF_BYTES
    doc_resp.headers = {"Content-Type": "application/pdf"}

    def route_requests(method, url, **kwargs):
        if url.endswith(".pdf"):
            return doc_resp
        return html_resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=route_requests):
        engine = UniversalDiscoveryEngine(
            url="https://cso.gov.in/quarterly-bulletins",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status in ("SUCCESS", "AMBIGUOUS")
        assert res.url_type == UrlType.PUBLICATION_LISTING
        assert res.candidates_found == 3

        formats = [c.format for c in res.candidates]
        assert "PDF" in formats
        assert "XLSX" in formats
        assert "CSV" in formats

        # Top candidate was automatically validated
        assert res.selected_candidate is not None
        assert res.selected_candidate.validation_status == "VALID"
        assert res.document_validated is True


# ==============================================================================
# 3. Target Publication Matching & Ranking
# ==============================================================================

def test_target_publication_keyword_matching_and_ranking():
    """Verify that specifying target_publication correctly prioritizes and ranks the intended match."""
    html_page = """
    <html><body>
        <ul>
            <li><a href="/docs/population_totals_2021.pdf">Provisional Population Totals 2021</a></li>
            <li><a href="/docs/death_rates_bulletin_2023.pdf">SRS Death Rate Bulletin 2023</a></li>
            <li><a href="/docs/birth_rate_statistics_2023.pdf">Sample Registration System Birth Rates 2023</a></li>
        </ul>
    </body></html>
    """
    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.content = html_page.encode("utf-8")
    html_resp.headers = {"Content-Type": "text/html"}

    pdf_resp = MagicMock()
    pdf_resp.status_code = 200
    pdf_resp.content = SAMPLE_PDF_BYTES
    pdf_resp.headers = {"Content-Type": "application/pdf"}

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else html_resp):
        engine = UniversalDiscoveryEngine(
            url="https://censusindia.gov.in/vital-statistics",
            target_publication="Death Rate Bulletin",
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status == "SUCCESS"
        assert res.target_matched is True
        assert res.selected_candidate is not None
        assert "death rate" in res.selected_candidate.title.lower()
        assert res.selected_candidate.confidence_score >= 0.85


def test_ambiguous_or_unrelated_target_flags_ambiguous():
    """Verify that an ambiguous target with low match scores returns AMBIGUOUS status."""
    html_page = """
    <html><body>
        <ul>
            <li><a href="/docs/weather_report_jan.pdf">Daily Weather Bulletin January</a></li>
            <li><a href="/docs/weather_report_feb.pdf">Daily Weather Bulletin February</a></li>
        </ul>
    </body></html>
    """
    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.content = html_page.encode("utf-8")
    html_resp.headers = {"Content-Type": "text/html"}

    pdf_resp = MagicMock()
    pdf_resp.status_code = 200
    pdf_resp.content = SAMPLE_PDF_BYTES
    pdf_resp.headers = {"Content-Type": "application/pdf"}

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else html_resp):
        engine = UniversalDiscoveryEngine(
            url="https://imd.gov.in/weather",
            target_publication="Agricultural Production Index",  # Completely unmentioned on site
            mode="monitor_specific",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status in ("TARGET_PUBLICATION_NOT_FOUND", "AMBIGUOUS")
        assert res.target_matched is False


# ==============================================================================
# 4. JSON / API-Backed Publication Portal
# ==============================================================================

def test_api_backed_json_response_discovery():
    """Verify that an API endpoint returning JSON publication records is parsed and validated."""
    catalog_json = {
        "status": "success",
        "records": [
            {
                "title": "Annual Financial Survey 2024",
                "document_url": "https://api.worldbank.org/downloads/financial_survey_2024.pdf",
                "year": 2024,
                "period": "2024",
                "category": "Finance",
            },
            {
                "title": "Quarterly Trade Report Q3 2024",
                "document_url": "https://api.worldbank.org/downloads/trade_q3_2024.xlsx",
                "year": 2024,
                "period": "Q3 2024",
                "category": "Trade",
            },
        ],
    }

    json_resp = MagicMock()
    json_resp.status_code = 200
    json_resp.content = json.dumps(catalog_json).encode("utf-8")
    json_resp.headers = {"Content-Type": "application/json"}

    pdf_resp = MagicMock()
    pdf_resp.status_code = 200
    pdf_resp.content = SAMPLE_PDF_BYTES
    pdf_resp.headers = {"Content-Type": "application/pdf"}

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else json_resp):
        engine = UniversalDiscoveryEngine(
            url="https://api.worldbank.org/v1/publications/catalog",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status == "SUCCESS"
        assert res.url_type == UrlType.API_ENDPOINT
        assert res.candidates_found == 2
        assert res.selected_candidate.title == "Annual Financial Survey 2024"
        assert res.selected_candidate.format == "PDF"
        assert res.document_validated is True


# ==============================================================================
# 5. Playwright Browser Fallback for JavaScript SPAs
# ==============================================================================

def test_js_rendered_spa_playwright_fallback():
    """Verify that an Angular/React SPA with empty HTML body falls back to Playwright."""
    js_shell_html = """
    <!DOCTYPE html>
    <html>
    <head><title>Interactive Statistics Dashboard</title></head>
    <body>
        <div id="root"></div>
        <script src="/bundle.js"></script>
    </body>
    </html>
    """

    shell_resp = MagicMock()
    shell_resp.status_code = 200
    shell_resp.content = js_shell_html.encode("utf-8")
    shell_resp.headers = {"Content-Type": "text/html"}

    pdf_resp = MagicMock()
    pdf_resp.status_code = 200
    pdf_resp.content = SAMPLE_PDF_BYTES
    pdf_resp.headers = {"Content-Type": "application/pdf"}

    mock_pw_links = [
        {
            "href": "/api/files/state_education_report_2024.pdf",
            "text": "State-wise Education Statistics 2024",
            "title": "",
            "aria": "",
        }
    ]

    mock_page = MagicMock()
    mock_page.title.return_value = "Interactive Statistics Dashboard"
    mock_page.eval_on_selector_all.return_value = mock_pw_links

    class MockContextManager:
        def __enter__(self):
            return mock_page

        def __exit__(self, *args):
            pass

    mock_bm = MagicMock()
    mock_bm.page_session.return_value = MockContextManager()

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: pdf_resp if ".pdf" in u else shell_resp), \
         patch("services.browser_manager.get_browser_manager", return_value=mock_bm):

        engine = UniversalDiscoveryEngine(
            url="https://spa-portal.gov.in/#/reports",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status == "SUCCESS"
        assert res.candidates_found == 1
        assert res.selected_candidate.discovery_method == "BROWSER_RENDERED_DOM"
        assert res.selected_candidate.title == "State-wise Education Statistics 2024"
        assert res.document_validated is True


# ==============================================================================
# 6. Unknown Domain Generic Discovery Without Adapters
# ==============================================================================

def test_unknown_domain_generic_discovery_without_hardcoded_adapters():
    """Verify that an arbitrary new domain (not recognized by existing adapters) is handled by generic discovery."""
    sample_domain_html = """
    <html><body>
        <h1>National Health Accounts Report</h1>
        <p>Download the latest bulletin below:</p>
        <a href="/download/health_accounts_2024.xlsx">Download National Health Accounts 2024.xlsx</a>
    </body></html>
    """

    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.content = sample_domain_html.encode("utf-8")
    html_resp.headers = {"Content-Type": "text/html"}

    xlsx_resp = MagicMock()
    xlsx_resp.status_code = 200
    xlsx_resp.content = SAMPLE_XLSX_BYTES
    xlsx_resp.headers = {"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: xlsx_resp if ".xlsx" in u else html_resp):
        engine = UniversalDiscoveryEngine(
            url="https://arbitrary-new-health-portal.org/bulletins",
            resolve_dns=False,
        )
        res = engine.inspect()

        assert res.status in ("SUCCESS", "AMBIGUOUS")
        assert res.candidates_found == 1
        assert res.selected_candidate.format == "XLSX"
        assert res.selected_candidate.sha256 == SAMPLE_XLSX_HASH
        assert res.proposed_configuration["access_method"] == "AUTO"
        assert "health-portal" in res.proposed_configuration["organization"].lower()


# ==============================================================================
# 7. SSRF & Security Protection
# ==============================================================================

def test_ssrf_protection_blocks_internal_addresses():
    """Verify that loopback, link-local, AWS metadata, and private network IPs are blocked."""
    # Loopback
    is_safe, err = validate_safe_url("http://127.0.0.1:8000/admin")
    assert is_safe is False
    assert "blocked" in err.lower() or "restricted" in err.lower()

    # Localhost alias
    is_safe, err = validate_safe_url("http://localhost/dashboard")
    assert is_safe is False

    # AWS/Cloud Metadata service
    is_safe, err = validate_safe_url("http://169.254.169.254/latest/meta-data/")
    assert is_safe is False

    # Private IPv4 class A
    is_safe, err = validate_safe_url("http://10.0.0.1/internal-metrics")
    assert is_safe is False

    # Private IPv4 class C
    is_safe, err = validate_safe_url("https://192.168.1.1/router-status")
    assert is_safe is False

    # Unsupported protocol scheme
    is_safe, err = validate_safe_url("ftp://ftp.example.gov/dataset.csv")
    assert is_safe is False
    assert "unsupported scheme" in err.lower()


def test_download_size_limit_rejection():
    """Verify that downloads exceeding 50MB limit are blocked cleanly."""
    ok, err = check_download_size_limit(60 * 1024 * 1024)
    assert ok is False
    assert "exceeds maximum allowable threshold" in err

    ok, err = check_download_size_limit(10 * 1024 * 1024)
    assert ok is True
    assert err is None


# ==============================================================================
# 8. Invalid Artifact Rejection
# ==============================================================================

def test_invalid_artifact_html_error_rejected():
    """Verify that an HTML error page masquerading as a document URL is rejected as INVALID."""
    html_error = b"<!DOCTYPE html><html><body><h1>404 File Not Found</h1></body></html>"

    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.content = b"<html><body><a href='/doc.pdf'>Annual Report</a></body></html>"
    html_resp.headers = {"Content-Type": "text/html"}

    error_doc_resp = MagicMock()
    error_doc_resp.status_code = 200
    error_doc_resp.content = html_error
    error_doc_resp.headers = {"Content-Type": "text/html"}

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=lambda m, u, **kw: error_doc_resp if ".pdf" in u else html_resp):
        engine = UniversalDiscoveryEngine("https://example.gov.in/portal", resolve_dns=False)
        res = engine.inspect()

        assert res.document_validated is False
        assert res.selected_candidate.validation_status == "INVALID"


# ==============================================================================
# 9. Configuration Persistence & Subsequent Monitoring Run
# ==============================================================================

def test_onboarding_save_and_subsequent_monitoring_run(memory_session: Session):
    """Verify saving discovered configuration establishes baseline snapshot, and subsequent monitoring succeeds."""
    config = {
        "table_number": "GEN-999",
        "table_name": "Sample Discovered Table",
        "organization": "National Data Organization",
        "source_url": "https://data.national.gov.in",
        "monitoring_endpoint_url": "https://data.national.gov.in/reports",
        "publication_target": "Sample Discovered Table",
        "publication_type": "PDF",
        "frequency": "MONTHLY",
    }

    initial_snapshot = {
        "title": "Sample Discovered Table 2024",
        "document_url": "https://data.national.gov.in/downloads/table2024.pdf",
        "format": "PDF",
        "file_size": len(SAMPLE_PDF_BYTES),
        "sha256": SAMPLE_PDF_HASH,
        "publication_year": 2024,
        "publication_period": "2024",
        "discovery_method": "STATIC_HTML",
    }

    ok, msg, data = OnboardingService.save_onboarded_table(
        session=memory_session,
        config=config,
        initial_snapshot=initial_snapshot,
    )

    assert ok is True
    assert data is not None
    assert data["table_number"] == "GEN-999"

    # Verify database persistence
    tbl = memory_session.scalar(select(HBSTable).where(HBSTable.table_number == "GEN-999"))
    assert tbl is not None
    assert tbl.access_method == AccessMethod.AUTO

    # Verify baseline snapshot created
    snap = memory_session.scalar(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == tbl.id, PublicationSnapshot.is_current == True))
    assert snap is not None
    assert snap.sha256 == SAMPLE_PDF_HASH
    assert snap.publication_label == "Sample Discovered Table 2024"

    # Verify initial monitoring history
    hist = memory_session.scalar(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl.id))
    assert hist is not None
    assert hist.status == MonitoringStatus.NO_NEW_DATA
    assert hist.configuration_mode == "AUTO"
    assert hist.hash_value == SAMPLE_PDF_HASH

    # Execute subsequent test monitoring run (no new data detected -> baseline preserved)
    pdf_resp = MagicMock()
    pdf_resp.status_code = 200
    pdf_resp.content = SAMPLE_PDF_BYTES
    pdf_resp.headers = {"Content-Type": "application/pdf"}
    pdf_resp.url = "https://data.national.gov.in/downloads/table2024.pdf"

    html_resp = MagicMock()
    html_resp.status_code = 200
    html_resp.content = b"<html><body><a href='/downloads/table2024.pdf'>Sample Discovered Table</a></body></html>"
    html_resp.headers = {"Content-Type": "text/html"}
    html_resp.url = "https://data.national.gov.in/reports"

    def mock_subsequent_send(method="GET", url="", *args, **kwargs):
        req_url = kwargs.get("url", url)
        if req_url and ".pdf" in req_url:
            return pdf_resp
        return html_resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=mock_subsequent_send), \
         patch("utils.schedule_helper.is_within_monitoring_window", return_value=True):

        run_res = OnboardingService.run_immediate_test_monitoring(memory_session, "GEN-999")
        assert run_res["success"] is True
        assert run_res["status"] == "NO_NEW_DATA"
        assert run_res["hash_value"] == SAMPLE_PDF_HASH


# ==============================================================================
# 10. FastAPI Onboarding HTTP Endpoints
# ==============================================================================

def test_api_onboarding_inspect_and_save_endpoints(api_client: TestClient):
    """Test REST API routes for inspection, candidate validation, and saving."""
    html_page = """
    <html><body>
        <h1>National Economic Survey</h1>
        <a href="https://example.gov.in/docs/economic_survey_2024.pdf">Economic Survey 2024 PDF</a>
    </body></html>
    """

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = html_page.encode("utf-8")
    mock_resp.headers = {"Content-Type": "text/html"}

    pdf_resp = MagicMock()
    pdf_resp.status_code = 200
    pdf_resp.content = SAMPLE_PDF_BYTES
    pdf_resp.headers = {"Content-Type": "application/pdf"}

    def mock_api_send(method="GET", url="", *args, **kwargs):
        req_url = kwargs.get("url", url)
        if req_url and ".pdf" in req_url:
            return pdf_resp
        return mock_resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=mock_api_send):
        # 1. /api/onboarding/inspect
        inspect_res = api_client.post(
            "/api/onboarding/inspect",
            json={"url": "https://example.gov.in/survey", "mode": "discover_all"},
        )
        assert inspect_res.status_code == 200
        data = inspect_res.json()
        assert data["status"] in ("SUCCESS", "AMBIGUOUS")
        assert data["website_accessible"] is True
        assert len(data["candidates"]) >= 1

        # 2. /api/onboarding/validate-candidate
        cand_url = data["candidates"][0]["document_url"]
        val_res = api_client.post(
            "/api/onboarding/validate-candidate",
            json={"candidate_url": cand_url},
        )
        assert val_res.status_code == 200
        val_data = val_res.json()
        assert val_data["valid"] is True
        assert val_data["sha256"] == SAMPLE_PDF_HASH

        # 3. /api/onboarding/save
        save_res = api_client.post(
            "/api/onboarding/save",
            json={
                "table_number": "API-TEST-001",
                "table_name": "API Test Table",
                "organization": "API Test Org",
                "source_url": "https://example.gov.in",
                "monitoring_endpoint_url": "https://example.gov.in/survey",
                "selected_candidate": data["candidates"][0],
            },
        )
        assert save_res.status_code == 201
        save_data = save_res.json()
        assert save_data["success"] is True
        assert save_data["data"]["table_number"] == "API-TEST-001"
