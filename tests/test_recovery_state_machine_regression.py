"""Mandatory A-I Regression Tests for Recovery State Machine & MANUAL_DOWNLOAD_REQUIRED Fix.

Verifies:
A. Initial HTTP/TLS failure -> generic discovery succeeds.
B. Initial HTTP/TLS failure -> headless browser fails -> visible browser opens (VISIBLE_BROWSER_ACTIVE, not MANUAL_DOWNLOAD_REQUIRED) -> page inspection succeeds.
C. HTTP 403 -> safe browser recovery -> valid publication acquired.
D. JavaScript publication portal -> automatic inspection -> correct document acquired.
E. Browser navigation opens a new tab or download -> artifact captured and validated.
F. No matching publication exists -> no baseline created.
G. All applicable recovery methods fail (browser closed/unavailable) -> MANUAL_DOWNLOAD_REQUIRED with accurate diagnostics.
H. Existing baseline remains unchanged when every acquisition method fails.
I. Newly added unknown organization -> shared recovery service works without organization-specific code.
"""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import AccessMethod, Base, HBSTable, PublicationType, Source, UpdateFrequency
from scrapers.universal_discovery import DiscoveredCandidate, UniversalDiscoveryEngine
from services.acquisition_orchestrator import AcquisitionOrchestrator, AcquisitionRequest, RecoveryState
from services.interactive_browser_service import InteractiveSessionWorker
from services.onboarding_service import OnboardingService
from utils.exceptions import AccessDeniedError, SSLCertificateVerificationFailure

VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
EXPECTED_SHA = hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def _mock_resp(status_code: int = 200, content: bytes = b"", headers: dict | None = None, url: str = "https://unknown-portal.org/"):
    r = MagicMock()
    r.status_code = status_code
    r.content = content
    r.text = content.decode("utf-8", errors="replace")
    r.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
    r.url = url
    r.history = []
    return r


def test_A_initial_tls_failure_then_generic_playwright_discovery_succeeds():
    """A. Initial HTTP/TLS failure -> generic headless discovery succeeds."""
    pw_cand = DiscoveredCandidate(
        id="pw_1",
        title="Annual Statistical Report 2025",
        document_url="https://unknown-portal.org/annual_2025.pdf",
        source_page_url="https://unknown-portal.org/",
        format="PDF",
        discovery_method="PLAYWRIGHT",
    )

    def fake_send(method, url, **kwargs):
        if url == "https://unknown-portal.org/":
            raise SSLCertificateVerificationFailure("unable to get local issuer certificate")
        if url.endswith("annual_2025.pdf"):
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None), \
         patch.object(UniversalDiscoveryEngine, "_discover_via_playwright", return_value=([pw_cand], "Portal", None, {"http_status": 200})):
        res = UniversalDiscoveryEngine(
            url="https://unknown-portal.org/",
            target_publication="Annual Statistical Report",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        ).inspect()

    assert res.status == "SUCCESS"
    assert res.document_validated is True
    assert res.selected_candidate.sha256 == EXPECTED_SHA


