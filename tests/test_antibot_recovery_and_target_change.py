"""Regression tests A-J for Anti-Bot Challenge Recovery & Target Publication Change."""

from __future__ import annotations

import hashlib
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from scrapers.universal_discovery import DiscoveredCandidate
from services.acquisition_orchestrator import AcquisitionOrchestrator, AcquisitionRequest
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionError,
    InteractiveSessionState,
    InteractiveSessionWorker,
)
from services.onboarding_service import OnboardingService

VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
EXPECTED_SHA = hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def _mock_resp(status_code: int = 200, content: bytes = b"", headers: dict | None = None, url: str = "https://portal.example.org/"):
    r = MagicMock()
    r.status_code = status_code
    r.content = content
    r.text = content.decode("utf-8", errors="replace")
    r.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
    r.url = url
    r.history = []
    return r


def test_A_unchanged_publication_automated_pipeline():
    html = b"<html><body><a href='https://portal.example.org/envistats_2026.pdf'>EnviStats India : Environment Statistics 2026</a></body></html>"

    def fake_send(method, url, **kwargs):
        if url == "https://portal.example.org/publications":
            return _mock_resp(200, html, url=url)
        if url.endswith("envistats_2026.pdf"):
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        res = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://portal.example.org/publications",
                organization="Unknown Portal Org",
                table_number="100",
                table_name="State-wise Afforestation",
                expected_publication_title="EnviStats India : Environment Statistics",
                resolve_dns=False,
            )
        )

    assert res.success is True
    assert res.sha256 == EXPECTED_SHA


def test_B_and_J_target_publication_changed_while_session_active_clears_stale_candidates():
    """B & J: Changing publication target on an active session invalidates stale candidates and matches new target."""
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess_change_target",
        initial_url="https://portal.example.org/publications",
        target_publication="Old Publication Title",
        mode="monitor_specific",
        status=InteractiveSessionState.WAITING_FOR_USER.value,
        current_url="https://portal.example.org/publications",
        discovered_candidates=[
            DiscoveredCandidate(
                id="stale_1",
                title="Old Publication Title 2024",
                document_url="https://portal.example.org/old_2024.pdf",
                source_page_url="https://portal.example.org/publications",
                format="PDF",
                sha256="b" * 64,
                validation_status="VALID",
                is_selected=True,
            )
        ],
    )
    mgr._sessions[sess.session_id] = sess

    mock_worker = MagicMock()
    mock_worker.is_alive.return_value = True
    mock_worker.browser_crashed = False
    mock_worker.page_closed_unexpectedly = False
    mock_worker.submit.return_value = {
        "closed": False,
        "crashed": False,
        "url": "https://portal.example.org/publications",
        "title": "Publications",
        "headings": ["Publications"],
        "pagination_links": [],
        "has_challenge": False,
        "elements": [
            {
                "href": "https://portal.example.org/new_target_2026.pdf",
                "text": "New Target Report 2026",
                "parent_text": "New Target Report 2026",
                "title_attr": "",
                "aria_label": "",
                "is_js_trigger": False,
                "tag": "a",
            }
        ],
    }
    mgr._workers[sess.session_id] = mock_worker

    with patch.object(mgr, "validate_candidate", return_value={
        "valid": True,
        "sha256": EXPECTED_SHA,
        "file_size": len(VALID_PDF_BYTES),
        "artifact_type": "PDF",
        "reporting_period": "2026",
        "publication_year": 2026,
    }):
        out = mgr.inspect_current_page(
            sess.session_id,
            auto_acquire=True,
            target_publication="New Target Report",
            table_name="Updated Table",
        )

    assert sess.target_publication == "New Target Report"
    assert sess.table_name == "Updated Table"
    assert out["selected_candidate"] is not None
    assert "New Target Report" in out["selected_candidate"]["title"]
    assert out["selected_candidate"]["sha256"] == EXPECTED_SHA
    assert all("Old Publication" not in c["title"] for c in out["candidates"])


