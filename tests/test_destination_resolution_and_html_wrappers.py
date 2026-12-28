"""Comprehensive regression tests for HTML wrappers, destination resolution, artifact classification,
Open Source / monitoring URL parity, Table 090 PDF content matching, and false ACCESS_RESTRICTED prevention."""

from __future__ import annotations

import hashlib
import io
from types import SimpleNamespace
import uuid
from unittest.mock import MagicMock, patch

import openpyxl
import pytest
from pypdf import PdfWriter
from sqlalchemy.orm import Session

from database.models import (
    DiscoveryStageStatus,
    HBSTable,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.dashboard_scraper import validate_artifact_bytes as dashboard_validate_artifact_bytes
from scrapers.publication_listing_scraper import (
    PublicationMetadata,
    validate_document_artifact,
)
from scrapers.source_access import SourceAccessResult
from services.artifact_validation_service import ArtifactValidationService
from services.comparison_service import ComparisonService
from services.interactive_browser_service import (
    DiscoveredCandidate,
    InteractiveBrowserSession,
    InteractiveSessionWorker,
)
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from services.source_destination_service import (
    DestinationOutcome,
    HtmlPageKind,
    SourceDestinationResolver,
    classify_html_response,
    has_genuine_access_restriction,
    is_opaque_document_title,
    resolve_authoritative_source_url,
    sniff_artifact_format,
)
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator


def _make_pdf_bytes_with_text(title: str = "", pages_text: list[str] | None = None) -> bytes:
    """Create a real valid PDF containing optional metadata title and searchable page text."""
    import fitz

    doc = fitz.open()
    try:
        texts = pages_text if pages_text is not None else [title or "Sample PDF document"]
        for t in texts:
            pg = doc.new_page(width=612, height=792)
            if t:
                pg.insert_text((72, 72), t, fontsize=11)
        if title:
            doc.set_metadata({"title": title})
        return doc.tobytes()
    finally:
        doc.close()


def _make_xlsx_bytes() -> bytes:
    buf = io.BytesIO()
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Meat Production"
    ws.append(["State", "2024-25", "2025-26"])
    ws.append(["Andhra Pradesh", 100.5, 108.2])
    ws.append(["Maharashtra", 95.1, 101.4])
    wb.save(buf)
    return buf.getvalue()


def _fake_resp(
    url: str,
    status_code: int = 200,
    content: bytes = b"",
    content_type: str = "text/html",
    history: list | None = None,
    content_disposition: str = "",
) -> SimpleNamespace:
    headers = {"Content-Type": content_type}
    if content_disposition:
        headers["Content-Disposition"] = content_disposition
    return SimpleNamespace(
        url=url,
        status_code=status_code,
        content=content,
        headers=headers,
        history=history or [],
    )


def _seed_table(
    db: Session,
    *,
    table_number: str = "090",
    website_url: str = "https://www.dahd.gov.in/documents/publications?page=1",
    endpoint_url: str = "https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf",
    publication_title: str = "Basic Animal Husbandry Statistics",
    baseline_hash: str | None = None,
) -> HBSTable:
    suf = uuid.uuid4().hex[:6]
    src = Source(
        source_name=f"DAHD_{suf}",
        publication_name=publication_title,
        organization="Department of Animal Husbandry and Dairying",
        source_url=website_url,
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number=f"{table_number}_{suf}",
        table_name="State-wise Meat Production",
        organization="Department of Animal Husbandry and Dairying",
        website_url=website_url,
        monitoring_endpoint_url=endpoint_url,
        publication_title=publication_title,
        publication_target=publication_title,
        publication_section="Active",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
        current_hash=baseline_hash,
    )
    tbl.source = src
    db.add(tbl)
    db.commit()
    db.refresh(tbl)
    return tbl


def test_01_html_landing_page_linking_to_valid_pdf() -> None:
    """1. HTML landing page containing a publication-specific PDF link resolves to PDF bytes and PDF SHA-256."""
    listing_url = "https://www.dahd.gov.in/documents/publications?page=1"
    pdf_url = "https://www.dahd.gov.in/static/uploads/2026/11/bahs2026.pdf"
    pdf_bytes = _make_pdf_bytes_with_text(
        pages_text=["Basic Animal Husbandry Statistics – 2026\nTable 57: State-wise Meat Production"]
    )
    html = (
        b"<!DOCTYPE html><html><body>"
        b"<div class='card'><span>Basic Animal Husbandry Statistics \xe2\x80\x93 2026</span>"
        b"<a href='/static/uploads/2026/11/bahs2026.pdf' aria-label='View Basic Animal Husbandry Statistics 2026 PDF'>VIEW</a>"
        b"</div></body></html>"
    )
    responses = {
        listing_url: _fake_resp(listing_url, 200, html, "text/html; charset=utf-8"),
        pdf_url: _fake_resp(pdf_url, 200, pdf_bytes, "application/pdf"),
    }
    resolver = SourceDestinationResolver(http_getter=lambda u: responses[u], resolve_dns=False)
    res = resolver.resolve(
        listing_url,
        publication_title="Basic Animal Husbandry Statistics",
        allow_browser_fallback=False,
    )
    assert res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert res.artifact_type == "PDF"
    assert res.content_type == "application/pdf"
    assert res.final_url == pdf_url
    assert res.sha256 == hashlib.sha256(pdf_bytes).hexdigest()
    assert res.sha256 != hashlib.sha256(html).hexdigest()


def test_02_html_page_redirecting_to_pdf() -> None:
    """2. HTTP redirect chain from HTML/wrapper endpoint to final PDF records full chain and PDF hash."""
    start_url = "https://portal.gov.in/latest-report"
    final_pdf_url = "https://cdn.gov.in/files/report_2026.pdf"
    pdf_bytes = _make_pdf_bytes_with_text(pages_text=["Basic Animal Husbandry Statistics 2026"])
    hop = SimpleNamespace(status_code=302, url=start_url, headers={"Location": final_pdf_url})
    resolver = SourceDestinationResolver(
        http_getter=lambda u: _fake_resp(final_pdf_url, 200, pdf_bytes, "application/pdf", history=[hop]),
        resolve_dns=False,
    )
    res = resolver.resolve(start_url, publication_title="Basic Animal Husbandry Statistics", allow_browser_fallback=False)
    assert res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert res.final_url == final_pdf_url
    assert len(res.redirect_chain) == 2
    assert res.redirect_chain[0]["status"] == 302
    assert res.artifact_type == "PDF"
    assert res.sha256 == hashlib.sha256(pdf_bytes).hexdigest()


def test_03_js_view_button_opening_pdf_in_new_tab() -> None:
    """3. JavaScript View button opening PDF in a new tab resolves via shared browser fallback."""
    page_url = "https://portal.gov.in/publications"
    pdf_url = "https://portal.gov.in/static/bahs_2026.pdf"
    pdf_bytes = _make_pdf_bytes_with_text(pages_text=["Basic Animal Husbandry Statistics 2026"])
    spa_html = b"<!DOCTYPE html><html><body><div id='root'></div><button>VIEW</button></body></html>"

    fake_mgr = MagicMock()
    fake_mgr.auto_discover_and_acquire.return_value = {
        "success": True,
        "status": "INTERACTIVE_DISCOVERY_SUCCESS",
        "http_status": 200,
        "raw_content": pdf_bytes,
        "document_url": pdf_url,
        "artifact_type": "PDF",
        "selected_candidate": {"title": "Basic Animal Husbandry Statistics – 2026", "document_url": pdf_url},
        "diagnostics": [],
    }
    resolver = SourceDestinationResolver(
        http_getter=lambda u: _fake_resp(page_url, 200, spa_html, "text/html"),
        browser_manager=fake_mgr,
        resolve_dns=False,
    )
    res = resolver.resolve(page_url, publication_title="Basic Animal Husbandry Statistics", allow_browser_fallback=True)
    assert res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert res.used_browser is True
    assert res.final_url == pdf_url
    assert res.artifact_type == "PDF"
    assert res.sha256 == hashlib.sha256(pdf_bytes).hexdigest()


def test_04_pdf_embedded_in_viewer() -> None:
    """4. HTML page embedding a PDF via iframe/object is classified as DOCUMENT_VIEWER and resolves the PDF."""
    viewer_url = "https://portal.gov.in/view/bahs"
    pdf_url = "https://portal.gov.in/files/bahs_embedded.pdf"
    pdf_bytes = _make_pdf_bytes_with_text(pages_text=["Basic Animal Husbandry Statistics 2026"])
    viewer_html = b"<!DOCTYPE html><html><body><iframe src='/files/bahs_embedded.pdf'></iframe></body></html>"
    assert classify_html_response(viewer_html, url=viewer_url) == HtmlPageKind.DOCUMENT_VIEWER

    responses = {
        viewer_url: _fake_resp(viewer_url, 200, viewer_html, "text/html"),
        pdf_url: _fake_resp(pdf_url, 200, pdf_bytes, "application/pdf"),
    }
    resolver = SourceDestinationResolver(http_getter=lambda u: responses[u], resolve_dns=False)
    res = resolver.resolve(viewer_url, publication_title="Basic Animal Husbandry Statistics", allow_browser_fallback=False)
    assert res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert res.artifact_type == "PDF"
    assert res.final_url == pdf_url
    assert res.sha256 == hashlib.sha256(pdf_bytes).hexdigest()


def test_05_html_response_with_publication_specific_download_button() -> None:
    """5. HTML response with a publication-specific download link/aria-label matches target and acquires PDF."""
    listing_url = "https://portal.gov.in/stats"
    wrong_url = "https://portal.gov.in/files/annual_report.pdf"
    right_url = "https://portal.gov.in/files/bahs_download.pdf"
    right_pdf = _make_pdf_bytes_with_text(pages_text=["Basic Animal Husbandry Statistics 2026"])
    html = (
        b"<!DOCTYPE html><html><body>"
        b"<div class='item'><h3>Annual Report 2026</h3><a href='/files/annual_report.pdf'>Download</a></div>"
        b"<div class='item'><h3>Basic Animal Husbandry Statistics - 2026</h3>"
        b"<a href='/files/bahs_download.pdf' aria-label='Download Basic Animal Husbandry Statistics'>Download</a></div>"
        b"</body></html>"
    )
    responses = {
        listing_url: _fake_resp(listing_url, 200, html, "text/html"),
        right_url: _fake_resp(right_url, 200, right_pdf, "application/pdf"),
    }
    resolver = SourceDestinationResolver(http_getter=lambda u: responses[u], resolve_dns=False)
    res = resolver.resolve(listing_url, publication_title="Basic Animal Husbandry Statistics", allow_browser_fallback=False)
    assert res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert res.final_url == right_url
    assert res.final_url != wrong_url
    assert res.sha256 == hashlib.sha256(right_pdf).hexdigest()


def test_06_final_destination_returning_xlsx() -> None:
    """6. Final destination returning an XLSX file is classified as XLSX and hashed correctly."""
    url = "https://portal.gov.in/download/meat_stats.xlsx"
    xlsx_bytes = _make_xlsx_bytes()
    resolver = SourceDestinationResolver(
        http_getter=lambda u: _fake_resp(url, 200, xlsx_bytes, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        resolve_dns=False,
    )
    res = resolver.resolve(url, allow_browser_fallback=False)
    assert res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert res.artifact_type == "XLSX"
    assert res.sha256 == hashlib.sha256(xlsx_bytes).hexdigest()


def test_07_final_destination_returning_csv() -> None:
    """7. Final destination returning a CSV file is classified as CSV and hashed correctly."""
    url = "https://portal.gov.in/download/meat_stats.csv"
    csv_bytes = b"State,Year,Production\nAndhra Pradesh,2026,108.2\nMaharashtra,2026,101.4\n"
    resolver = SourceDestinationResolver(
        http_getter=lambda u: _fake_resp(url, 200, csv_bytes, "text/csv"),
        resolve_dns=False,
    )
    res = resolver.resolve(url, allow_browser_fallback=False)
    assert res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
    assert res.artifact_type == "CSV"
    assert res.sha256 == hashlib.sha256(csv_bytes).hexdigest()


def test_08_html_error_page_labelled_as_pdf_rejected_and_stale_html_mime_on_real_pdf_accepted() -> None:
    """8. HTML error page disguised as PDF is rejected; genuine %PDF bytes with stale text/html mime are accepted."""
    html_err = b"<!DOCTYPE html><html><head><title>404 Not Found</title></head><body><h1>404 Not Found</h1></body></html>"
    ok_err, fmt_err, _ = validate_document_artifact(html_err, mime_type="application/pdf", filename="report.pdf")
    assert ok_err is False
    assert fmt_err == "HTML"

    # Reverse case (Table 011 bug): real %PDF- bytes carrying stale Content-Type: text/html
    real_pdf = _make_pdf_bytes_with_text(pages_text=["SRS Bulletin 2024 Volume 59"])
    ok_pdf, fmt_pdf, _ = validate_document_artifact(real_pdf, mime_type="text/html", filename="SRS_Bulletin.pdf")
    assert ok_pdf is True
    assert fmt_pdf == "PDF"

    ok_dash, fmt_dash, _ = dashboard_validate_artifact_bytes(real_pdf, mime_type="text/html", filename="SRS_Bulletin.pdf")
    assert ok_dash is True
    assert fmt_dash == "PDF"

    sniff_fmt, sniff_ct = sniff_artifact_format(real_pdf, mime_type="text/html", filename="SRS_Bulletin.pdf")
    assert sniff_fmt == "PDF"
    assert sniff_ct == "application/pdf"


def test_09_publication_title_differs_only_by_year_suffix() -> None:
    """9. 'Basic Animal Husbandry Statistics' matches 'Basic Animal Husbandry Statistics – 2026' without matching unrelated reports."""
    from scrapers.discovery import PublicationFamilyMatcher

    m_ok = PublicationFamilyMatcher.match_candidate(
        "Basic Animal Husbandry Statistics",
        "Basic Animal Husbandry Statistics – 2026",
        "https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf",
    )
    assert m_ok.is_match is True

    m_bad = PublicationFamilyMatcher.match_candidate(
        "Basic Animal Husbandry Statistics",
        "Annual Report of Ministry of Fisheries 2026",
        "https://www.dahd.gov.in/static/uploads/2026/11/annual_report.pdf",
    )
    assert m_bad.is_match is False


def test_10_open_source_and_monitoring_resolve_same_url(db_session: Session) -> None:
    """10. Open Source and TwoStageDiscoveryOrchestrator share resolve_authoritative_source_url()."""
    tbl = _seed_table(
        db_session,
        website_url="https://www.dahd.gov.in/documents/publications?page=1",
        endpoint_url="https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf",
    )
    auth_url = resolve_authoritative_source_url(tbl, tbl.source)
    assert auth_url == "https://www.dahd.gov.in/documents/publications?page=1"

    captured_urls: list[str] = []
    fake_mgr = MagicMock()

    def _capture(**kwargs):
        captured_urls.append(kwargs["url"])
        return {
            "success": False,
            "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
            "error": "No matching publication found after inspecting 1 accessible page(s).",
            "http_status": 200,
            "failure_reason": "TARGET_PUBLICATION_NOT_FOUND",
            "candidates": [],
            "diagnostics": [],
        }

    fake_mgr.auto_discover_and_acquire.side_effect = _capture
    fake_sam = MagicMock()
    fake_sam.access_source.side_effect = RuntimeError("HTTP 403 Forbidden")

    orch = TwoStageDiscoveryOrchestrator.get_instance()
    with patch("services.interactive_browser_service.InteractiveBrowserManager.get_instance", return_value=fake_mgr):
        res = orch.execute_two_stage_discovery(
            table=tbl, source=tbl.source, previous_metadata=None, source_access_manager=fake_sam
        )

    assert captured_urls == [auth_url]
    assert res.final_classification == "TARGET_PUBLICATION_NOT_FOUND"
    assert res.final_classification != "ACCESS_RESTRICTED"


def test_11_publication_title_only_inside_pdf_content_and_target_table() -> None:
    """11. Hash-named PDF whose title and Table 57/59 content exist only inside the PDF passes content matching."""
    hash_url = "https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf"
    assert is_opaque_document_title("627af9e2afb6583034a481ae819901d7.pdf", hash_url) is True

    # Put front matter on pages 1-2 (no title on cover) and publication/table on pages 3-4
    pdf_bytes = _make_pdf_bytes_with_text(
        title="",
        pages_text=[
            "Government of India",
            "Ministry of Fisheries, Animal Husbandry and Dairying",
            "Basic Animal Husbandry Statistics – 2026\nStatistical Tables",
            "Table 57: State-wise Estimates of Meat Production\nTable 59(A) State-wise and Species-wise Meat Production",
        ],
    )
    match = ArtifactValidationService.match_document_content_to_target(
        pdf_bytes,
        "PDF",
        expected_publication="Basic Animal Husbandry Statistics",
        target_table="State-wise Meat Production",
        source_url=hash_url,
    )
    assert match["publication_matched"] is True
    assert match["target_matched"] is True
    assert 3 in match["publication_pages"]
    assert 4 in match["target_pages"]
    assert match["detected_year"] == 2026


def test_12_access_restriction_only_when_genuine(db_session: Session) -> None:
    """12. Missing title on HTTP 200 is NOT ACCESS_RESTRICTED; real HTTP 403 / challenge IS ACCESS_RESTRICTED."""
    assert has_genuine_access_restriction(http_status=200, html_text="<html><body>No results</body></html>") is False
    assert has_genuine_access_restriction(http_status=403) is True
    assert has_genuine_access_restriction(http_status=401) is True
    assert has_genuine_access_restriction(
        http_status=200, html_text="<html><title>Access Denied</title><body>403 Forbidden</body></html>"
    ) is True

    baseline = "c" * 64
    tbl = _seed_table(db_session, baseline_hash=baseline)
    svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(spec=NotificationService),
    )

    # Simulate Stage 1 returning HTTP 403/ACCESS_RESTRICTED while Stage 2 loads HTTP 200 and finds no matching title
    fake_mgr = MagicMock()
    fake_mgr.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
        "error": "No matching publication found for 'Basic Animal Husbandry Statistics' after inspecting 1 accessible page(s).",
        "http_status": 200,
        "failure_reason": "TARGET_PUBLICATION_NOT_FOUND",
        "candidates": [],
        "diagnostics": [],
    }
    with patch.object(svc.source_access_manager, "access_source", side_effect=RuntimeError("HTTP 403 Forbidden")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.get_instance", return_value=fake_mgr):
        mres = svc.monitor_hbs_table(tbl, tbl.source)

    db_session.refresh(tbl)
    assert tbl.current_hash == baseline
    assert mres.comparison_result is not None
    assert mres.comparison_result.status != MonitoringStatus.ACCESS_RESTRICTED
    assert mres.comparison_result.status != MonitoringStatus.NO_NEW_DATA


def test_13_wrong_document_rejected_without_replacing_baseline(db_session: Session) -> None:
    """13. A valid PDF belonging to a different publication is rejected and leaves baseline unchanged."""
    baseline = "d" * 64
    tbl = _seed_table(db_session, baseline_hash=baseline)
    wrong_pdf = _make_pdf_bytes_with_text(
        title="Annual Report of Textiles Ministry 2026",
        pages_text=["Cotton Production and Textile Exports 2026"],
    )
    res = ArtifactValidationService.verify_acquisition_integrity(
        wrong_pdf,
        mime_type="application/pdf",
        filename="textiles_2026.pdf",
        http_status=200,
        expected_title="Basic Animal Husbandry Statistics",
        candidate_title="Annual Report of Textiles Ministry 2026",
        source_url="https://example.gov.in/textiles_2026.pdf",
    )
    assert res.verification_status != "VALIDATED"
    assert res.valid is False

    # Verify via MonitorService that baseline is preserved when wrong PDF is returned
    svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(spec=NotificationService),
    )
    fake_access = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="DAHD",
            publication_title="Annual Report of Textiles Ministry 2026",
            publication_url="https://example.gov.in/textiles_2026.pdf",
            document_url="https://example.gov.in/textiles_2026.pdf",
            http_status=200,
            content_type="application/pdf",
            file_name="textiles_2026.pdf",
            file_hash=hashlib.sha256(wrong_pdf).hexdigest(),
        ),
        raw_content=wrong_pdf,
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
        error_message=None,
    )
    with patch.object(svc.source_access_manager, "access_source", return_value=fake_access):
        mres = svc.monitor_hbs_table(tbl, tbl.source)

    db_session.refresh(tbl)
    assert tbl.current_hash == baseline
    assert mres.comparison_result is not None
    assert mres.comparison_result.status != MonitoringStatus.NO_NEW_DATA