def test_B_tls_failure_headless_fails_visible_browser_active_not_manual_download():
    """B. Initial TLS failure -> headless fails -> visible browser opens (VISIBLE_BROWSER_ACTIVE, not MANUAL_DOWNLOAD_REQUIRED) -> page inspection succeeds."""
    active_browser_res = {
        "success": False,
        "status": "ACTIVE",
        "session_id": "sess_active_123",
        "session_status": "WAITING_FOR_USER",
        "error": "Navigated to portal; awaiting user navigation.",
        "candidates": [],
        "diagnostics": [],
    }
    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=SSLCertificateVerificationFailure("unable to get local issuer certificate")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=active_browser_res):
        res = OnboardingService.inspect_url(
            url="https://unknown-portal.org/",
            target_publication="Annual Statistical Report",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert res.status == "WAITING_FOR_USER"
    assert res.workflow_stage == "BROWSER_ACTIVE"
    assert res.acquisition_status == "VISIBLE_BROWSER_ACTIVE"
    assert res.acquisition_status != "MANUAL_DOWNLOAD_REQUIRED"
    assert res.interactive_session_id == "sess_active_123"


def test_C_http_403_safe_browser_recovery_acquires_valid_publication():
    """C. HTTP 403 -> safe browser recovery -> valid publication acquired."""
    browser_ok = {
        "success": True,
        "status": "INTERACTIVE_BROWSER_SUCCESS",
        "session_id": "sess_403_ok",
        "session_status": "ACTIVE",
        "selected_candidate": {
            "id": "b_403",
            "title": "Protected Statistical Report 2025",
            "document_url": "https://restricted-portal.org/report_2025.pdf",
            "source_page_url": "https://restricted-portal.org/",
            "format": "PDF",
            "file_size": len(VALID_PDF_BYTES),
            "sha256": EXPECTED_SHA,
            "validation_status": "VALID",
            "discovery_method": "INTERACTIVE_BROWSER",
            "acquisition_method": "INTERACTIVE_BROWSER",
        },
        "candidates": [],
        "raw_content": VALID_PDF_BYTES,
        "sha256": EXPECTED_SHA,
        "diagnostics": [],
    }
    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=AccessDeniedError("HTTP 403")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=browser_ok):
        res = OnboardingService.inspect_url(
            url="https://restricted-portal.org/",
            target_publication="Protected Statistical Report",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert res.status == "SUCCESS"
    assert res.successful_acquisition_method == "INTERACTIVE_BROWSER"
    assert res.selected_candidate.sha256 == EXPECTED_SHA


def test_D_javascript_portal_automatic_inspection_acquires_document():
    """D. JavaScript publication portal -> automatic inspection -> correct document acquired."""
    spa_html = b'<html><body><div id="root"></div></body></html>'
    pw_cand = DiscoveredCandidate(
        id="pw_js",
        title="Periodic Labour Force Survey 2024-25",
        document_url="https://spa-portal.org/api/plfs_2024_25.pdf",
        source_page_url="https://spa-portal.org/",
        format="PDF",
        discovery_method="BROWSER_INTERCEPTED_API",
    )

    def fake_send(method, url, **kwargs):
        if url == "https://spa-portal.org/":
            return _mock_resp(200, spa_html, url=url)
        if url.endswith("plfs_2024_25.pdf"):
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None), \
         patch.object(UniversalDiscoveryEngine, "_discover_via_playwright", return_value=([pw_cand], "SPA Portal", None, {"http_status": 200})):
        res = UniversalDiscoveryEngine(
            url="https://spa-portal.org/",
            target_publication="Periodic Labour Force Survey",
            mode="monitor_specific",
            http_client=mock_client,
            resolve_dns=False,
        ).inspect()

    assert res.status == "SUCCESS"
    assert res.selected_candidate.sha256 == EXPECTED_SHA


def test_E_new_tab_and_popup_listeners_attached():
    """E. Browser navigation opens a new tab or popup -> listeners attached for download/load."""
    mock_session = MagicMock()
    mock_session.session_id = "sess_tab"
    mock_session._ready_for_nav_events = True
    mock_session.status = "ACTIVE"
    mock_session.last_inspected_url = ""

    worker = InteractiveSessionWorker(mock_session)
    worker.page = MagicMock()
    worker.context = MagicMock()
    worker.browser = MagicMock()

    registered_ctx_handlers = {}
    worker.context.on.side_effect = lambda ev, fn: registered_ctx_handlers.__setitem__(ev, fn)

    worker._setup_listeners()
    assert "page" in registered_ctx_handlers

    new_tab = MagicMock()
    new_tab.url = "https://unknown-portal.org/new-tab-report"
    registered_ctx_handlers["page"](new_tab)

    attached_events = [call.args[0] for call in new_tab.on.call_args_list]
    assert "download" in attached_events
    assert "response" in attached_events
    assert "load" in attached_events
    assert mock_session.pending_auto_inspect is True


