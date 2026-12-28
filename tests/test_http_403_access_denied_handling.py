"""Tests for HTTP 403 Access Denied, Browser Fallback, Rate Limiting (429), and SSRF Redirect Security.
Verifies requirement 8:
- HTTP 200: normal discovery
- HTTP 403 + successful browser navigation: continue discovery
- HTTP 403 + browser 403: report ACCESS_DENIED
- HTTP 403 + browser launch failure: report BROWSER_LAUNCH_FAILURE separately
- HTTP 429: handle rate limiting without aggressive retries
- Redirect to a private IP: block it via SSRF validation
- Direct PDF URL: retain direct-document discovery
"""

import os
import sys
import unittest
from unittest.mock import MagicMock, patch
import pytest

from scrapers.universal_discovery import UniversalDiscoveryEngine, DiscoveredCandidate, UrlType
from scrapers.http_client import ProductionHTTPClient, extract_safe_http_diagnostics
from utils.exceptions import AccessDeniedError, RateLimitedError, ScraperError


class TestHttp403AndAccessDeniedHandling(unittest.TestCase):

    def setUp(self):
        self.sample_url = "https://example.gov.in/divisions/reports"
        self.pdf_bytes = b"%PDF-1.5\n%\xe2\xe3\xcf\xd3\n1 0 obj\n<</Type/Catalog/Pages 2 0 R>>\nendobj\n" + b"A" * 1024 + b"\n%%EOF"

    def test_http_200_normal_discovery(self):
        """HTTP 200 normal discovery succeeds via static HTML extraction."""
        html_content = b"""
        <!DOCTYPE html>
        <html>
        <head><title>Official Statistics Portal</title></head>
        <body>
            <h1>Publications</h1>
            <a href="/docs/report-2024.pdf">Annual Economic Report 2024 (PDF)</a>
        </body>
        </html>
        """
        mock_http = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = html_content
        mock_resp.text = html_content.decode("utf-8")
        mock_resp.headers = {"Content-Type": "text/html; charset=utf-8"}
        mock_http.send_request.return_value = mock_resp

        engine = UniversalDiscoveryEngine(
            url=self.sample_url,
            http_client=mock_http,
            resolve_dns=False,
        )

        # Mock download validation
        with patch.object(engine, "_download_and_validate_candidate", return_value=(True, True)):
            res = engine.inspect()

        self.assertIn(res.status, ("SUCCESS", "AMBIGUOUS"))
        self.assertTrue(res.website_accessible)
        self.assertTrue(res.publications_discovered)
        self.assertGreater(len(res.candidates), 0)
        self.assertEqual(res.candidates[0].document_url, "https://example.gov.in/docs/report-2024.pdf")

        http_diags = [d for d in res.diagnostics if d.stage == "HTTP_ACCESS"]
        self.assertEqual(len(http_diags), 1)
        self.assertEqual(http_diags[0].status, "SUCCESS")

    def test_http_403_with_successful_browser_fallback(self):
        """HTTP 403 does not terminate discovery; controlled Playwright fallback discovers candidates."""
        mock_http = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.headers = {"Server": "Cloudflare", "Content-Type": "text/html"}
        mock_resp.text = "403 Forbidden"
        mock_resp.content = b"403 Forbidden"
        mock_http.send_request.side_effect = AccessDeniedError("Access denied (HTTP 403 Forbidden)", response=mock_resp)

        engine = UniversalDiscoveryEngine(
            url=self.sample_url,
            http_client=mock_http,
            resolve_dns=False,
        )

        mock_candidate = DiscoveredCandidate(
            id="cand_pw_1",
            title="National Multidimensional Poverty Index 2024",
            document_url="https://example.gov.in/files/mpi-2024.pdf",
            source_page_url=self.sample_url,
            format="PDF",
            publication_year=2024,
            confidence_score=0.90,
            discovery_method="BROWSER_RENDERED_DOM",
        )

        pw_meta = {"http_status": 200, "final_url": self.sample_url, "navigated": True}

        with patch.object(engine, "_discover_via_playwright", return_value=([mock_candidate], "NITI Reports", None, pw_meta)):
            with patch.object(engine, "_download_and_validate_candidate", return_value=(True, True)):
                res = engine.inspect()

        self.assertIn(res.status, ("SUCCESS", "AMBIGUOUS"))
        self.assertTrue(res.publications_discovered)
        self.assertEqual(len(res.candidates), 1)
        self.assertEqual(res.candidates[0].title, "National Multidimensional Poverty Index 2024")

        # Diagnostics must capture both the HTTP 403 failure and the browser success
        http_diag = next(d for d in res.diagnostics if d.stage == "HTTP_ACCESS")
        self.assertEqual(http_diag.status, "FAILED")
        self.assertEqual(http_diag.category, "ACCESS_DENIED")

        pw_diag = next(d for d in res.diagnostics if d.stage == "PLAYWRIGHT_BROWSER_FALLBACK")
        self.assertEqual(pw_diag.status, "SUCCESS")
        self.assertEqual(pw_diag.category, "SUCCESS")

    def test_http_403_with_browser_403_reports_access_denied(self):
        """HTTP 403 followed by browser 403 terminates gracefully with ACCESS_DENIED status."""
        mock_http = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_resp.headers = {"Server": "Cloudflare", "Content-Type": "text/html"}
        mock_resp.text = "403 Forbidden - Access Denied"
        mock_resp.content = b"403 Forbidden - Access Denied"
        mock_http.send_request.side_effect = AccessDeniedError("Access denied (HTTP 403 Forbidden)", response=mock_resp)

        engine = UniversalDiscoveryEngine(
            url=self.sample_url,
            http_client=mock_http,
            resolve_dns=False,
        )

        pw_meta = {"http_status": 403, "final_url": self.sample_url, "navigated": True}

        with patch.object(
            engine,
            "_discover_via_playwright",
            return_value=([], "Access Denied", "BROWSER_ACCESS_DENIED: Access denied (HTTP 403 Forbidden)", pw_meta),
        ):
            res = engine.inspect()

        self.assertEqual(res.status, "ACCESS_DENIED")
        self.assertFalse(res.website_accessible)
        self.assertFalse(res.publications_discovered)
        self.assertIn("denied automated access", res.matching_explanation.lower())

        # Diagnostics check
        http_diag = next(d for d in res.diagnostics if d.stage == "HTTP_ACCESS")
        self.assertEqual(http_diag.status, "FAILED")
        self.assertEqual(http_diag.category, "ACCESS_DENIED")

        pw_diag = next(d for d in res.diagnostics if d.stage == "PLAYWRIGHT_BROWSER_FALLBACK")
        self.assertEqual(pw_diag.status, "FAILED")
        self.assertEqual(pw_diag.category, "BROWSER_ACCESS_DENIED")

    def test_http_403_with_browser_launch_failure_reports_browser_failure_separately(self):
        """HTTP 403 followed by browser launch failure is reported as BROWSER_LAUNCH_FAILURE, not empty publication list."""
        mock_http = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 403
        mock_http.send_request.side_effect = AccessDeniedError("Access denied (HTTP 403 Forbidden)", response=mock_resp)

        engine = UniversalDiscoveryEngine(
            url=self.sample_url,
            http_client=mock_http,
            resolve_dns=False,
        )

        pw_meta = {"http_status": None, "final_url": self.sample_url, "navigated": False}

        with patch.object(
            engine,
            "_discover_via_playwright",
            return_value=([], None, "BROWSER_LAUNCH_FAILURE: Playwright executable not found", pw_meta),
        ):
            res = engine.inspect()

        self.assertEqual(res.status, "FAILED")
        self.assertFalse(res.website_accessible)

        pw_diag = next(d for d in res.diagnostics if d.stage == "PLAYWRIGHT_BROWSER_FALLBACK")
        self.assertEqual(pw_diag.status, "FAILED")
        self.assertEqual(pw_diag.category, "BROWSER_LAUNCH_FAILURE")
        self.assertIn("BROWSER_LAUNCH_FAILURE", pw_diag.remarks)

    def test_http_429_rate_limiting_handles_without_aggressive_retries(self):
        """HTTP 429 rate limiting is recorded cleanly as RATE_LIMITED and halts without aggressive loops."""
        mock_http = MagicMock()
        mock_resp = MagicMock()
        mock_resp.status_code = 429
        mock_resp.headers = {"Retry-After": "60", "Content-Type": "text/html"}
        mock_resp.text = "Too Many Requests"
        mock_resp.content = b"Too Many Requests"
        mock_http.send_request.side_effect = RateLimitedError(
            "Rate limited: 429 Too Many Requests",
            retry_after=60,
            response=mock_resp,
        )

        engine = UniversalDiscoveryEngine(
            url=self.sample_url,
            http_client=mock_http,
            resolve_dns=False,
        )

        res = engine.inspect()

        self.assertEqual(res.status, "FAILED")
        self.assertFalse(res.website_accessible)
        self.assertIn("429 Too Many Requests", res.matching_explanation)

        http_diag = next(d for d in res.diagnostics if d.stage == "HTTP_ACCESS")
        self.assertEqual(http_diag.status, "FAILED")
        self.assertEqual(http_diag.category, "RATE_LIMITED")
        self.assertIn("429", http_diag.remarks)

    def test_ssrf_blocks_redirect_to_private_ip(self):
        """SSRF protection actively intercepts and blocks redirects to private loopback/internal addresses."""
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

        self.assertIn("rejected redirect target", str(exc_info.value).lower())

    def test_direct_pdf_url_retains_direct_discovery(self):
        """Direct PDF document URL discovery is retained and validated via artifact magic bytes."""
        pdf_url = "https://example.gov.in/reports/mpi_national_report_2023.pdf"

        mock_http = MagicMock()
        head_resp = MagicMock()
        head_resp.status_code = 200
        head_resp.headers = {
            "Content-Type": "application/pdf",
            "Content-Length": str(len(self.pdf_bytes)),
        }
        head_resp.content = self.pdf_bytes

        mock_http.send_request.return_value = head_resp

        engine = UniversalDiscoveryEngine(
            url=pdf_url,
            http_client=mock_http,
            resolve_dns=False,
        )

        res = engine.inspect()

        self.assertEqual(res.status, "SUCCESS")
        self.assertEqual(res.url_type, UrlType.DIRECT_DOCUMENT)
        self.assertTrue(res.website_accessible)
        self.assertTrue(res.publications_discovered)
        self.assertTrue(res.document_downloaded)
        self.assertTrue(res.document_validated)
        self.assertEqual(len(res.candidates), 1)
        self.assertEqual(res.candidates[0].format, "PDF")


if __name__ == "__main__":
    unittest.main()
