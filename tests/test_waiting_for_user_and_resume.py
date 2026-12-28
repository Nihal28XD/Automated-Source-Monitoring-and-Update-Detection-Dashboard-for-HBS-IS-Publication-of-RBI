"""Regression tests for WAITING_FOR_USER actionable state, worker resume, and session continuity."""

from __future__ import annotations

import hashlib
from datetime import timedelta
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import (
    Base,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringState,
    Source,
    UpdateFrequency,
)
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)
from services.monitor_service import MonitorService
from utils.exceptions import AccessDeniedError
from utils.helpers import now_utc

PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n% resume\n%%EOF\n"
PDF_SHA = hashlib.sha256(PDF_BYTES).hexdigest()


def _new_sess(mgr, sid="s-wfu", url="https://portal.gov.in/reports", target="Annual Report"):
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


def _fake_worker(elements=None, url="https://portal.gov.in/reports", has_challenge=False):
    fw = MagicMock()
    fw.is_alive.return_value = True
    fw.browser_crashed = False
    fw.page_closed_unexpectedly = False
    fw.browser = MagicMock()
    fw.browser.is_connected.return_value = True
    fw.page = MagicMock()
    fw.page.is_closed.return_value = False
    fw.page.url = url
    fw.page.title.return_value = "Portal"

    def _submit(fn, timeout=35.0):
        name = getattr(fn, "__name__", "")
        if name == "probe":
            return (fw.page.url, "Portal", "complete", False, False, has_challenge)
        if name in ("_check_page_challenge", "<lambda>"):
            return {"challenge": has_challenge, "marker": "cf-turnstile" if has_challenge else None}
        return {
            "closed": False,
            "crashed": False,
            "elements": elements if elements is not None else [],
            "spa_clickables": [],
            "headings": [],
            "pagination_links": [],
            "has_challenge": has_challenge,
            "has_pdf_viewer": False,
        }

    fw.submit.side_effect = _submit
    return fw


def test_01_normal_page_does_not_enter_waiting_for_user_unnecessarily():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-normal")
    fw = _fake_worker(elements=[])
    mgr._workers[sess.session_id] = fw

    with patch.object(mgr, "start_session", return_value=sess), \
         patch.object(mgr, "close_session"):
        res = mgr.auto_discover_and_acquire(
            url="https://portal.gov.in/reports",
            target_publication="Annual Report",
            keep_session_open=True,
        )
    assert res["success"] is False
    assert sess.status == InteractiveSessionState.ACTIVE.value
    assert sess.waiting_reason is None


def test_02_03_09_waiting_for_user_always_has_valid_reason_and_worker_stays_alive():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-chal")
    fw = _fake_worker(has_challenge=True)
    mgr._workers[sess.session_id] = fw

    with patch.object(mgr, "start_session", return_value=sess), \
         patch.object(mgr, "_check_page_challenge", return_value={"challenge": True, "marker": "cf-turnstile"}):
        res = mgr.auto_discover_and_acquire(
            url="https://portal.gov.in/reports",
            target_publication="Annual Report",
            keep_session_open=True,
        )

    assert res["waiting_for_user"] is True
    assert sess.status == InteractiveSessionState.WAITING_FOR_USER.value
    assert res["waiting_reason"] == "VERIFICATION_REQUIRED"
    assert res["waiting_instruction"]
    assert sess.waiting_since is not None
    assert mgr._is_worker_live(fw) is True


def test_04_05_06_07_user_navigation_and_resume_same_worker_and_session_id():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-resume")
    sess.set_waiting_for_user("VERIFICATION_REQUIRED", "Complete challenge")
    sess.challenge_detected = True
    sess.last_inspected_url = "https://portal.gov.in/challenge"

    fw = _fake_worker(
        elements=[{
            "href": "https://portal.gov.in/files/ar-2026.pdf",
            "text": "Annual Report 2025-26",
            "title": "",
            "aria": "",
            "parent_text": "",
        }],
        url="https://portal.gov.in/reports",
        has_challenge=False,
    )
    mgr._workers[sess.session_id] = fw

    with patch.object(mgr, "validate_candidate", return_value={
        "valid": True,
        "sha256": PDF_SHA,
        "artifact_type": "PDF",
        "file_size": len(PDF_BYTES),
        "content_bytes": PDF_BYTES,
    }):
        # Repeated resume requests use the exact same session & worker without spawning duplicates
        st1 = mgr.resume_session("s-resume")
        st2 = mgr.resume_session("s-resume")

    assert st1["session_id"] == "s-resume"
    assert st2["session_id"] == "s-resume"
    assert st1["status"] == InteractiveSessionState.ACTIVE.value
    assert st1["waiting_reason"] is None
    assert st1["candidates_count"] == 1
    assert mgr._workers["s-resume"] is fw