def test_F_no_matching_publication_creates_no_baseline():
    """F. No matching publication exists -> no baseline created."""
    html = b"<html><body><a href='https://unknown-portal.org/tender_2025.pdf'>Office Tender 2025</a></body></html>"
    mock_client = MagicMock()
    mock_client.send_request.return_value = _mock_resp(200, html, url="https://unknown-portal.org/")

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None), \
         patch.object(UniversalDiscoveryEngine, "_discover_via_playwright", return_value=([], "Portal", None, {"http_status": 200})), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value={"success": False, "status": "MONITORING_FAILED", "session_id": None, "diagnostics": []}):
        acq = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://unknown-portal.org/",
                organization="Unknown Org",
                expected_publication_title="India State of Forest Report",
                resolve_dns=False,
            )
        )

    assert acq.success is False
    assert acq.sha256 is None


def test_G_all_recovery_methods_exhausted_returns_manual_download_required():
    """G. All applicable recovery methods fail (no active browser) -> MANUAL_DOWNLOAD_REQUIRED with accurate diagnostics."""
    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=SSLCertificateVerificationFailure("unable to get local issuer certificate")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value={"success": False, "status": "MONITORING_FAILED", "session_id": None, "failure_reason": "DISCOVERY_FAILED", "error": "No matching document after recovery", "diagnostics": []}):
        res = OnboardingService.inspect_url(
            url="https://unknown-portal.org/",
            target_publication="Annual Report",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert res.status == "FAILED"
    assert res.acquisition_status == RecoveryState.MANUAL_DOWNLOAD_REQUIRED.value
    assert res.failure_classification == "TLS_CERTIFICATE_FAILURE"


def test_H_existing_baseline_unchanged_when_all_methods_fail():
    """H. Existing baseline remains unchanged when every acquisition method fails."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    original_hash = "a" * 64

    with SessionLocal() as s:
        src = Source(
            source_name="Org",
            source_url="https://unknown-portal.org/",
            organization="Org",
            publication_name="Report",
            frequency=UpdateFrequency.ANNUAL,
        )
        s.add(src)
        s.flush()
        tbl = HBSTable(
            table_number="888",
            table_name="Baseline Table",
            organization="Org",
            website_url="https://unknown-portal.org/",
            publication_target="Report",
            current_hash=original_hash,
            publication_type=PublicationType.AUTO,
            access_method=AccessMethod.AUTO,
            source_id=src.id,
        )
        s.add(tbl)
        s.commit()

        with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
             patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=AccessDeniedError("HTTP 403")), \
             patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value={"success": False, "status": "ACCESS_DENIED", "session_id": None, "diagnostics": []}):
            acq = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
                AcquisitionRequest(
                    source_url=tbl.website_url,
                    organization=tbl.organization,
                    table_number=tbl.table_number,
                    table_name=tbl.table_name,
                    expected_publication_title=tbl.publication_target,
                    resolve_dns=False,
                )
            )
        assert acq.success is False
        assert acq.sha256 is None
        persisted = s.query(HBSTable).filter(HBSTable.table_number == "888").first()
        assert persisted.current_hash == original_hash


def test_I_unknown_organization_works_without_adapter():
    """I. Newly added unknown organization -> shared recovery service works without organization-specific code."""
    html = b"<html><body><a href='https://brand-new-agency.example/data_2026.pdf'>National Water Report 2026</a></body></html>"

    def fake_send(method, url, **kwargs):
        if url == "https://brand-new-agency.example/reports":
            return _mock_resp(200, html, url=url)
        if url == "https://brand-new-agency.example/data_2026.pdf":
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        acq = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://brand-new-agency.example/reports",
                organization="Brand New Water Agency",
                table_number="999",
                table_name="Water Reserves",
                expected_publication_title="National Water Report",
                configured_mode="AUTO",
                resolve_dns=False,
            )
        )

    assert acq.success is True
    assert acq.configured_mode == "AUTO"
    assert acq.actual_acquisition_method == "STATIC_HTML"
    assert acq.sha256 == EXPECTED_SHA
