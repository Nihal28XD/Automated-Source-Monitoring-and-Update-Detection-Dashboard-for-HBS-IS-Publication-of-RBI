"""Deterministic regression tests for first-time automated acquisition and interactive browser recovery."""

from __future__ import annotations

import hashlib
import html
import io
import json
import zipfile
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base, HBSTable, MonitoringState, Source, UpdateFrequency
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionError,
    InteractiveSessionState,
)
from services.onboarding_service import OnboardingService


VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
VALID_PDF_SHA = hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def _make_valid_xlsx_bytes() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>')
        zf.writestr("xl/workbook.xml", '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
    return buf.getvalue()


VALID_XLSX_BYTES = _make_valid_xlsx_bytes()
VALID_XLSX_SHA = hashlib.sha256(VALID_XLSX_BYTES).hexdigest()


def _mock_http_response(status_code=200, content=b"", headers=None, url="https://example.gov.in/"):
    hdrs = {"Content-Type": "text/html; charset=utf-8"}
    if headers:
        hdrs.update(headers)
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    resp.headers = hdrs
    resp.url = url
    resp.text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content)
    resp.iter_content = MagicMock(return_value=[content])
    resp.close = MagicMock()
    return resp


def test_direct_pdf_and_xlsx_acquisition():
    for url, payload, hdrs, expected_fmt, expected_sha in [
        ("https://rbi.org.in/reports/cpi_2026.pdf", VALID_PDF_BYTES, {"Content-Type": "application/pdf"}, "PDF", VALID_PDF_SHA),
        ("https://rbi.org.in/reports/cpi_2026.xlsx", VALID_XLSX_BYTES, {"Content-Type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}, "XLSX", VALID_XLSX_SHA),
    ]:
        mock_client = MagicMock()
        mock_client.send_request.return_value = _mock_http_response(200, payload, hdrs, url=url)
        eng = UniversalDiscoveryEngine(
            url=url,
            target_publication="Consumer Price Index",
            mode="monitor_specific",
            resolve_dns=False,
            http_client=mock_client,
        )
        res = eng.inspect()
        assert res.status == "SUCCESS"
        assert res.document_validated is True
        assert res.selected_candidate is not None
        assert res.selected_candidate.format == expected_fmt
        assert res.selected_candidate.sha256 == expected_sha


def test_static_html_and_wrong_candidate_rejection():
    html_body = b"""
    <html><head><title>Publications</title></head><body>
      <a href="/docs/faq_glossary_2026.pdf">Frequently Asked Questions and Glossary 2026</a>
      <a href="/docs/cpi_rural_urban_2026.pdf">Consumer Price Index - Rural, Urban, Combined (October 2026)</a>
    </body></html>
    """
    mock_client = MagicMock()

    def send_req(method, req_url, **kwargs):
        if req_url.endswith("cpi_rural_urban_2026.pdf"):
            return _mock_http_response(200, VALID_PDF_BYTES, {"Content-Type": "application/pdf"}, url=req_url)
        return _mock_http_response(200, html_body, url=req_url)

    mock_client.send_request.side_effect = send_req
    eng = UniversalDiscoveryEngine(
        url="https://mospi.gov.in/publications",
        target_publication="Consumer Price Index - Rural, Urban, Combined",
        mode="monitor_specific",
        resolve_dns=False,
        http_client=mock_client,
    )
    res = eng.inspect()
    assert res.status == "SUCCESS"
    assert res.selected_candidate is not None
    assert "Consumer Price Index" in res.selected_candidate.title
    assert res.selected_candidate.sha256 == VALID_PDF_SHA

    # Now request an unrelated publication that does not exist -> must reject, not pick FAQ or CPI
    eng_miss = UniversalDiscoveryEngine(
        url="https://mospi.gov.in/publications",
        target_publication="Annual Survey of Industries Factory Output",
        mode="monitor_specific",
        resolve_dns=False,
        http_client=mock_client,
    )
    with patch.object(eng_miss, "_discover_via_playwright", return_value=([], "Publications", None, {"http_status": 200, "navigated": True})):
        res_miss = eng_miss.inspect()
    assert res_miss.status in ("TARGET_PUBLICATION_NOT_FOUND", "NO_PUBLICATIONS_FOUND")
    assert res_miss.selected_candidate is None


def test_http_403_404_500_and_invalid_document():
    for code in (403, 404, 500):
        mock_client = MagicMock()
        mock_client.send_request.return_value = _mock_http_response(code, b"Error", url="https://example.gov.in/data")
        eng = UniversalDiscoveryEngine(
            url="https://example.gov.in/data",
            target_publication="CPI Report",
            mode="monitor_specific",
            resolve_dns=False,
            http_client=mock_client,
        )
        with patch.object(eng, "_discover_via_playwright", return_value=([], "", f"HTTP {code}", {"http_status": code})):
            res = eng.inspect()
        assert res.status in ("ACCESS_DENIED", "FAILED", "NO_PUBLICATIONS_FOUND")
        assert res.document_validated is False

    # Invalid PDF (HTML shell served at .pdf URL)
    mock_bad = MagicMock()
    mock_bad.send_request.return_value = _mock_http_response(200, b"<html><body>Not a PDF</body></html>", {"Content-Type": "text/html"}, url="https://example.gov.in/fake.pdf")
    with patch("services.onboarding_service.OnboardingService.validate_candidate_document") as _:
        pass
    eng_bad = UniversalDiscoveryEngine(
        url="https://example.gov.in/fake.pdf",
        target_publication="Fake PDF",
        mode="monitor_specific",
        resolve_dns=False,
        http_client=mock_bad,
    )
    with patch.object(eng_bad, "_discover_via_playwright", return_value=([], "Fake", None, {"http_status": 200, "navigated": True})):
        res_bad = eng_bad.inspect()
    assert res_bad.document_validated is False


def test_interactive_browser_download_network_artifact_and_tab_close():
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess-test-1",
        initial_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
        target_publication="Consumer Price Index - Rural, Urban, Combined",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        current_url="https://data.rbi.org.in/BOE/OpenDocument/opendoc/openDocument.jsp?logonSuccessful=true",
        page_title="Consumer Price Index - Rural, Urban, Combined",
        resolve_dns=False,
    )
    # Simulate captured network PDF response (e.g. inline PDF or export response)
    pdf_url = "https://data.rbi.org.in/BOE/OpenDocument/export/cpi_oct_2026.pdf"
    sess.captured_response_artifacts[pdf_url] = {
        "id": f"resp-{VALID_PDF_SHA[:10]}",
        "url": pdf_url,
        "filename": "cpi_oct_2026.pdf",
        "content_type": "application/pdf",
        "file_size": len(VALID_PDF_BYTES),
        "sha256": VALID_PDF_SHA,
        "artifact_type": "PDF",
        "is_valid": True,
        "error": None,
    }
    mgr._sessions[sess.session_id] = sess

    # Fake worker returning frame-aware DOM with PDF viewer
    fake_worker = MagicMock()
    fake_worker.is_alive.return_value = True
    fake_worker.browser_crashed = False
    fake_worker.page_closed_unexpectedly = False
    fake_worker.submit.return_value = {
        "closed": False,
        "crashed": False,
        "elements": [],
        "spa_clickables": [],
        "headings": [],
        "pagination_links": [],
        "has_challenge": False,
        "has_pdf_viewer": True,
    }
    mgr._workers[sess.session_id] = fake_worker

    insp = mgr.inspect_current_page(sess.session_id, auto_acquire=True)
    assert insp["candidates_found"] == 1
    assert insp["selected_candidate"] is not None
    assert insp["selected_candidate"]["sha256"] == VALID_PDF_SHA
    assert insp["selected_candidate"]["validation_status"] == "VALID"
    assert insp["inspection_diagnostic"] == "ARTIFACT_VALIDATED"
    assert insp["last_inspection_at"] is not None

    # validate_candidate should resolve directly from captured_response_artifacts without network refetch
    val = mgr.validate_candidate(sess.session_id, pdf_url, "Consumer Price Index - Rural, Urban, Combined")
    assert val["valid"] is True
    assert val["sha256"] == VALID_PDF_SHA


def test_interactive_browser_lost_session_and_baseline_preservation():
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess-crash-1",
        initial_url="https://example.gov.in/",
        target_publication="CPI",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        resolve_dns=False,
    )
    mgr._sessions[sess.session_id] = sess
    dead_worker = MagicMock()
    dead_worker.is_alive.return_value = False
    dead_worker.browser_crashed = True
    dead_worker.page_closed_unexpectedly = False
    mgr._workers[sess.session_id] = dead_worker

    with pytest.raises(InteractiveSessionError) as exc_info:
        mgr.inspect_current_page(sess.session_id)
    assert exc_info.value.failure_reason == "BROWSER_CRASHED"

    # Verify DB baseline preservation when saving invalid candidate
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    src = Source(source_name="DBIE", source_url="https://data.rbi.org.in/DBIE/", organization="DBIE", publication_name="DBIE Publications", frequency=UpdateFrequency.MONTHLY)
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="999",
        table_name="Test CPI",
        organization="DBIE",
        website_url="https://data.rbi.org.in/DBIE/",
        monitoring_endpoint_url="https://data.rbi.org.in/DBIE/old.pdf",
        publication_target="Consumer Price Index",
        current_hash=VALID_PDF_SHA,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    ms = MonitoringState(table_id=tbl.id, table_number="999", current_sha256=VALID_PDF_SHA)
    db.add(ms)
    db.commit()

    ok, msg, _ = OnboardingService.save_onboarded_table(
        session=db,
        config={
            "table_id": tbl.id,
            "is_reconfiguration": True,
            "table_number": "999",
            "table_name": "Test CPI",
            "organization": "DBIE",
            "source_url": "https://data.rbi.org.in/DBIE/",
        },
        initial_snapshot={
            "title": "Invalid HTML",
            "document_url": "https://data.rbi.org.in/DBIE/bad.html",
            "format": "HTML",
            "validation_status": "INVALID",
            "sha256": None,
        },
    )
    assert ok is False
    # Fresh session check: existing valid hash is preserved
    db_fresh = Session()
    ms_fresh = db_fresh.query(MonitoringState).filter(MonitoringState.table_number == "999").first()
    assert ms_fresh is not None
    assert ms_fresh.current_sha256 == VALID_PDF_SHA
    db.close()
    db_fresh.close()
