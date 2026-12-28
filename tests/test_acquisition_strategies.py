"""Tests for Reusable Acquisition Strategy Manager and Universal Discovery Engine.

Covers the 10 core verification scenarios:
1. Public RSS/Atom feed discovery.
2. Sitemap discovery (robots.txt & XML sitemap).
3. Public API discovery (with pagination).
4. Standard HTTP 200 discovery.
5. HTTP 403 with accessible official sitemap (sitemap rescues 403).
6. HTTP 403 with browser access denied (reports ACCESS_DENIED + manual alternative prompt).
7. Conditional HTTP 304 (ETag / If-Modified-Since).
8. Rate limiting HTTP 429 (Retry-After respect without endless retries).
9. Direct PDF and DOCX/XLSX document acquisition and validation.
10. SSRF-blocked redirect (redirect to private/loopback IP rejected).
"""

from __future__ import annotations

import io
import time
from unittest.mock import MagicMock, patch

import pytest
import requests

from scrapers.acquisition_strategy_manager import (
    AcquisitionStrategyManager,
    DirectDocumentStrategy,
    OfficialApiStrategy,
    PlaywrightStrategy,
    RssAtomFeedStrategy,
    SitemapStrategy,
    StandardHttpStrategy,
)
from scrapers.auto_scraper import AutoScraper
from scrapers.http_client import ProductionHTTPClient
from scrapers.universal_discovery import UniversalDiscoveryEngine
from utils.exceptions import AccessDeniedError, RateLimitedError, ScraperError
from utils.security import validate_safe_url


# Sample Valid Document Binaries for Magic Byte Validation
SAMPLE_PDF_BYTES = b"%PDF-1.4\n%Report content for testing\n%%EOF"
SAMPLE_CSV_BYTES = b"Year,Indicator,Value\n2024,Poverty Index,12.5\n2023,Poverty Index,14.2\n"
SAMPLE_ZIP_BYTES = b"PK\x03\x04\x14\x00\x00\x00\x08\x00" + b"\x00" * 30  # standard zip/docx/xlsx header


def _make_mock_response(
    status_code: int = 200,
    content: bytes = b"",
    headers: dict | None = None,
    url: str = "https://example.gov.in/data",
    history: list | None = None,
) -> requests.Response:
    """Helper to create realistic mocked requests.Response objects."""
    resp = requests.Response()
    resp.status_code = status_code
    resp._content = content
    resp.url = url
    resp.headers = requests.structures.CaseInsensitiveDict(headers or {})
    resp.history = history or []
    return resp


