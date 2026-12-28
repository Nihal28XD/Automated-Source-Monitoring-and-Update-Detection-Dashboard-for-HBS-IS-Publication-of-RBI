"""Regression tests for universal acquisition recovery (NABARD-style generic links, TLS/403/500 fallback, validation)."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base, DiscoveryStageStatus, HBSTable, Source
from scrapers.discovery import is_generic_download_label
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.monitor_service import MonitorService
from services.onboarding_service import OnboardingService
from utils.exceptions import SSLCertificateVerificationFailure


NABARD_STYLE_HTML = """
<!DOCTYPE html>
<html>
<head><title>NABARD - Statistical Statements 2024-25</title></head>
<body>
  <table>
    <tr>
      <td><p>NABARD Annual Statistical Statements 2024-25</p></td>
      <td><div class="annual_btn"><a href="auth/writereaddata/File/NASS25_Final.pdf?csrt=12345" target="_blank">Download PDF</a></div></td>
    </tr>
    <tr>
      <td><p>Statewise Details of Projects Sanctioned Under Rural Infrastructure Development Fund (RIDF-I) - 2024-25</p></td>
      <td><div class="annual_btn"><a href="excel-new/2025/nass-1.xlsx?csrt=12345" target="_blank">Download Excel</a></div></td>
    </tr>
    <tr>
      <td><p>Unrelated Microfinance Report 2020-21</p></td>
      <td><div class="annual_btn"><a href="files/microfinance_2020.pdf" target="_blank">Download PDF</a></div></td>
    </tr>
  </table>
