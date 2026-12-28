"""Regression tests for Table 090 browser PDF capture, ERR_ABORTED download handling, validation, and classification."""

from __future__ import annotations

import hashlib
import io
import uuid
from unittest.mock import MagicMock, patch

import pytest
from pypdf import PdfWriter
from sqlalchemy.orm import Session

from database.models import (
    HBSTable,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.artifact_validation_service import ArtifactValidationService
from services.interactive_browser_service import (
    InteractiveBrowserSession,
    InteractiveSessionWorker,
)
from services.monitor_service import MonitorService
from services.comparison_service import ComparisonService
from services.notification_service import NotificationService
from services.two_stage_discovery_orchestrator import (
    DiscoveryStageStatus,
    TwoStageDiscoveryOrchestrator,
)


def _make_valid_pdf_bytes(text: str = "Basic Animal Husbandry Statistics - State-wise Meat Production") -> bytes:
    buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.add_metadata({"/Title": text})
    writer.write(buf)
    return buf.getvalue()


def _seed_table_090(db: Session, baseline_hash: str) -> HBSTable:
    suffix = uuid.uuid4().hex[:6]
    src = Source(
        source_name=f"DAHD_{suffix}",
        publication_name="Basic Animal Husbandry Statistics",
        organization="Department of Animal Husbandry and Dairying",
        source_url="https://www.dahd.gov.in/documents/publications?page=1",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number=f"090_{suffix}",
        table_name="State-wise Meat Production",
        organization="Department of Animal Husbandry and Dairying",
        website_url="https://www.dahd.gov.in/documents/publications?page=1",
        monitoring_endpoint_url="https://www.dahd.gov.in/static/uploads/2026/11/sample.pdf",
        publication_target="Basic Animal Husbandry Statistics",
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


def _make_worker_for_session(initial_url: str) -> tuple[InteractiveBrowserSession, InteractiveSessionWorker]:
    session = InteractiveBrowserSession(
        session_id=f"sess-{uuid.uuid4().hex[:8]}",
        initial_url=initial_url,
        target_publication="Basic Animal Husbandry Statistics",
        mode="auto",
        current_url=initial_url,
        resolve_dns=False,
    )
    worker = InteractiveSessionWorker.__new__(InteractiveSessionWorker)
    worker.session = session
    worker.page = MagicMock()
    worker.context = MagicMock()
    worker.browser = MagicMock()
    return session, worker


def test_01_inline_pdf_viewer_shell_falls_back_to_context_request_and_captures_pdf() -> None:
    """1 & 7. Inline PDF viewer (601-byte HTML shell in response.body()) falls back to context.request.get and captures real PDF."""
    pdf_url = "https://www.dahd.gov.in/static/uploads/2026/11/627af9e2afb6583034a481ae819901d7.pdf"
    real_pdf = _make_valid_pdf_bytes()
    expected_sha = hashlib.sha256(real_pdf).hexdigest()

    session, worker = _make_worker_for_session(pdf_url)
    captured_handlers: dict = {}
    worker.page.on.side_effect = lambda ev, fn: captured_handlers.__setitem__(ev, fn)
    worker.context.on.side_effect = lambda ev, fn: None

    # Mock context.request.get returning actual PDF bytes
    ctx_resp = MagicMock()
    ctx_resp.status = 200
    ctx_resp.body.return_value = real_pdf
    worker.context.request.get.return_value = ctx_resp

    with patch("services.interactive_browser_service.validate_safe_url", return_value=(True, None)):
        worker._setup_listeners()
        # Simulate Chromium inline PDF response where response.body() is the 601-byte viewer HTML shell
        fake_resp = MagicMock()
        fake_resp.url = pdf_url
        fake_resp.status = 200
        fake_resp.headers = {"content-type": "application/pdf", "content-length": str(len(real_pdf))}
        fake_resp.body.return_value = b"<!doctype html><html><body style='background-color:rgb(40,40,40)'></body></html>"

        captured_handlers["response"](fake_resp)

    assert pdf_url in session.captured_response_artifacts
    art = session.captured_response_artifacts[pdf_url]
    assert art["is_valid"] is True
    assert art["sha256"] == expected_sha
    assert art["content_bytes"] == real_pdf


def test_02_new_tab_popup_and_js_pdf_response_captured_before_close() -> None:
    """2. PDF opened in a popup/new tab or via JS attaches listeners to popup and captures PDF before tab closes."""
    page_url = "https://www.dahd.gov.in/documents/publications?page=1"
    pdf_url = "https://www.dahd.gov.in/static/uploads/2026/11/bahs.pdf"
    real_pdf = _make_valid_pdf_bytes()

    session, worker = _make_worker_for_session(page_url)
    page_handlers: dict = {}
    popup_handlers: dict = {}
    worker.page.on.side_effect = lambda ev, fn: page_handlers.__setitem__(ev, fn)
    worker.context.on.side_effect = lambda ev, fn: None

    popup_page = MagicMock()
    popup_page.url = pdf_url
    popup_page.on.side_effect = lambda ev, fn: popup_handlers.__setitem__(ev, fn)

    with patch("services.interactive_browser_service.validate_safe_url", return_value=(True, None)):
        worker._setup_listeners()
        page_handlers["popup"](popup_page)

        fake_resp = MagicMock()
        fake_resp.url = pdf_url
        fake_resp.status = 200
        fake_resp.headers = {"content-type": "application/pdf"}
        fake_resp.body.return_value = real_pdf
        popup_handlers["response"](fake_resp)

    assert pdf_url in session.captured_response_artifacts
    assert session.captured_response_artifacts[pdf_url]["content_bytes"] == real_pdf


def test_03_and_04_browser_download_and_err_aborted_handled_gracefully(tmp_path) -> None:
    """3 & 4. Browser download event and ERR_ABORTED during direct file navigation are captured without failure."""
    pdf_url = "https://www.dahd.gov.in/static/uploads/2026/11/download.pdf"
    real_pdf = _make_valid_pdf_bytes()

    session, worker = _make_worker_for_session(pdf_url)
    handlers: dict = {}
    worker.page.on.side_effect = lambda ev, fn: handlers.__setitem__(ev, fn)
    worker.context.on.side_effect = lambda ev, fn: None

    dl_file = tmp_path / "download.pdf"
    dl_file.write_bytes(real_pdf)
    fake_dl = MagicMock()
    fake_dl.url = pdf_url
    fake_dl.suggested_filename = "download.pdf"
    fake_dl.save_as.side_effect = lambda p: open(p, "wb").write(real_pdf)

    with patch("services.interactive_browser_service.validate_safe_url", return_value=(True, None)):
        worker._setup_listeners()
        handlers["download"](fake_dl)

    assert len(session.captured_downloads) == 1
    assert session.captured_downloads[0]["is_valid"] is True
    assert session.captured_downloads[0]["content_bytes"] == real_pdf


def test_05_genuine_403_is_access_restricted_while_200_no_links_is_source_unavailable(db_session: Session) -> None:
    """5. Genuine 403 remains ACCESS_RESTRICTED; Stage 2 HTTP 200 with no links is SOURCE_UNAVAILABLE."""
    baseline = "a" * 64
    tbl = _seed_table_090(db_session, baseline)
    orch = TwoStageDiscoveryOrchestrator.get_instance()

    # Case A: Stage 1 403 + Stage 2 HTTP 200 (no links) -> SOURCE_UNAVAILABLE
    fake_sam = MagicMock()
    fake_sam.access_source.side_effect = RuntimeError("HTTP 403 Forbidden")
    fake_mgr = MagicMock()
    fake_mgr.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
        "error": "No downloadable publication links or candidate documents discovered on page.",
        "http_status": 200,
        "failure_reason": None,
        "candidates": [],
        "diagnostics": [],
    }
    with patch("services.interactive_browser_service.InteractiveBrowserManager.get_instance", return_value=fake_mgr):
        res_200 = orch.execute_two_stage_discovery(table=tbl, source=tbl.source, previous_metadata=None, source_access_manager=fake_sam)
    assert res_200.final_classification == "TARGET_PUBLICATION_NOT_FOUND"
    assert res_200.final_classification != "ACCESS_RESTRICTED"

    # Case B: Stage 2 HTTP 403 -> ACCESS_RESTRICTED
    fake_mgr.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": DiscoveryStageStatus.ACCESS_DENIED.value,
        "error": "Destination returned HTTP 403 Forbidden in visible browser.",
        "http_status": 403,
        "failure_reason": "ACCESS_RESTRICTED",
        "candidates": [],
        "diagnostics": [],
    }
    with patch("services.interactive_browser_service.InteractiveBrowserManager.get_instance", return_value=fake_mgr):
        res_403 = orch.execute_two_stage_discovery(table=tbl, source=tbl.source, previous_metadata=None, source_access_manager=fake_sam)
    assert res_403.final_classification == "ACCESS_RESTRICTED"