def test_08_dom_extraction_failure_does_not_suspend_worker_or_set_waiting():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-dom-err")
    fw = _fake_worker()
    fw.submit.side_effect = RuntimeError("Temporary DOM evaluate error")
    mgr._workers[sess.session_id] = fw

    mgr.inspect_current_page("s-dom-err", auto_acquire=False)
    assert sess.status == InteractiveSessionState.ACTIVE.value
    assert sess.waiting_reason is None
    assert sess.inspection_diagnostic == "DOM_EXTRACTION_FAILED"


def test_10_browser_session_expires_correctly():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-exp")
    sess.inactivity_timeout_seconds = 10.0
    sess.last_activity_at = now_utc() - timedelta(seconds=30)

    st = mgr.get_session_status("s-exp")
    assert st["status"] == InteractiveSessionState.EXPIRED.value
    assert st["failure_reason"] == "BROWSER_SESSION_EXPIRED"


def test_11_12_13_captured_downloads_and_json_survive_waiting_resume_transition():
    mgr = InteractiveBrowserManager()
    sess = _new_sess(mgr, sid="s-survive", target="latest")
    sess.set_waiting_for_user("USER_DOWNLOAD_ACTION_REQUIRED", "Click download")
    sess.captured_downloads.append({
        "id": "dl-1",
        "filename": "ar.pdf",
        "url": "https://portal.gov.in/ar.pdf",
        "file_size": len(PDF_BYTES),
        "sha256": PDF_SHA,
        "artifact_type": "PDF",
        "is_valid": True,
        "error": None,
        "content_bytes": PDF_BYTES,
    })
    sess.captured_json_responses.append({
        "url": "https://portal.gov.in/api/data",
        "status": 200,
        "content_type": "application/json",
        "size": 80,
        "payload": {"records": [{"date": "2026-12-03", "val": 1}]},
    })
    fw = _fake_worker(elements=[])
    mgr._workers[sess.session_id] = fw

    st = mgr.resume_session("s-survive")
    assert st["candidates_count"] >= 1
    assert st["selected_candidate"]["sha256"] == PDF_SHA
    assert len(sess.captured_downloads) == 1
    assert len(sess.captured_json_responses) == 1


def test_14_15_failed_acquisition_preserves_baseline_and_multi_table_isolation():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    src = Source(source_name="Gov", source_url="https://portal.gov.in", organization="Gov", publication_name="Rep", frequency=UpdateFrequency.DAILY)
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="601",
        table_name="Test 601",
        organization="Gov",
        website_url="https://portal.gov.in",
        monitoring_endpoint_url="https://portal.gov.in",
        publication_target="Annual Report",
        current_hash=PDF_SHA,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    db.add(MonitoringState(table_id=tbl.id, table_number="601", current_sha256=PDF_SHA))
    db.commit()

    svc = MonitorService(db)
    with patch("scrapers.source_access.resolve_to_english", return_value=MagicMock(status="OK", switched=False, content=None, resolved_url=None)), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403", status_code=403)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("fail")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", side_effect=RuntimeError("fail")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value={
             "success": False,
             "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
             "error": "No artifact",
             "candidates": [],
             "diagnostics": [],
         }):
        res = svc.check_single_hbs_table(tbl.id)
        assert res.status != "NO_CHANGE"

    db_f = Session()
    assert db_f.query(HBSTable).filter(HBSTable.table_number == "601").first().current_hash == PDF_SHA
    assert db_f.query(MonitoringState).filter(MonitoringState.table_number == "601").first().current_sha256 == PDF_SHA

    # Session isolation
    mgr = InteractiveBrowserManager()
    s1 = _new_sess(mgr, sid="s-a", url="https://a.gov.in", target="A")
    s2 = _new_sess(mgr, sid="s-b", url="https://b.gov.in", target="B")
    s1.set_waiting_for_user("VERIFICATION_REQUIRED", "Solve CAPTCHA")
    assert s2.status == InteractiveSessionState.ACTIVE.value
    assert s2.waiting_reason is None
    db.close()
    db_f.close()
