"""Regression tests for InteractiveBrowserManager & InteractiveBrowserService acquisition lifecycle."""

from __future__ import annotations

import hashlib
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import (
    AccessMethod,
    Base,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringState,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.acquisition_orchestrator import AcquisitionOrchestrator
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
    InteractiveSessionWorker,
)
from services.monitor_service import MonitorService
from scrapers.source_access import SourceAccessManager
from utils.exceptions import AccessDeniedError

PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n% interactive\n%%EOF\n"
PDF_SHA = hashlib.sha256(PDF_BYTES).hexdigest()
CSV_BYTES = b"date,value\n2026-12-03,42\n"
CSV_SHA = hashlib.sha256(CSV_BYTES).hexdigest()


def _make_fake_worker(elements=None, url="https://portal.gov.in/reports", title="Portal"):
    fw = MagicMock()
    fw.is_alive.return_value = True
    fw.browser_crashed = False
    fw.page_closed_unexpectedly = False
    fw.browser = MagicMock()
    fw.browser.is_connected.return_value = True
    fw.page = MagicMock()
    fw.page.is_closed.return_value = False
    fw.page.url = url
    fw.page.title.return_value = title
    fw.submit.return_value = {
        "closed": False,
        "crashed": False,
        "elements": elements or [],
        "spa_clickables": [],
        "headings": [],
        "pagination_links": [],
        "has_challenge": False,
        "has_pdf_viewer": False,
    }
    return fw


def _new_session(mgr, sid="sess-1", url="https://portal.gov.in/reports", target="Annual Report"):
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


# 1, 2, 3, 4: Auto inspection on open, navigation, SPA hash navigation, new tab
def test_01_02_03_04_navigation_spa_hash_and_new_tab_trigger_auto_inspection():
    mgr = InteractiveBrowserManager()
    sess = _new_session(mgr)
    worker = InteractiveSessionWorker(sess)
    worker.browser = MagicMock()
    worker.browser.is_connected.return_value = True
    worker.context = MagicMock()
    worker.page = MagicMock()
    worker.page.is_closed.return_value = False
    worker.page.url = "https://portal.gov.in/reports"
    worker.page.title.return_value = "Portal"

    # Capture registered listeners
    listeners = {}
    ctx_listeners = {}
    worker.page.on.side_effect = lambda ev, fn: listeners.__setitem__(ev, fn)
    worker.context.on.side_effect = lambda ev, fn: ctx_listeners.__setitem__(ev, fn)
    worker._setup_listeners()

    assert {"download", "response", "framenavigated", "load", "popup", "close", "crash"}.issubset(listeners.keys())
    assert "page" in ctx_listeners

    # Simulate initial navigation & SPA hash navigation
    sess._ready_for_nav_events = True
    sess.last_inspected_url = "https://portal.gov.in/reports"
    fake_frame = worker.page.main_frame
    fake_frame.url = "https://portal.gov.in/reports#/2026"
    listeners["framenavigated"](fake_frame)
    assert sess.pending_auto_inspect is True
    assert sess.current_url == "https://portal.gov.in/reports#/2026"

    # Simulate new tab / popup opening
    sess.pending_auto_inspect = False
    new_tab = MagicMock()
    new_tab.url = "https://portal.gov.in/detail/123"
    ctx_listeners["page"](new_tab)
    assert sess.pending_auto_inspect is True
    assert worker.page is new_tab
    assert new_tab.on.call_count >= 6


# 5, 6, 7: PDF, Excel/CSV, redirected download capture & validation with raw bytes
def test_05_06_07_pdf_and_csv_downloads_captured_with_bytes_and_sha256():
    mgr = InteractiveBrowserManager()
    sess = _new_session(mgr, sid="sess-dl")
    sess.captured_downloads.append({
        "id": "dl-pdf",
        "filename": "report.pdf",
        "url": "https://portal.gov.in/redirect/download?id=1",
        "file_size": len(PDF_BYTES),
        "sha256": PDF_SHA,
        "artifact_type": "PDF",
        "is_valid": True,
        "error": None,
        "content_bytes": PDF_BYTES,
    })
    sess.captured_downloads.append({
        "id": "dl-csv",
        "filename": "data.csv",
        "url": "https://portal.gov.in/data.csv",
        "file_size": len(CSV_BYTES),
        "sha256": CSV_SHA,
        "artifact_type": "CSV",
        "is_valid": True,
        "error": None,
        "content_bytes": CSV_BYTES,
    })

    res_pdf = mgr.validate_candidate("sess-dl", "https://portal.gov.in/redirect/download?id=1", "Report PDF")
    assert res_pdf["valid"] is True
    assert res_pdf["sha256"] == PDF_SHA
    assert res_pdf["content_bytes"] == PDF_BYTES

    res_csv = mgr.validate_candidate("sess-dl", "https://portal.gov.in/data.csv", "Data CSV")
    assert res_csv["valid"] is True
    assert res_csv["sha256"] == CSV_SHA
    assert res_csv["content_bytes"] == CSV_BYTES


