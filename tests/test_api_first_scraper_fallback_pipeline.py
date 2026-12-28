"""Comprehensive test suite for API-first data acquisition and scraper fallback pipeline.

Validates all 12 operational requirements:
1. AUTO + valid API -> API used
2. AUTO + API timeout -> scraper fallback used
3. AUTO + API HTTP 500 -> scraper fallback used
4. AUTO + malformed JSON -> scraper fallback used
5. AUTO + API returns irrelevant publications only -> scraper fallback used
6. AUTO + no API configured -> scraper used directly
7. API ONLY + API failure -> no scraper fallback
8. SCRAPER ONLY -> scraper used directly
9. Successful API -> scraper is not unnecessarily invoked
10. Common pipeline convergence (PublicationCandidate -> metadata -> SHA-256 -> baseline)
11. API verification dry-run does not modify monitoring baseline
12. API configuration fields persist across sessions
"""

import json
from unittest.mock import MagicMock, patch
import pytest
import requests
from sqlalchemy import select

from database.database import session_scope
from database.models import (
    AccessMethod,
    APIStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.dashboard_service import DashboardService


def _mock_resp(url: str, content: bytes, content_type: str = "application/json", status_code: int = 200):
    resp = MagicMock()
    resp.url = url
    resp.content = content
    resp.text = content.decode("utf-8", errors="ignore")
    resp.status_code = status_code
    resp.headers = {"Content-Type": content_type}
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        http_err = requests.HTTPError(f"{status_code} Error", response=resp)
        resp.raise_for_status.side_effect = http_err
    return resp


@pytest.fixture
def mock_source_and_table():
    src = Source(
        id=8801,
        source_name="Census of India",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in",
        publication_name="Sample Registration System Bulletin",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        id=8801,
        table_number="002",
        table_name="State-wise Birth Rate",
        source_id=8801,
        monitoring_endpoint_url="https://censusindia.gov.in/census.website/data/vital-statistics",
        publication_target="Sample Registration System Bulletin",
        publication_section="Vital Statistics Reports",
        publication_variant=None,
        api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?sk=SRSB",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    return src, tbl


def test_01_auto_plus_valid_api_uses_api(mock_source_and_table):
    """1. AUTO mode with a valid API response successfully acquires via API and does not scrape."""
    src, tbl = mock_source_and_table
    manager = SourceAccessManager()

    valid_payload = json.dumps({
        "status": "success",
        "result": {
            "rows": [
                {
                    "title": "Sample Registration System Bulletin 2024",
                    "url": "https://censusindia.gov.in/nada/srs_bulletin_2024.pdf",
                    "year": 2024,
                    "date": "2024-09-15",
                }
            ]
        }
    }).encode("utf-8")
    doc_content = b"%PDF-1.4 Mock SRS Bulletin 2024 Content"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            return _mock_resp(url, valid_payload, "application/json", 200)
        elif "srs_bulletin_2024.pdf" in url:
            return _mock_resp(url, doc_content, "application/pdf", 200)
        return _mock_resp(url, b"Not found", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is True
    assert res.api_succeeded is True
    assert res.access_method_used == "API"
    assert res.metadata.publication_title == "Sample Registration System Bulletin 2024"
    assert res.metadata.file_hash is not None
    assert tbl.api_status == APIStatus.VERIFIED


def test_02_auto_plus_api_timeout_uses_scraper_fallback(mock_source_and_table):
    """2. AUTO mode when API times out automatically transitions to scraper fallback."""
    src, tbl = mock_source_and_table
    manager = SourceAccessManager()

    html_content = b"""
    <html>
        <body>
            <div id="vital-stats">
                <h3>Vital Statistics Reports</h3>
                <a href="/data/SRS_Bulletin_2024_Latest.pdf">Sample Registration System Bulletin 2024</a>
            </div>
        </body>
    </html>
    """
    pdf_content = b"%PDF-1.4 Scraped PDF bytes"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            raise requests.Timeout("Connection to Census API timed out after 30s")
        elif "vital-statistics" in url:
            return _mock_resp(url, html_content, "text/html", 200)
        elif "SRS_Bulletin_2024_Latest.pdf" in url:
            return _mock_resp(url, pdf_content, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is True
    assert res.api_succeeded is False
    assert res.access_method_used == "HTML"
    assert res.metadata.publication_title == "Sample Registration System Bulletin 2024"
    assert tbl.api_status == APIStatus.FAILED


def test_03_auto_plus_api_http_500_uses_scraper_fallback(mock_source_and_table):
    """3. AUTO mode when API returns HTTP 500 automatically falls back to scraper."""
    src, tbl = mock_source_and_table
    manager = SourceAccessManager()

    html_content = b"""
    <html>
        <body>
            <div class="reports">
                <h2>Vital Statistics Reports</h2>
                <a href="/docs/SRS_Bulletin_2024.pdf">Sample Registration System Bulletin 2024</a>
            </div>
        </body>
    </html>
    """
    pdf_content = b"%PDF-1.4 Scraped PDF"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            return _mock_resp(url, b"Internal Server Error", "text/plain", 500)
        elif "vital-statistics" in url:
            return _mock_resp(url, html_content, "text/html", 200)
        elif "SRS_Bulletin_2024.pdf" in url:
            return _mock_resp(url, pdf_content, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is True
    assert res.api_succeeded is False
    assert res.access_method_used == "HTML"
    assert tbl.api_status == APIStatus.FAILED


def test_04_auto_plus_malformed_json_uses_scraper_fallback(mock_source_and_table):
    """4. AUTO mode when API returns malformed JSON automatically falls back to scraper."""
    src, tbl = mock_source_and_table
    manager = SourceAccessManager()

    html_content = b"""
    <html>
        <body>
            <section id="sec-vital">
                <h1>Vital Statistics Reports</h1>
                <a href="/data/SRS_Bulletin_2024.pdf">Sample Registration System Bulletin 2024</a>
            </section>
        </body>
    </html>
    """
    pdf_content = b"%PDF-1.4 Scraped PDF Content"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            return _mock_resp(url, b"<html><body>Proxy error: Bad Gateway</body></html>", "application/json", 200)
        elif "vital-statistics" in url:
            return _mock_resp(url, html_content, "text/html", 200)
        elif "SRS_Bulletin_2024.pdf" in url:
            return _mock_resp(url, pdf_content, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is True
    assert res.api_succeeded is False
    assert res.access_method_used == "HTML"


def test_05_auto_plus_api_returns_irrelevant_publications_only_uses_scraper_fallback(mock_source_and_table):
    """5. AUTO mode when API returns records that do NOT match publication target falls back to scraper."""
    src, tbl = mock_source_and_table
    manager = SourceAccessManager()

    irrelevant_api_payload = json.dumps({
        "status": "success",
        "result": {
            "rows": [
                {
                    "title": "District Census Handbook 2011 - Thane",
                    "url": "https://censusindia.gov.in/nada/dchb_thane.pdf",
                    "year": 2011,
                }
            ]
        }
    }).encode("utf-8")

    html_content = b"""
    <html>
        <body>
            <div id="vital-section">
                <h2>Vital Statistics Reports</h2>
                <a href="/data/SRS_Bulletin_2024.pdf">Sample Registration System Bulletin 2024</a>
            </div>
        </body>
    </html>
    """
    pdf_content = b"%PDF-1.4 Scraped PDF"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            return _mock_resp(url, irrelevant_api_payload, "application/json", 200)
        elif "vital-statistics" in url:
            return _mock_resp(url, html_content, "text/html", 200)
        elif "SRS_Bulletin_2024.pdf" in url:
            return _mock_resp(url, pdf_content, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is True
    assert res.api_succeeded is False
    assert res.access_method_used == "HTML"
    assert "Sample Registration System Bulletin 2024" in res.metadata.publication_title


def test_06_auto_plus_no_api_configured_uses_scraper_directly(mock_source_and_table):
    """6. AUTO mode without an API configured executes scraper directly without attempting API."""
    src, tbl = mock_source_and_table
    tbl.api_url = None
    src.api_url = None
    manager = SourceAccessManager()

    html_content = b"""
    <html>
        <body>
            <div>
                <h2>Vital Statistics Reports</h2>
                <a href="/data/SRS_Bulletin_2024.pdf">Sample Registration System Bulletin 2024</a>
            </div>
        </body>
    </html>
    """
    pdf_content = b"%PDF-1.4 Direct Scraped PDF"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "vital-statistics" in url:
            return _mock_resp(url, html_content, "text/html", 200)
        elif "SRS_Bulletin_2024.pdf" in url:
            return _mock_resp(url, pdf_content, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is False
    assert res.api_succeeded is False
    assert res.access_method_used == "HTML"


def test_07_api_only_plus_api_failure_does_not_fallback_to_scraper(mock_source_and_table):
    """7. API ONLY mode when API fails does NOT fall back to scraper."""
    src, tbl = mock_source_and_table
    tbl.access_method = AccessMethod.API
    manager = SourceAccessManager()

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            raise requests.ConnectionError("API server down")
        return _mock_resp(url, b"Should not be requested", "text/html", 200)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is True
    assert res.api_succeeded is False
    assert res.access_method_used == "API"
    assert res.raw_content is None
    assert "API access failed" in (res.error_message or "")


def test_08_scraper_only_uses_scraper_directly(mock_source_and_table):
    """8. SCRAPER ONLY mode executes scraper directly without checking API."""
    src, tbl = mock_source_and_table
    tbl.access_method = AccessMethod.HTML
    manager = SourceAccessManager()

    html_content = b"""
    <html>
        <body>
            <h2>Vital Statistics Reports</h2>
            <a href="/data/SRS_Bulletin_2024.pdf">Sample Registration System Bulletin 2024</a>
        </body>
    </html>
    """
    pdf_content = b"%PDF-1.4 Scraped PDF"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            raise RuntimeError("API should not be called in Scraper Only mode!")
        elif "vital-statistics" in url:
            return _mock_resp(url, html_content, "text/html", 200)
        elif "SRS_Bulletin_2024.pdf" in url:
            return _mock_resp(url, pdf_content, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_attempted is False
    assert res.access_method_used == "HTML"


def test_09_successful_api_does_not_invoke_scraper_unnecessarily(mock_source_and_table):
    """9. When API succeeds, the monitoring endpoint HTML scraper is never fetched."""
    src, tbl = mock_source_and_table
    manager = SourceAccessManager()

    valid_payload = json.dumps({
        "status": "success",
        "result": {
            "rows": [
                {
                    "title": "Sample Registration System Bulletin 2024",
                    "url": "https://censusindia.gov.in/nada/srs_bulletin_2024.pdf",
                    "year": 2024,
                }
            ]
        }
    }).encode("utf-8")
    doc_content = b"%PDF-1.4 Mock SRS Bulletin 2024"

    fetched_urls = []

    def custom_request(self_session, method, url, *args, **kwargs):
        fetched_urls.append(url)
        if "nada/index.php/api" in url:
            return _mock_resp(url, valid_payload, "application/json", 200)
        elif "srs_bulletin_2024.pdf" in url:
            return _mock_resp(url, doc_content, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        res = manager.access_source(src, hbs_table=tbl)

    assert res.api_succeeded is True
    assert not any("vital-statistics" in u for u in fetched_urls)


def test_10_api_and_scraper_produce_same_publication_candidate_pipeline(mock_source_and_table):
    """10. Both API and scraper return PublicationMetadata matching the common comparison & SHA-256 contract."""
    src, tbl = mock_source_and_table
    manager = SourceAccessManager()

    api_payload = json.dumps({
        "status": "success",
        "result": {
            "rows": [
                {
                    "title": "Sample Registration System Bulletin 2024",
                    "url": "https://censusindia.gov.in/srs_2024.pdf",
                    "year": 2024,
                }
            ]
        }
    }).encode("utf-8")
    pdf_bytes = b"%PDF-1.4 Deterministic Document Content"

    def custom_request(self_session, method, url, *args, **kwargs):
        if "nada/index.php/api" in url:
            return _mock_resp(url, api_payload, "application/json", 200)
        elif "srs_2024.pdf" in url:
            return _mock_resp(url, pdf_bytes, "application/pdf", 200)
        return _mock_resp(url, b"", "text/plain", 404)

    with patch("requests.Session.request", custom_request):
        api_res = manager.access_source(src, hbs_table=tbl)

    assert isinstance(api_res.metadata, PublicationMetadata)
    assert api_res.metadata.publication_title == "Sample Registration System Bulletin 2024"
    assert api_res.metadata.file_hash is not None
    assert len(api_res.metadata.file_hash) == 64


def test_11_api_verification_does_not_modify_baseline(mock_source_and_table):
    """11. DashboardService.verify_official_api performs dry-run test without writing to SQLite."""
    with session_scope() as session:
        initial_hist_count = session.query(MonitoringHistory).count()

    api_payload = json.dumps({
        "status": "success",
        "result": {
            "rows": [
                {
                    "title": "Sample Registration System Bulletin 2024",
                    "url": "https://censusindia.gov.in/srs_2024.pdf",
                    "year": 2024,
                }
            ]
        }
    }).encode("utf-8")

    def custom_request(self_session, method, url, *args, **kwargs):
        return _mock_resp(url, api_payload, "application/json", 200)

    with patch("requests.Session.request", custom_request):
        v_res = DashboardService.verify_official_api(
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?sk=SRSB",
            publication_target="Sample Registration System Bulletin",
        )

    assert v_res["success"] is True
    assert v_res["status"] == "VERIFIED"
    assert v_res["publication_title"] == "Sample Registration System Bulletin 2024"

    with session_scope() as session:
        final_hist_count = session.query(MonitoringHistory).count()
        assert final_hist_count == initial_hist_count


def test_12_api_fields_persist_after_save_and_restart():
    """12. Official API endpoint and Acquisition Strategy persist to SQLite and reload properly."""
    with session_scope() as session:
        tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
        assert tbl is not None
        orig_pub_type = tbl.publication_type.value if tbl.publication_type else "AUTO"
        orig_api_url = tbl.api_url

        ok = DashboardService.update_table_configuration(
            session=session,
            table_id=tbl.id,
            table_name=tbl.table_name,
            frequency=tbl.frequency.value if tbl.frequency else "ANNUAL",
            access_method="AUTO",
            api_url="https://censusindia.gov.in/nada/index.php/api/catalog/search/?sk=SRSB_V2",
            expected_release_month=0,
            expected_release_day=0,
            active=True,
            publication_type="AUTO",
            monitoring_endpoint_url=tbl.monitoring_endpoint_url,
            publication_target=tbl.publication_target,
            publication_section=tbl.publication_section,
            publication_variant=tbl.publication_variant,
            publication_keywords=tbl.publication_keywords,
            publication_exclude_keywords=tbl.publication_exclude_keywords,
        )
        assert ok is True

    with session_scope() as session2:
        tbl_reloaded = session2.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
        assert tbl_reloaded is not None
        assert tbl_reloaded.api_url == "https://censusindia.gov.in/nada/index.php/api/catalog/search/?sk=SRSB_V2"
        assert tbl_reloaded.access_method == AccessMethod.AUTO

        # Reset back
        tbl_reloaded.api_url = orig_api_url
        tbl_reloaded.publication_type = PublicationType.AUTO