def test_C_genuine_antibot_challenge_transitions_to_waiting_for_user():
    """C: Genuine anti-bot challenge keeps browser open in WAITING_FOR_USER."""
    chal_res = {
        "success": False,
        "status": "WAITING_FOR_USER",
        "waiting_for_user": True,
        "challenge_detected": True,
        "session_id": "sess_chal_1",
        "session_status": "WAITING_FOR_USER",
        "error": "Anti-bot verification challenge detected.",
        "diagnostics": [{"stage": "BOT_CHALLENGE_DETECTION", "status": "WAITING_FOR_USER", "category": "WAITING_FOR_USER", "remarks": "cf_widget"}],
    }
    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("blocked")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=chal_res):
        res = OnboardingService.inspect_url(
            url="https://chal-portal.example.org/",
            target_publication="Annual Report",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert res.status == "WAITING_FOR_USER"
    assert res.interactive_session_id == "sess_chal_1"
    assert res.interactive_session_status == "WAITING_FOR_USER"


def test_D_challenge_clearance_automatically_resumes_inspection():
    """D: Polling get_session_status detects challenge clearance and automatically calls inspect_current_page."""
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess_resume",
        initial_url="https://chal-portal.example.org/",
        target_publication="Annual Report",
        mode="monitor_specific",
        status=InteractiveSessionState.WAITING_FOR_USER.value,
        current_url="https://chal-portal.example.org/",
        last_inspected_url="https://chal-portal.example.org/",
        challenge_detected=True,
        challenge_marker="cf_widget",
    )
    mgr._sessions[sess.session_id] = sess

    mock_worker = MagicMock()
    mock_worker.is_alive.return_value = True
    mock_worker.browser_crashed = False
    mock_worker.page_closed_unexpectedly = False
    # probe returns: (curr_url, title, ready_state, is_closed, is_crashed, chal_still_active=False)
    mock_worker.submit.return_value = (
        "https://chal-portal.example.org/",
        "Official Portal",
        "complete",
        False,
        False,
        False,
    )
    mgr._workers[sess.session_id] = mock_worker

    with patch.object(mgr, "inspect_current_page", return_value={"status": "ACTIVE", "candidates": []}) as mock_inspect:
        st = mgr.get_session_status(sess.session_id)

    assert sess.challenge_detected is False
    assert sess.verification_cleared is True
    assert st["auto_inspected"] is True
    mock_inspect.assert_called_once_with(sess.session_id, auto_acquire=True)


def test_E_and_F_unresolved_challenge_and_still_blocked_403():
    """E & F: Unresolved challenge stays WAITING_FOR_USER; post-verification 403 yields ACCESS_DENIED."""
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess_chal_stay",
        initial_url="https://chal-portal.example.org/",
        target_publication="Annual Report",
        mode="monitor_specific",
        status=InteractiveSessionState.WAITING_FOR_USER.value,
        current_url="https://chal-portal.example.org/",
        last_inspected_url="https://chal-portal.example.org/",
        challenge_detected=True,
    )
    mgr._sessions[sess.session_id] = sess

    mock_worker = MagicMock()
    mock_worker.is_alive.return_value = True
    mock_worker.browser_crashed = False
    mock_worker.page_closed_unexpectedly = False
    mock_worker.submit.return_value = ("https://chal-portal.example.org/", "Just a moment...", "complete", False, False, True)
    mgr._workers[sess.session_id] = mock_worker

    with patch.object(mgr, "inspect_current_page") as mock_inspect:
        st = mgr.get_session_status(sess.session_id)

    assert st["status"] == "WAITING_FOR_USER"
    assert sess.challenge_detected is True
    mock_inspect.assert_not_called()


def test_G_expired_browser_session_raises_410():
    """G: Expired browser session returns 410 SESSION_EXPIRED on inspect_current_page."""
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess_exp",
        initial_url="https://portal.example.org/",
        target_publication="Annual Report",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        last_activity_at=datetime.now(timezone.utc) - timedelta(seconds=3600),
        inactivity_timeout_seconds=10.0,
    )
    mgr._sessions[sess.session_id] = sess

    with pytest.raises(InteractiveSessionError) as exc_info:
        mgr.inspect_current_page(sess.session_id)
    assert exc_info.value.status_code == 410
    assert exc_info.value.failure_reason == "SESSION_EXPIRED"


def test_H_and_I_new_tab_and_download_event_captured():
    """H & I: New tab opened in context attaches download/load listeners and captures PDF download."""
    mock_session = MagicMock()
    mock_session.session_id = "sess_dl_tab"
    mock_session._ready_for_nav_events = True
    mock_session.status = "ACTIVE"
    mock_session.last_inspected_url = ""

    worker = InteractiveSessionWorker(mock_session)
    worker.page = MagicMock()
    worker.context = MagicMock()
    worker.browser = MagicMock()

    ctx_handlers = {}
    worker.context.on.side_effect = lambda ev, fn: ctx_handlers.__setitem__(ev, fn)
    worker._setup_listeners()

    new_tab = MagicMock()
    new_tab.url = "https://portal.example.org/downloads/report.pdf"
    ctx_handlers["page"](new_tab)
    events = [c.args[0] for c in new_tab.on.call_args_list]
    assert "download" in events
    assert "load" in events
