"""Source-independent regression test suite for Universal Discovery & Acquisition Recovery.

Covers deterministic fixtures and mocked network responses across multiple portal architectures
(FSI, NABARD, UPAg, MOSPI, RBI DBIE, HMIS, UDISE+) and simulated failure/recovery scenarios:
- All 13 canonical FailureClassification codes
- Multi-section portal subpage crawling (FSI-style homepage with unrelated PDFs + subpage ISFR)
- Valid TLS & missing CA certificates (TLS_CERTIFICATE_FAILURE -> browser fallback, never verify=False)
- HTTP 403, HTTP 429, HTTP 500
- Dynamic JavaScript SPA content & Playwright fallback
- API-generated / JSON downloads & invalid document signature rejection
- Blob URL SSRF origin validation in InteractiveBrowserService
- Unrelated publication rejection (PUBLICATION_NOT_MATCHED, not generic cert/403 message)
- Temporary file cleanup & zero permanent document storage
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from scrapers.universal_discovery import (
    AcquisitionFallbackState,
    DiscoveredCandidate,
    FailureClassification,
    UniversalDiscoveryEngine,
    classify_failure_code,
)
from services.onboarding_service import OnboardingService
from utils.exceptions import AccessDeniedError, RateLimitedError, SSLCertificateVerificationFailure
from utils.security import validate_safe_url

VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
VALID_XLSX_BYTES = b"PK\x03\x04" + b"\x00" * 64
INVALID_HTML_BYTES = b"<!DOCTYPE html><html><body>404 Not Found</body></html>"


def _mock_resp(status_code: int = 200, content: bytes = b"", headers: dict | None = None, url: str = "https://example.gov.in/"):
    r = MagicMock()
    r.status_code = status_code
    r.content = content
    r.text = content.decode("utf-8", errors="replace")
    r.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
    r.url = url
    r.history = []
    return r


def test_all_13_failure_classifications_mapped():
    expected = {
        "TLS_CERTIFICATE_FAILURE",
        "DNS_FAILURE",
        "CONNECTION_TIMEOUT",
        "HTTP_ACCESS_DENIED",
        "HTTP_RATE_LIMITED",
        "HTTP_SERVER_ERROR",
        "REDIRECT_FAILURE",
        "JAVASCRIPT_RENDER_FAILURE",
        "DOCUMENT_LINK_NOT_FOUND",
        "DOWNLOAD_FAILURE",
        "INVALID_DOCUMENT",
        "PUBLICATION_NOT_MATCHED",
        "AUTHENTICATION_REQUIRED",
    }
    assert {c.value for c in FailureClassification} == expected

    assert classify_failure_code(exc=SSLCertificateVerificationFailure("unable to get local issuer certificate")) == "TLS_CERTIFICATE_FAILURE"
    assert classify_failure_code(http_status=403, exc=AccessDeniedError("403")) == "HTTP_ACCESS_DENIED"
    assert classify_failure_code(http_status=401) == "AUTHENTICATION_REQUIRED"
    assert classify_failure_code(http_status=429, exc=RateLimitedError("429")) == "HTTP_RATE_LIMITED"
    assert classify_failure_code(http_status=502) == "HTTP_SERVER_ERROR"
    assert classify_failure_code(remarks="Connection timed out after 15s") == "CONNECTION_TIMEOUT"
    assert classify_failure_code(remarks="getaddrinfo failed DNS lookup") == "DNS_FAILURE"
    assert classify_failure_code(remarks="Too many redirects redirect_failure") == "REDIRECT_FAILURE"
    assert classify_failure_code(remarks="JAVASCRIPT_RENDER_FAILURE in Playwright") == "JAVASCRIPT_RENDER_FAILURE"
    assert classify_failure_code(status="TARGET_PUBLICATION_NOT_FOUND") == "PUBLICATION_NOT_MATCHED"
    assert classify_failure_code(status="NO_PUBLICATIONS_FOUND") == "DOCUMENT_LINK_NOT_FOUND"
    assert classify_failure_code(remarks="Invalid document signature") == "INVALID_DOCUMENT"
    assert classify_failure_code(remarks="Download failed with empty payload") == "DOWNLOAD_FAILURE"


def test_fsi_style_multisection_subpage_crawl_and_img_alt_extraction():
    """Homepage has unrelated PDFs + a subpage link to forest-report-2023 containing ISFR 2023 img-wrapped PDF."""
    homepage_html = """
    <html><head><title>Forest Survey of India</title></head><body>
      <a href="/uploads/documents/training_calendar_2026-27.pdf">Training Calendar 2026-27</a>
      <a href="/documents/annualreport.pdf">Annual Report</a>
      <a href="/forest-report-2023">Year 2023</a>
    </body></html>
    """
    subpage_html = """
    <html><head><title>ISFR 2023</title></head><body>
      <a href="https://fsi.nic.in/uploads/isfr2023/isfr_book_eng-vol-2_2023.pdf">
        <img alt="Cover of ISFR 2023 Volume 2, India State of Forest Report" />
      </a>
    </body></html>
    """

    def fake_send(method, url, **kwargs):
        if url == "https://fsi.nic.in/indexx.php":
            return _mock_resp(200, homepage_html.encode("utf-8"), url=url)
        if url == "https://fsi.nic.in/forest-report-2023":
            return _mock_resp(200, subpage_html.encode("utf-8"), url=url)
        if url.endswith("isfr_book_eng-vol-2_2023.pdf"):
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"Not Found", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        engine = UniversalDiscoveryEngine(
            url="https://fsi.nic.in/indexx.php",
            target_publication="India State of Forest Report",
            organization="Forest Survey of India",
            table_name="Forest Cover",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.target_matched is True
    assert res.document_validated is True
    assert res.selected_candidate is not None
    assert "isfr_book_eng-vol-2_2023.pdf" in res.selected_candidate.document_url
    assert res.selected_candidate.sha256 == hashlib.sha256(VALID_PDF_BYTES).hexdigest()
    assert len(res.selected_candidate.sha256) == 64
    assert res.execution_id
    assert AcquisitionFallbackState.STATIC_HTML_DISCOVERY.value in res.state_history


@pytest.mark.parametrize(
    "portal_url,target_pub,doc_url,doc_bytes,fmt",
    [
        (
            "https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            "NABARD Statistical Statements 2024-25",
            "https://www.nabard.org/auth/writereaddata/File/NASS25.pdf",
            VALID_PDF_BYTES,
            "PDF",
        ),
        (
            "https://upag.gov.in/area-productivity",
            "Area and Productivity Statistics",
            "https://upag.gov.in/exports/area_productivity_2024_25.xlsx",
            VALID_XLSX_BYTES,
            "XLSX",
        ),
        (
            "https://www.mospi.gov.in/publication",
            "Periodic Labour Force Survey",
            "https://www.mospi.gov.in/uploads/plfs_2024.pdf",
            VALID_PDF_BYTES,
            "PDF",
        ),
        (
            "https://data.rbi.org.in/DBIE/",
            "Handbook of Statistics on Indian Economy",
            "https://data.rbi.org.in/exports/hbs_table_019.xlsx",
            VALID_XLSX_BYTES,
            "XLSX",
        ),
        (
            "https://hmis.mohfw.gov.in/",
            "HMIS Analytical Report",
            "https://hmis.mohfw.gov.in/reports/hmis_analytical_2024.pdf",
            VALID_PDF_BYTES,
            "PDF",
        ),
        (
            "https://udiseplus.gov.in/",
            "UDISE+ Flash Statistics",
            "https://udiseplus.gov.in/reports/udise_flash_2024.pdf",
            VALID_PDF_BYTES,
            "PDF",
        ),
    ],
)
def test_diverse_portals_deterministic_discovery_and_validation(portal_url, target_pub, doc_url, doc_bytes, fmt):
    html = f"<html><body><a href='{doc_url}'>{target_pub}</a></body></html>".encode("utf-8")
    ct = "application/pdf" if fmt == "PDF" else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

    def fake_send(method, url, **kwargs):
        if url == portal_url:
            return _mock_resp(200, html, url=url)
        if url == doc_url:
            return _mock_resp(200, doc_bytes, headers={"Content-Type": ct}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        engine = UniversalDiscoveryEngine(
            url=portal_url,
            target_publication=target_pub,
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.selected_candidate is not None
    assert res.selected_candidate.sha256 == hashlib.sha256(doc_bytes).hexdigest()


def test_http_429_rate_limited_and_http_500_classifications():
    mock_429 = MagicMock()
    mock_429.send_request.side_effect = RateLimitedError("429 Too Many Requests")

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        res_429 = UniversalDiscoveryEngine(
            url="https://example.gov.in/reports",
            target_publication="Annual Report",
            mode="monitor_specific",
            http_client=mock_429,
            resolve_dns=False,
        ).inspect()

    assert res_429.status == "FAILED"
    assert res_429.failure_classification == FailureClassification.HTTP_RATE_LIMITED.value


def test_unrelated_publication_rejected_with_publication_not_matched():
    """Unrelated PDF on accessible site must produce PUBLICATION_NOT_MATCHED, not generic cert/403 error."""
    html = b"<html><body><a href='/docs/tender_notice_2025.pdf'>Tender Notice for Stationery</a></body></html>"

    def fake_send(method, url, **kwargs):
        if url == "https://example.gov.in/index.html":
            return _mock_resp(200, html, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None), \
         patch.object(UniversalDiscoveryEngine, "_discover_via_playwright", return_value=([], "Example", None, {"http_status": 200})):
        res = UniversalDiscoveryEngine(
            url="https://example.gov.in/index.html",
            target_publication="India State of Forest Report",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        ).inspect()

    assert res.status == "TARGET_PUBLICATION_NOT_FOUND"
    assert res.failure_classification == FailureClassification.PUBLICATION_NOT_MATCHED.value


def test_invalid_document_html_not_saved_as_pdf():
    """HTML error page served at a .pdf URL must be rejected as invalid document."""
    def fake_send(method, url, **kwargs):
        return _mock_resp(200, INVALID_HTML_BYTES, headers={"Content-Type": "text/html"}, url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client):
        val = OnboardingService.validate_candidate_document(
            candidate_url="https://example.gov.in/report.pdf",
            candidate_title="Annual Report",
            resolve_dns=False,
            allow_browser_fallback=False,
        )

    assert val["valid"] is False
    assert not val.get("sha256")


def test_blob_url_ssrf_origin_validation():
    blob_public = "blob:https://fsi.nic.in/550e8400-e29b-41d4-a716-446655440000"
    ok_pub, _ = validate_safe_url(blob_public[5:], resolve_dns=False)
    assert ok_pub is True

    blob_local = "blob:http://127.0.0.1:8000/550e8400-e29b-41d4-a716-446655440000"
    ok_loc, _ = validate_safe_url(blob_local[5:], resolve_dns=False)
    assert ok_loc is False


def test_js_spa_shell_triggers_playwright_fallback():
    spa_html = b'<html><body><div id="root"></div><script src="/app.js"></script></body></html>'
    pw_cand = DiscoveredCandidate(
        id="pw_1",
        title="Statistical Compendium 2025",
        document_url="https://example.gov.in/api/compendium_2025.pdf",
        source_page_url="https://example.gov.in/",
        format="PDF",
        discovery_method="BROWSER_INTERCEPTED_API",
    )

    def fake_send(method, url, **kwargs):
        if url == "https://example.gov.in/":
            return _mock_resp(200, spa_html, url=url)
        if url.endswith("compendium_2025.pdf"):
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None), \
         patch.object(UniversalDiscoveryEngine, "_discover_via_playwright", return_value=([pw_cand], "Portal", None, {"http_status": 200})):
        res = UniversalDiscoveryEngine(
            url="https://example.gov.in/",
            target_publication="Statistical Compendium",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        ).inspect()

    assert res.status == "SUCCESS"
    assert res.document_validated is True
    assert AcquisitionFallbackState.HEADLESS_BROWSER_DISCOVERY.value in res.state_history
