"""Regression tests for Playwright page/popup/browser closure lifecycle and status mapping."""

from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock, patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from database.models import Base, HBSTable, MonitoringStatus, Source, UpdateFrequency
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
    InteractiveSessionWorker,
)
from services.monitor_service import MonitorService


def _make_worker_with_handlers():
    session = InteractiveBrowserSession(
        session_id="test-sess-1",
        initial_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
        current_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
        target_publication="Consumer Price Index - Rural, Urban, Combined (All India)",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
    )
    worker = InteractiveSessionWorker(session)
    init_page = MagicMock()
    init_page.is_closed.return_value = False
    init_page.url = session.initial_url
    init_page.title.return_value = "RBI DBIE"

    popup_page = MagicMock()
    popup_page.is_closed.return_value = False
    popup_page.url = "https://data.rbi.org.in/BOE/OpenDocument/opendoc/openDocument.jsp"
    popup_page.title.return_value = "Report Viewer"

    ctx = MagicMock()
    ctx.pages = [init_page, popup_page]
    browser = MagicMock()
    browser.is_connected.return_value = True

    worker.page = init_page
    worker.context = ctx
    worker.browser = browser
    worker._initial_page = init_page
    worker._setup_listeners()

    # Extract attached handlers
    page_handlers = {call.args[0]: call.args[1] for call in init_page.on.call_args_list}
    ctx_handlers = {call.args[0]: call.args[1] for call in ctx.on.call_args_list}
    browser_handlers = {call.args[0]: call.args[1] for call in browser.on.call_args_list}
    return session, worker, init_page, popup_page, ctx, browser, page_handlers, ctx_handlers, browser_handlers


def test_1_original_page_closes_while_popup_remains_open():
    session, worker, init_page, popup_page, ctx, _, page_h, _, _ = _make_worker_with_handlers()
    init_page.is_closed.return_value = True
    ctx.pages = [popup_page]
    page_h["close"](init_page)
    assert session.status == InteractiveSessionState.ACTIVE.value
    assert worker.page is popup_page
    assert any(d.get("reason") == "TAB_CLOSED_WITH_REMAINING_PAGE" and d.get("page_identity") == "initial_page" for d in session.diagnostics)


def test_2_popup_closes_while_original_page_remains_open():
    session, worker, init_page, popup_page, ctx, _, page_h, ctx_h, _ = _make_worker_with_handlers()
    ctx_h["page"](popup_page)
    popup_handlers = {call.args[0]: call.args[1] for call in popup_page.on.call_args_list}
    popup_page.is_closed.return_value = True
    ctx.pages = [init_page]
    popup_handlers["close"](popup_page)
    assert session.status == InteractiveSessionState.ACTIVE.value
    assert worker.page is init_page
    assert any(d.get("reason") == "TAB_CLOSED_WITH_REMAINING_PAGE" and d.get("page_identity") == "popup_or_new_tab" for d in session.diagnostics)


def test_3_browser_disconnects_unexpectedly():
    session, worker, _, _, _, browser, _, _, browser_h = _make_worker_with_handlers()
    browser.is_connected.return_value = False
    browser_h["disconnected"]()
    assert session.status == InteractiveSessionState.FAILED.value
    assert session.failure_reason == "BROWSER_DISCONNECTED"
    assert any(d.get("reason") == "BROWSER_DISCONNECTED" and d.get("browser_connected") is False for d in session.diagnostics)


def test_4_and_5_download_captured_before_closure_and_intentional_cleanup():
    session, worker, init_page, _, ctx, _, page_h, _, _ = _make_worker_with_handlers()
    session.captured_response_artifacts["https://data.rbi.org.in/export.xlsx"] = {"sha256": "a" * 64}
    ctx.pages = []
    init_page.is_closed.return_value = True
    page_h["close"](init_page)
    assert session.status == InteractiveSessionState.ACTIVE.value
    assert session.failure_reason is None

    mgr = InteractiveBrowserManager()
    mgr._sessions[session.session_id] = session
    mgr.close_session(session.session_id, mark_completed=True)
    assert session.status == InteractiveSessionState.COMPLETED.value
    assert session.failure_reason is None


def test_6_and_7_both_pages_close_or_redirect_classifies_acquisition_failed_and_preserves_baseline(tmp_path):
    session, worker, init_page, _, ctx, _, page_h, _, _ = _make_worker_with_handlers()
    ctx.pages = []
    init_page.is_closed.return_value = True
    page_h["close"](init_page)
    assert session.status == InteractiveSessionState.CLOSED.value
    assert session.failure_reason == "PAGE_CLOSED_BEFORE_DOWNLOAD"

    db_file = str(tmp_path / "closure_status.db")
    engine = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    prev_raw = "a" * 64
    prev_can = "b" * 64

    with Session() as s:
        url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages"
        src = Source(source_name="RBI DBIE", publication_name="RBI DBIE", source_url=url, organization="RBI", frequency=UpdateFrequency.MONTHLY, active=True)
        s.add(src); s.flush()
        tbl = HBSTable(
            table_number="109",
            table_name="State-wise Average Inflation (CPI) - Food and Beverages",
            source_id=src.id,
            publication_name="Consumer Price Index - Rural, Urban, Combined (All India)",
            publication_target="Consumer Price Index - Rural, Urban, Combined (All India)",
            monitoring_endpoint_url=url,
            frequency=UpdateFrequency.MONTHLY,
            active=True,
            current_hash=prev_raw,
            current_content_hash=prev_can,
        )
        s.add(tbl); s.commit()

        for err_code in ("PAGE_CLOSED_BEFORE_DOWNLOAD", "BROWSER_DISCONNECTED", "EXPLICIT_CLOSURE"):
            meta = PublicationMetadata(source_name="HBS-IS Table 109", publication_url="https://data.rbi.org.in/redirected", remarks=err_code)
            two_stage = MagicMock()
            two_stage.access_result = SourceAccessResult(metadata=meta, raw_content=None, access_method_used="INTERACTIVE_BROWSER", api_attempted=False, api_succeeded=False, error_message=err_code)
            two_stage.stage_status = "MONITORING_FAILED"
            two_stage.automated_discovery_status = "FAILED"
            two_stage.interactive_browser_status = "FAILED"

            svc = MonitorService(session=s)
            with patch("services.two_stage_discovery_orchestrator.TwoStageDiscoveryOrchestrator.get_instance") as m_orch, \
                 patch("services.shared_acquisition_service.SharedAcquisitionService.get_cycle_acquisition", return_value=None), \
                 patch.object(svc, "_send_notifications_for_result", create=True):
                m_orch.return_value.execute_two_stage_discovery.return_value = two_stage
                res = svc.check_single_hbs_table(tbl.id)
            assert res.status == MonitoringStatus.ACQUISITION_FAILED
            s.expire_all()
            assert s.get(HBSTable, tbl.id).current_hash == prev_raw
            assert s.get(HBSTable, tbl.id).current_content_hash == prev_can
    engine.dispose()