# 8, 9, 17, 18: Detail-page traversal, dynamic DOM, raw_content returned to AcquisitionOrchestrator
def test_08_09_17_18_detail_page_and_raw_content_returned_to_orchestrator():
    src = Source(
        id=1,
        source_name="Portal",
        source_url="https://portal.gov.in/list",
        organization="Gov",
        publication_name="Annual Report",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.ANNUAL,
    )
    tbl = HBSTable(
        id=1,
        table_number="888",
        table_name="Annual Report Table",
        organization="Gov",
        website_url="https://portal.gov.in/list",
        monitoring_endpoint_url="https://portal.gov.in/list",
        publication_target="Annual Report",
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.AUTO,
        source_id=1,
    )

    mgr = InteractiveBrowserManager()
    sess = _new_session(mgr, sid="sess-det", url="https://portal.gov.in/list", target="Annual Report")
    fw = _make_fake_worker(
        elements=[{
            "href": "https://portal.gov.in/documents/annual-report-2026",
            "text": "Annual Report 2025-26",
            "title": "",
            "aria": "",
            "parent_text": "Annual Report 2025-26",
        }]
    )
    mgr._workers[sess.session_id] = fw

    def fake_submit(fn, timeout=35.0):
        name = getattr(fn, "__name__", "")
        if name == "goto_detail":
            # Detail page now exposes PDF
            fw.submit.return_value = {
                "closed": False,
                "crashed": False,
                "elements": [{
                    "href": "https://portal.gov.in/files/annual-report-2026.pdf",
                    "text": "Download Full Report PDF",
                    "title": "",
                    "aria": "",
                    "parent_text": "Annual Report 2025-26",
                }],
                "spa_clickables": [],
                "headings": [],
                "pagination_links": [],
                "has_challenge": False,
                "has_pdf_viewer": False,
            }
            return True
        if name == "_check_page_challenge":
            return {"challenge": False}
        return fw.submit.return_value

    fw.submit.side_effect = fake_submit

    with patch.object(mgr, "start_session", return_value=sess), \
         patch.object(mgr, "validate_candidate", return_value={
             "valid": True,
             "sha256": PDF_SHA,
             "artifact_type": "PDF",
             "file_size": len(PDF_BYTES),
             "content_bytes": PDF_BYTES,
             "successful_method": "INTERACTIVE_BROWSER",
         }), \
         patch.object(mgr, "close_session"), \
         patch("scrapers.source_access.resolve_to_english", return_value=MagicMock(status="OK", switched=False, content=None, resolved_url=None)), \
         patch("scrapers.html_scraper.HTMLScraper.fetch", side_effect=AccessDeniedError("403", status_code=403)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=RuntimeError("SPA failed")), \
         patch("scrapers.playwright_scraper.PlaywrightScraper.fetch", side_effect=RuntimeError("Headless failed")), \
         patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance", return_value=mgr):
        res = AcquisitionOrchestrator.get_instance().acquire_for_monitoring(
            table=tbl,
            source=src,
            previous_metadata=None,
            source_access_manager=SourceAccessManager(),
        )

    assert res.success is True
    assert res.sha256 == PDF_SHA
    assert res.raw_bytes == PDF_BYTES
    assert res.actual_acquisition_method == "BROWSER"


# 10: Public XHR/fetch JSON response captured & classified as dataset candidate
def test_10_public_xhr_json_response_captured_and_classified():
    mgr = InteractiveBrowserManager()
    sess = _new_session(mgr, sid="sess-json", url="https://dash.gov.in", target="latest")
    sess.captured_json_responses.append({
        "url": "https://dash.gov.in/api/v1/prices",
        "status": 200,
        "content_type": "application/json",
        "size": 120,
        "payload": {"records": [{"date": "2026-12-03", "price": 100}, {"date": "2026-12-02", "price": 98}]},
    })
    fw = _make_fake_worker(elements=[], url="https://dash.gov.in", title="Prices Dashboard")
    mgr._workers[sess.session_id] = fw

    insp = mgr.inspect_current_page("sess-json", auto_acquire=False)
    assert insp["candidates_found"] >= 1
    assert insp["selected_candidate"] is not None
    assert insp["selected_candidate"]["sha256"] is not None