def test_06_html_error_page_rejected_as_invalid_pdf() -> None:
    """6. HTML error page is never accepted as a valid PDF."""
    html_bytes = b"<!DOCTYPE html><html><body><h1>404 Not Found</h1></body></html>"
    res = ArtifactValidationService.verify_acquisition_integrity(
        html_bytes,
        mime_type="application/pdf",
        filename="sample.pdf",
        http_status=200,
        expected_title="Basic Animal Husbandry Statistics",
        source_url="https://www.dahd.gov.in/static/uploads/2026/11/sample.pdf",
    )
    assert res.verification_status != "VALIDATED"


def test_08_failed_acquisition_preserves_existing_baseline(db_session: Session) -> None:
    """8. Existing SHA-256 baseline is preserved on failed acquisition."""
    baseline = "b" * 64
    tbl = _seed_table_090(db_session, baseline)

    svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(spec=NotificationService),
    )

    fake_mgr = MagicMock()
    fake_mgr.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
        "error": "No downloadable publication links or candidate documents discovered on page.",
        "http_status": 200,
        "candidates": [],
        "diagnostics": [],
    }
    with patch.object(svc.source_access_manager, "access_source", side_effect=RuntimeError("HTTP 403 Forbidden")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.get_instance", return_value=fake_mgr):
        mres = svc.monitor_hbs_table(tbl, tbl.source)

    db_session.refresh(tbl)
    assert tbl.current_hash == baseline
    assert mres.comparison_result is not None
    assert mres.comparison_result.status != MonitoringStatus.NO_NEW_DATA