</body>
</html>
"""

VALID_PDF_BYTES = b"%PDF-1.7\n1 0 obj\n<< /Type /Catalog >>\nendobj\n" + b"0" * 512 + b"\n%%EOF"


def test_generic_download_label_detection():
    for lbl in ("Download PDF", "Download Excel", "Download CSV", "Click Here", "View Report", "PDF", "Excel"):
        assert is_generic_download_label(lbl) is True
    assert is_generic_download_label("NABARD Annual Statistical Statements 2024-25") is False


def test_nabard_generic_download_pdf_and_excel_extraction_and_matching():
    expected_sha = hashlib.sha256(VALID_PDF_BYTES).hexdigest()

    def fake_send(method, url, **kwargs):
        resp = MagicMock()
        resp.url = url
        if url.endswith(".aspx") or "nabard-statistical-statements" in url and not url.endswith(".pdf") and ".pdf" not in url:
            resp.status_code = 200
            resp.headers = {"Content-Type": "text/html; charset=utf-8"}
            resp.content = NABARD_STYLE_HTML.encode("utf-8")
            resp.text = NABARD_STYLE_HTML
            return resp
        if "NASS25_Final.pdf" in url:
            resp.status_code = 200
            resp.headers = {"Content-Type": "application/pdf"}
            resp.content = VALID_PDF_BYTES
            return resp
        resp.status_code = 404
        resp.headers = {"Content-Type": "text/html"}
        resp.content = b"Not found"
        return resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=fake_send):
        eng = UniversalDiscoveryEngine(
            url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx?csrt=12345",
            mode="monitor_specific",
            target_publication="NABARD Annual Statistical Statements",
            table_name="State-wise RIDF Sanction and Disbursements",
        )
        res = eng.inspect()
        assert res.status == "SUCCESS"
        assert res.selected_candidate is not None
        assert res.selected_candidate.title == "NABARD Annual Statistical Statements 2024-25"
        assert res.selected_candidate.sha256 == expected_sha
        assert res.selected_candidate.validation_status == "VALID"


def test_invalid_pdf_html_response_and_unrelated_publication_rejected():
    html_fake_pdf = b"<!DOCTYPE html><html><body>Error 404</body></html>"

    def fake_send(method, url, **kwargs):
        resp = MagicMock()
        resp.url = url
        if ".pdf" in url:
            resp.status_code = 200
            resp.headers = {"Content-Type": "application/pdf"}
            resp.content = html_fake_pdf
            return resp
        resp.status_code = 200
        resp.headers = {"Content-Type": "text/html"}
        resp.content = NABARD_STYLE_HTML.encode("utf-8")
        resp.text = NABARD_STYLE_HTML
        return resp

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=fake_send):
        eng_bad_pdf = UniversalDiscoveryEngine(
            url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            mode="monitor_specific",
            target_publication="NABARD Annual Statistical Statements",
        )
        res_bad = eng_bad_pdf.inspect()
        assert res_bad.document_validated is False

        eng_unrel = UniversalDiscoveryEngine(
            url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            mode="monitor_specific",
            target_publication="Completely Unrelated Monetary Policy Survey",
        )
        res_unrel = eng_unrel.inspect()
        assert res_unrel.status == "TARGET_PUBLICATION_NOT_FOUND"


def test_tls_http403_and_http500_trigger_visible_browser_fallback():
    expected_sha = hashlib.sha256(VALID_PDF_BYTES).hexdigest()
    browser_ok = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_BROWSER_SUCCESS.value,
        "selected_candidate": {
            "id": "cand_browser_1",
            "title": "NABARD Annual Statistical Statements 2024-25",
            "document_url": "https://www.nabard.org/auth/writereaddata/File/NASS25_Final.pdf?csrt=999",
            "source_page_url": "https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            "format": "PDF",
            "file_size": len(VALID_PDF_BYTES),
            "sha256": expected_sha,
            "validation_status": "VALID",
            "discovery_method": "INTERACTIVE_BROWSER",
            "acquisition_method": "INTERACTIVE_BROWSER",
        },
        "candidates": [],
        "raw_content": VALID_PDF_BYTES,
        "sha256": expected_sha,
        "reporting_period": "2024-25",
        "diagnostics": [],
    }

    # 1. TLS certificate failure -> browser fallback succeeds
    with patch(
        "scrapers.universal_discovery.UniversalDiscoveryEngine.inspect",
        side_effect=SSLCertificateVerificationFailure(
            "SSL_CERTIFICATE_FAILURE: unable to get local issuer certificate",
            url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            certificate_error="unable to get local issuer certificate",
            attempted_bundles=["certifi"],
        ),
    ), patch(
        "services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire",
        return_value=browser_ok,
    ):
        res_tls = OnboardingService().inspect_url(
            url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            mode="monitor_specific",
            target_publication="NABARD Annual Statistical Statements",
            organization="NABARD",
        )
        assert res_tls.status == "SUCCESS"
        assert res_tls.selected_candidate.sha256 == expected_sha

    # 2. HTTP 403 / 500 -> browser fallback succeeds
    for code in (403, 500):
        stage1_fail = MagicMock(
            status="ACCESS_DENIED" if code == 403 else "FAILED",
            http_status=code,
            candidates=[],
            selected_candidate=None,
            document_validated=False,
            matching_explanation=f"HTTP {code}",
            diagnostics=[],
            urls_403=["https://www.nabard.org/nabard-statistical-statements-2024-25.aspx"] if code == 403 else [],
        )
        with patch(
            "scrapers.universal_discovery.UniversalDiscoveryEngine.inspect",
            return_value=stage1_fail,
        ), patch(
            "services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire",
            return_value=browser_ok,
        ):
            res_http = OnboardingService().inspect_url(
                url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
                mode="monitor_specific",
                target_publication="NABARD Annual Statistical Statements",
                organization="NABARD",
            )
            assert res_http.status == "SUCCESS"
            assert res_http.selected_candidate.sha256 == expected_sha


def test_baseline_preserved_when_all_methods_fail(tmp_path):
    db_path = tmp_path / "test_nabard_fail.db"
    engine = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    prev_sha = "1" * 64

    with SessionLocal() as db:
        src = Source(
            source_name="NABARD",
            organization="NABARD",
            source_url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            publication_name="NABARD Annual Statistical Statements",
            frequency="DAILY",
        )
        db.add(src)
        db.flush()
        tbl = HBSTable(
            table_number="095",
            table_name="State-wise RIDF Sanction and Disbursements",
            organization="NABARD",
            website_url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            monitoring_endpoint_url="https://www.nabard.org/nabard-statistical-statements-2024-25.aspx",
            publication_title="NABARD Annual Statistical Statements",
            publication_target="NABARD Annual Statistical Statements",
            frequency="DAILY",
            source_id=src.id,
            current_hash=prev_sha,
        )
        db.add(tbl)
        db.commit()

        ms = MonitorService(db)
        with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=RuntimeError("All HTTP failed")), \
             patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", return_value=b""), \
             patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value={"success": False, "status": "MONITORING_FAILED", "error": "Browser failed", "candidates": [], "diagnostics": []}):
            ms.monitor_hbs_table(tbl, source=src, force_check=True)
        db.refresh(tbl)
        assert tbl.current_hash == prev_sha