# 11, 12: Event-handler exception & DOM extraction exception do not destroy session
def test_11_12_event_and_dom_exceptions_preserve_session():
    mgr = InteractiveBrowserManager()
    sess = _new_session(mgr, sid="sess-err")
    fw = _make_fake_worker()
    fw.submit.side_effect = RuntimeError("DOM evaluate timed out")
    mgr._workers[sess.session_id] = fw

    # Should NOT raise or destroy session
    insp = mgr.inspect_current_page("sess-err", auto_acquire=False)
    assert sess.status == InteractiveSessionState.ACTIVE.value
    assert sess.inspection_diagnostic == "DOM_EXTRACTION_FAILED"
    assert insp["candidates_found"] == 0


# 13: User verification followed by navigation resumes automatic inspection
def test_13_verification_cleared_resumes_auto_inspection():
    mgr = InteractiveBrowserManager()
    sess = _new_session(mgr, sid="sess-ver", url="https://portal.gov.in/challenge")
    sess.status = InteractiveSessionState.WAITING_FOR_USER.value
    sess.challenge_detected = True
    fw = _make_fake_worker(
        elements=[{
            "href": "https://portal.gov.in/files/annual-report.pdf",
            "text": "Annual Report 2025-26",
            "title": "",
            "aria": "",
            "parent_text": "",
        }],
        url="https://portal.gov.in/reports",
    )

    def fake_submit(fn, timeout=35.0):
        if getattr(fn, "__name__", "") == "probe":
            return ("https://portal.gov.in/reports", "Reports", "complete", False, False, False)
        return fw.submit.return_value

    fw.submit.side_effect = fake_submit
    mgr._workers[sess.session_id] = fw

    with patch.object(mgr, "validate_candidate", return_value={
        "valid": True,
        "sha256": PDF_SHA,
        "artifact_type": "PDF",
        "file_size": len(PDF_BYTES),
        "content_bytes": PDF_BYTES,
    }):
        status_res = mgr.get_session_status("sess-ver")

    assert status_res["auto_inspected"] is True
    assert sess.challenge_detected is False
    assert status_res["candidates_count"] == 1


# 14, 15: Navigation without artifact != success; HTML instead of PDF rejected
def test_14_15_navigation_without_artifact_and_html_pdf_rejected():
    mgr = InteractiveBrowserManager()
    sess = _new_session(mgr, sid="sess-noart")
    fw = _make_fake_worker(elements=[])
    mgr._workers[sess.session_id] = fw

    with patch.object(mgr, "start_session", return_value=sess), \
         patch.object(mgr, "close_session"):
        res = mgr.auto_discover_and_acquire(url="https://portal.gov.in/reports", target_publication="Annual Report")
    assert res["success"] is False
    assert res["raw_content"] is None

    # HTML instead of PDF rejected in validate_document_artifact
    from scrapers.publication_listing_scraper import validate_document_artifact
    ok, _, _ = validate_document_artifact(b"<html><body>404 Not Found</body></html>", mime_type="text/html", filename="report.pdf")
    assert ok is False


# 16: Failed interactive acquisition preserves existing baseline
def test_16_failed_interactive_acquisition_preserves_baseline():
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    src = Source(source_name="Gov", source_url="https://portal.gov.in", organization="Gov", publication_name="Rep", frequency=UpdateFrequency.DAILY)
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="777",
        table_name="Test",
        organization="Gov",
        website_url="https://portal.gov.in",
        monitoring_endpoint_url="https://portal.gov.in",
        publication_target="Annual Report",
        current_hash=PDF_SHA,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    db.add(MonitoringState(table_id=tbl.id, table_number="777", current_sha256=PDF_SHA))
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
    assert db_f.query(HBSTable).filter(HBSTable.table_number == "777").first().current_hash == PDF_SHA
    assert db_f.query(MonitoringState).filter(MonitoringState.table_number == "777").first().current_sha256 == PDF_SHA
    db.close()
    db_f.close()


# 19: Multiple browser sessions do not leak state across tables
def test_19_multiple_sessions_do_not_leak_state():
    mgr = InteractiveBrowserManager()
    s1 = _new_session(mgr, sid="s-t1", url="https://a.gov.in", target="Target A")
    s2 = _new_session(mgr, sid="s-t2", url="https://b.gov.in", target="Target B")
    s1.captured_downloads.append({"url": "https://a.gov.in/a.pdf", "sha256": PDF_SHA, "is_valid": True, "content_bytes": PDF_BYTES})
    assert len(s2.captured_downloads) == 0
    assert s2.target_publication == "Target B"