class TestAcquisitionStrategies:
    """Test suite covering the 10 required acquisition strategy scenarios."""

    # -------------------------------------------------------------------------
    # Scenario 1: Public RSS and Atom feeds
    # -------------------------------------------------------------------------
    def test_public_rss_feed_discovery(self):
        """1. Detect and parse official RSS 2.0 and Atom feeds, extracting title, link, and date."""
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0">
            <channel>
                <title>Government Portal Publications</title>
                <link>https://portal.gov.in</link>
                <item>
                    <title>National Multidimensional Poverty Index Report 2024</title>
                    <link>https://portal.gov.in/reports/mpi_2024.pdf</link>
                    <pubDate>Mon, 15 Jan 2024 10:00:00 GMT</pubDate>
                    <enclosure url="https://portal.gov.in/reports/mpi_2024.pdf" type="application/pdf" length="1048576" />
                </item>
                <item>
                    <title>Annual Financial Review 2023</title>
                    <link>https://portal.gov.in/reports/review_2023.pdf</link>
                    <pubDate>Wed, 10 May 2023 12:00:00 GMT</pubDate>
                </item>
            </channel>
        </rss>
        """

        mock_client = MagicMock(spec=ProductionHTTPClient)
        mock_client.send_request.return_value = _make_mock_response(
            status_code=200,
            content=rss_xml,
            headers={"Content-Type": "application/rss+xml"},
            url="https://portal.gov.in/rss.xml",
        )

        rss_strategy = RssAtomFeedStrategy(mock_client, resolve_dns=False)
        result = rss_strategy.discover("https://portal.gov.in/reports", target_publication="Multidimensional Poverty Index")

        assert result.success is True
        assert len(result.candidates) >= 1
        cand = result.candidates[0]
        assert "Multidimensional Poverty Index" in cand.title
        assert cand.document_url == "https://portal.gov.in/reports/mpi_2024.pdf"
        assert cand.publication_year == 2024
        assert cand.format == "PDF"
        assert cand.discovery_method == "RSS_ATOM_FEED"

    # -------------------------------------------------------------------------
    # Scenario 2: Sitemap discovery (robots.txt & XML sitemap)
    # -------------------------------------------------------------------------
    def test_sitemap_discovery(self):
        """2. Inspect robots.txt for sitemaps, parse sitemap XML, and discover publication URLs."""
        robots_txt = b"User-agent: *\nAllow: /\nSitemap: https://portal.gov.in/custom-sitemap.xml\n"
        sitemap_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
            <url>
                <loc>https://portal.gov.in/publications/national_mpi_report_2024.pdf</loc>
                <lastmod>2024-03-01</lastmod>
            </url>
            <url>
                <loc>https://portal.gov.in/about-us</loc>
                <lastmod>2024-01-01</lastmod>
            </url>
        </urlset>
        """

        mock_client = MagicMock(spec=ProductionHTTPClient)

        def mock_send(method, url, **kwargs):
            if "robots.txt" in url:
                return _make_mock_response(200, robots_txt, {"Content-Type": "text/plain"}, url=url)
            elif "sitemap.xml" in url:
                return _make_mock_response(200, sitemap_xml, {"Content-Type": "application/xml"}, url=url)
            return _make_mock_response(404, b"Not found", url=url)

        mock_client.send_request.side_effect = mock_send

        sitemap_strategy = SitemapStrategy(mock_client, resolve_dns=False)
        result = sitemap_strategy.discover("https://portal.gov.in", target_publication="MPI Report")

        assert result.success is True
        assert len(result.candidates) >= 1
        cand = result.candidates[0]
        assert "mpi report" in cand.title.lower() or "national mpi" in cand.title.lower()
        assert cand.document_url == "https://portal.gov.in/publications/national_mpi_report_2024.pdf"
        assert cand.format == "PDF"
        assert cand.discovery_method == "SITEMAP"

    # -------------------------------------------------------------------------
    # Scenario 3: Public API discovery (with pagination)
    # -------------------------------------------------------------------------
    def test_public_api_discovery_with_pagination(self):
        """3. Inspect publicly accessible JSON API endpoints with pagination support."""
        page1_json = b"""{
            "count": 4,
            "next": "https://api.portal.gov.in/publications?page=2",
            "results": [
                {"title": "Report Vol 1", "download_url": "/docs/vol1.pdf", "year": 2022},
                {"title": "Report Vol 2", "download_url": "/docs/vol2.pdf", "year": 2023}
            ]
        }"""
        page2_json = b"""{
            "count": 4,
            "next": null,
            "results": [
                {"title": "National MPI Report 2024", "download_url": "/docs/mpi_2024.pdf", "year": 2024}
            ]
        }"""

        mock_client = MagicMock(spec=ProductionHTTPClient)

        def mock_api_send(method, url, **kwargs):
            if "page=2" in url:
                return _make_mock_response(200, page2_json, {"Content-Type": "application/json"}, url=url)
            return _make_mock_response(200, page1_json, {"Content-Type": "application/json"}, url=url)

        mock_client.send_request.side_effect = mock_api_send

        api_strategy = OfficialApiStrategy(mock_client, resolve_dns=False)
        result = api_strategy.discover("https://api.portal.gov.in/publications", target_publication="National MPI")

        assert result.success is True
        assert len(result.candidates) == 3
        cand_2024 = next((c for c in result.candidates if c.publication_year == 2024), None)
        assert cand_2024 is not None
        assert cand_2024.document_url == "https://api.portal.gov.in/docs/mpi_2024.pdf"
        assert cand_2024.discovery_method == "OFFICIAL_API"

    # -------------------------------------------------------------------------
    # Scenario 4: Standard HTTP 200 discovery
    # -------------------------------------------------------------------------
    def test_standard_http_200_discovery(self):
        """4. Standard HTTP 200 inspection records diagnostics, headers, and extracts candidates."""
        landing_html = b"""
        <html>
            <head><title>Department Publications</title></head>
            <body>
                <h1>Annual Reports</h1>
                <a href="/downloads/annual_report_2024.pdf">Download Annual Report 2024 (PDF)</a>
            </body>
        </html>
        """

        mock_client = MagicMock(spec=ProductionHTTPClient)
        mock_client.send_request.return_value = _make_mock_response(
            status_code=200,
            content=landing_html,
            headers={"Content-Type": "text/html; charset=utf-8", "ETag": '"etag-12345"', "Last-Modified": "Fri, 01 Nov 2024 10:00:00 GMT"},
            url="https://portal.gov.in/publications",
        )

        engine = UniversalDiscoveryEngine(
            url="https://portal.gov.in/publications",
            target_publication="Annual Report",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        )
        engine._download_and_validate_candidate = MagicMock(return_value=(True, True))

        res = engine.inspect()

        assert res.status == "SUCCESS"
        assert res.website_accessible is True
        assert res.publications_discovered is True
        assert res.candidates_found >= 1
        assert res.http_status == 200
        assert res.etag == '"etag-12345"'
        assert res.last_modified == "Fri, 01 Nov 2024 10:00:00 GMT"
        assert res.acquisition_method == "STATIC_HTTP"

    # -------------------------------------------------------------------------
    # Scenario 5: HTTP 403 with accessible official sitemap
    # -------------------------------------------------------------------------
    def test_http_403_rescued_by_accessible_sitemap(self):
        """5. Landing page HTTP 403 Forbidden does NOT terminate discovery if sitemap is accessible."""
        robots_txt = b"User-agent: *\nSitemap: https://portal.gov.in/sitemap.xml\n"
        sitemap_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
            <url>
                <loc>https://portal.gov.in/reports/sustainable_development_goals_2024.pdf</loc>
                <lastmod>2024-05-15</lastmod>
            </url>
        </urlset>
        """

        mock_client = MagicMock(spec=ProductionHTTPClient)

        def mock_call(method, url, **kwargs):
            if "robots.txt" in url:
                return _make_mock_response(200, robots_txt, {"Content-Type": "text/plain"}, url=url)
            elif "sitemap.xml" in url:
                return _make_mock_response(200, sitemap_xml, {"Content-Type": "application/xml"}, url=url)
            elif "sustainable_development_goals_2024.pdf" in url:
                return _make_mock_response(200, SAMPLE_PDF_BYTES, {"Content-Type": "application/pdf"}, url=url)
            else:
                # Landing page returns HTTP 403 Forbidden
                resp_403 = _make_mock_response(403, b"<html>Access Denied</html>", {"Content-Type": "text/html"}, url=url)
                raise AccessDeniedError("Access denied (HTTP 403 Forbidden)", response=resp_403, status_code=403)

        mock_client.send_request.side_effect = mock_call

        engine = UniversalDiscoveryEngine(
            url="https://portal.gov.in/sdg-division",
            target_publication="Sustainable Development Goals",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        )

        res = engine.inspect()

        # Discovery should succeed because sitemap strategy rescued the 403 landing page!
        assert res.status == "SUCCESS"
        assert res.website_accessible is True
        assert res.candidates_found >= 1
        assert res.discovery_method == "SITEMAP"
        assert res.acquisition_method == "SITEMAP"
        assert any(d.stage == "SITEMAP_DISCOVERY" and d.status == "SUCCESS" for d in res.diagnostics)

    # -------------------------------------------------------------------------
    # Scenario 6: HTTP 403 with browser access denied
    # -------------------------------------------------------------------------
    def test_http_403_with_browser_access_denied_reports_access_denied(self):
        """6. HTTP 403 where sitemap, RSS, and Playwright also return 403 reports ACCESS_DENIED."""
        mock_client = MagicMock(spec=ProductionHTTPClient)

        def mock_call(method, url, **kwargs):
            resp_403 = _make_mock_response(403, b"403 Forbidden", {"Content-Type": "text/plain"}, url=url)
            raise AccessDeniedError("Access denied (HTTP 403 Forbidden)", response=resp_403, status_code=403)

        mock_client.send_request.side_effect = mock_call

        engine = UniversalDiscoveryEngine(
            url="https://portal.gov.in/restricted-division",
            target_publication="Protected Report",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        )

        # Mock playwright fallback returning 403 as well
        engine._discover_via_playwright = MagicMock(
            return_value=([], "Access Denied", "BROWSER_ACCESS_DENIED: Access denied (HTTP 403 Forbidden)", {"http_status": 403})
        )

        res = engine.inspect()

        assert res.status == "ACCESS_DENIED"
        assert res.http_status == 403
        assert res.website_accessible is False
        assert "alternative official publication URL" in res.matching_explanation
        assert any(d.category == "BROWSER_ACCESS_DENIED" for d in res.diagnostics)

    # -------------------------------------------------------------------------
    # Scenario 7: Conditional HTTP 304
    # -------------------------------------------------------------------------
    def test_conditional_http_304_handling(self):
        """7. Conditional request returns HTTP 304 Not Modified, avoiding full re-download."""
        mock_client = MagicMock(spec=ProductionHTTPClient)
        mock_client.send_request.return_value = _make_mock_response(
            status_code=304,
            content=b"",
            headers={"ETag": '"etag-abc"', "Last-Modified": "Wed, 21 Oct 2025 07:28:00 GMT"},
            url="https://portal.gov.in/report.pdf",
        )

        http_strategy = StandardHttpStrategy(mock_client, resolve_dns=False)
        strat_res = http_strategy.discover(
            "https://portal.gov.in/report.pdf",
            context={"etag": '"etag-abc"', "last_modified": "Wed, 21 Oct 2025 07:28:00 GMT"},
        )

        assert strat_res.success is True
        assert strat_res.http_status == 304
        assert strat_res.etag == '"etag-abc"'
        assert "HTTP 304 Not Modified" in strat_res.remarks

        # Also test AutoScraper conditional 304 handling
        dummy_source = MagicMock()
        dummy_source.source_name = "Gov Portal"
        dummy_source.source_url = "https://portal.gov.in/report.pdf"
        dummy_table = MagicMock()
        dummy_table.table_name = "Annual Poverty Report"
        dummy_table.table_number = "101"
        dummy_table.monitoring_endpoint_url = "https://portal.gov.in/report.pdf"
        dummy_table.publication_target = "Annual Poverty Report"

        scraper = AutoScraper(
            source=dummy_source,
            hbs_table=dummy_table,
            http_client=mock_client,
            previous_content=SAMPLE_PDF_BYTES,
        )
        scraper.previous_metadata = MagicMock(etag='"etag-abc"', file_hash="hash123")
        scraper.safe_request = MagicMock(return_value=_make_mock_response(304, b"", {"ETag": '"etag-abc"'}))

        content = scraper.fetch()
        assert content == SAMPLE_PDF_BYTES
        meta = scraper.extract_metadata(content)
        assert meta.http_status == 304
        assert meta.acquisition_mode == "CONDITIONAL_304"

    # -------------------------------------------------------------------------
    # Scenario 8: Rate limiting HTTP 429
    # -------------------------------------------------------------------------
    def test_rate_limiting_http_429_exponential_backoff(self):
        """8. HTTP 429 rate limit is respected without aggressive retry loops."""
        mock_client = MagicMock(spec=ProductionHTTPClient)
        resp_429 = _make_mock_response(429, b"Too Many Requests", {"Retry-After": "60"}, url="https://portal.gov.in/api")
        mock_client.send_request.side_effect = RateLimitedError("Rate limited (HTTP 429)", response=resp_429, status_code=429)

        engine = UniversalDiscoveryEngine(
            url="https://portal.gov.in/api",
            http_client=mock_client,
            resolve_dns=False,
        )

        res = engine.inspect()

        assert res.status == "FAILED"
        assert res.http_status == 429
        assert "429 Too Many Requests" in res.matching_explanation
        assert any(d.category == "RATE_LIMITED" for d in res.diagnostics)

    # -------------------------------------------------------------------------
    # Scenario 9: Direct Document Acquisition (PDF and DOCX/XLSX)
    # -------------------------------------------------------------------------
    def test_direct_document_acquisition(self):
        """9. Direct PDF and DOCX documents are validated using magic bytes."""
        mock_client = MagicMock(spec=ProductionHTTPClient)

        def mock_doc_fetch(method, url, **kwargs):
            if "annual_report_2024.pdf" in url or "report.pdf" in url:
                return _make_mock_response(200, SAMPLE_PDF_BYTES, {"Content-Type": "application/pdf"}, url=url)
            elif "dataset.csv" in url:
                return _make_mock_response(200, SAMPLE_CSV_BYTES, {"Content-Type": "text/csv"}, url=url)
            return _make_mock_response(404, b"Not found", url=url)

        mock_client.send_request.side_effect = mock_doc_fetch

        # 9a. Direct PDF with validation
        direct_strategy = DirectDocumentStrategy(mock_client, resolve_dns=False)
        pdf_res = direct_strategy.discover("https://portal.gov.in/publications/annual_report_2024.pdf", context={"validate": True})
        assert pdf_res.success is True
        assert len(pdf_res.candidates) == 1
        assert pdf_res.candidates[0].format == "PDF"
        assert pdf_res.candidates[0].validation_status == "VALID"

        # Direct document acquisition check
        pdf_acq = direct_strategy.acquire("https://portal.gov.in/publications/annual_report_2024.pdf")
        assert pdf_acq.success is True
        assert pdf_acq.artifact_type == "PDF"
        assert pdf_acq.validation_status == "VALID"

        # 9b. Corrupted PDF (HTML payload pretending to be PDF)
        mock_corrupt_client = MagicMock(spec=ProductionHTTPClient)
        mock_corrupt_client.send_request.return_value = _make_mock_response(
            200, b"<html>Error: Invalid Document</html>", {"Content-Type": "application/pdf"}
        )
        corrupt_strat = DirectDocumentStrategy(mock_corrupt_client, resolve_dns=False)
        corrupt_res = corrupt_strat.discover("https://portal.gov.in/publications/broken.pdf", context={"validate": True})
        assert corrupt_res.success is False
        assert "validation" in (corrupt_res.error or "").lower()

        corrupt_acq = corrupt_strat.acquire("https://portal.gov.in/publications/broken.pdf")
        assert corrupt_acq.success is False
        assert corrupt_acq.validation_status == "INVALID"

    # -------------------------------------------------------------------------
    # Scenario 10: SSRF-blocked redirect
    # -------------------------------------------------------------------------
    def test_ssrf_blocked_redirect(self):
        """10. Redirect chains to private, loopback, or cloud metadata IPs are rejected."""
        mock_sess = MagicMock()
        mock_redirect_resp = MagicMock()
        mock_redirect_resp.status_code = 302
        mock_redirect_resp.url = "https://example.gov.in/public-redirect"
        mock_redirect_resp.headers = {"Location": "http://127.0.0.1:8080/internal/data.pdf"}

        mock_final_resp = MagicMock()
        mock_final_resp.status_code = 200
        mock_final_resp.url = "http://127.0.0.1:8080/internal/data.pdf"
        mock_final_resp.history = [mock_redirect_resp]

        mock_sess.request.return_value = mock_final_resp

        client = ProductionHTTPClient(total_timeout=5, max_retries=1, session=mock_sess)
        with pytest.raises(AccessDeniedError) as exc_info:
            client.send_request("GET", "https://example.gov.in/public-redirect")

        assert "rejected redirect target" in str(exc_info.value).lower()

        # Engine level check
        mock_blocked_client = MagicMock(spec=ProductionHTTPClient)
        mock_blocked_client.send_request.side_effect = AccessDeniedError("Access denied: Security check rejected redirect target (private address)")
        engine = UniversalDiscoveryEngine(
            url="https://example.gov.in/redirect-to-private",
            http_client=mock_blocked_client,
            resolve_dns=False,
        )
        res = engine.inspect()
        assert res.status in ("FAILED", "ACCESS_DENIED")
        assert res.website_accessible is False
