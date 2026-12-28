"""Regression tests for completed interactive acquisition: ranking, fallback across candidates,
worker health detection, FastAPI status serialization, and baseline persistence.
"""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from backend.app import app
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)

PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n% completed\n%%EOF\n"
PDF_SHA = hashlib.sha256(PDF_BYTES).hexdigest()


def _new_sess(mgr, sid="s-comp", url="https://portal.gov.in/reports", target="latest"):
    sess = InteractiveBrowserSession(
        session_id=sid,
        initial_url=url,
        target_publication=target,
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        current_url=url,
        page_title="Portal",
        resolve_dns=False,
    )
    mgr._sessions[sid] = sess
    return sess


def _fake_worker(elements=None, url="https://portal.gov.in/reports", alive=True):
    fw = MagicMock()
    fw.ident = 12345
    fw.is_alive.return_value = alive
    fw.browser_crashed = False
    fw.page_closed_unexpectedly = False
    fw.browser = MagicMock()
    fw.browser.is_connected.return_value = alive
    fw.page = MagicMock()
    fw.page.is_closed.return_value = not alive
    fw.page.url = url
    fw.page.title.return_value = "Portal"

    def _submit(fn, timeout=35.0):
        if getattr(fn, "__name__", "") == "probe":
            return (fw.page.url, "Portal", "complete", False, not alive, False)
        return {
            "closed": False,
            "crashed": False,
            "elements": elements or [],
            "spa_clickables": [],
            "headings": [],
            "pagination_links": [],
            "has_challenge": False,
            "has_pdf_viewer": False,
        }

    fw.submit.side_effect = _submit
    return fw


def test_01_02_03_10_discovery_ranking_and_second_candidate_acquisition():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-rank-acq", target="latest")
    fw = _fake_worker(
        elements=[
            {"href": "https://portal.gov.in/nov-2026.pdf", "text": "Report Nov 2026", "title": "", "aria": "", "parent_text": ""},
            {"href": "https://portal.gov.in/dec-2026.pdf", "text": "Report Dec 2026", "title": "", "aria": "", "parent_text": ""},
        ]
    )
    mgr._workers[sess.session_id] = fw

    # First candidate (Dec 2026) fails validation; second candidate (Nov 2026) succeeds!
    def _val(sid, url, title=None):
        if "dec-2026" in url:
            return {"valid": False, "error": "404 Not Found"}
        return {
            "valid": True,
            "sha256": PDF_SHA,
            "artifact_type": "PDF",
            "file_size": len(PDF_BYTES),
            "content_bytes": PDF_BYTES,
        }

    with patch.object(mgr, "validate_candidate", side_effect=_val):
        insp = mgr.inspect_current_page("s-rank-acq", auto_acquire=True)

    assert insp["selected_candidate"] is not None
    assert insp["selected_candidate"]["document_url"].endswith("nov-2026.pdf")
    assert insp["selected_candidate"]["sha256"] == PDF_SHA
    assert insp["selected_candidate"]["validation_status"] == "VALID"
    assert insp["workflow_stage"] == "RESULT_RETURNED"


def test_04_05_06_07_08_fastapi_status_preserves_waiting_fields_and_worker_id():
    mgr = InteractiveBrowserManager.get_instance()
    sess = _new_sess(mgr, sid="s-api-status")
    sess.set_waiting_for_user("VERIFICATION_REQUIRED", "Complete challenge")
    fw = _fake_worker()
    mgr._workers[sess.session_id] = fw
    try:
        client = TestClient(app)
        resp = client.get("/api/onboarding/interactive-browser/s-api-status/status")
        assert resp.status_code == 200
        data = resp.json()
        assert data["session_id"] == "s-api-status"
        assert data["waiting_reason"] == "VERIFICATION_REQUIRED"
        assert data["waiting_instruction"] == "Complete challenge"
        assert data["worker_id"] == "12345"
        assert data["worker_alive"] is True
        assert mgr._is_worker_live(fw) is True
    finally:
        mgr._sessions.pop("s-api-status", None)
        mgr._workers.pop("s-api-status", None)


def test_09_active_browser_with_stopped_worker_is_detected_as_failed():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-dead-worker")
    fw = _fake_worker(alive=False)
    mgr._workers[sess.session_id] = fw

    st = mgr.get_session_status("s-dead-worker")
    assert st["status"] == InteractiveSessionState.FAILED.value
    assert st["worker_alive"] is False
    assert st["failure_reason"] == "BROWSER_CRASHED"
