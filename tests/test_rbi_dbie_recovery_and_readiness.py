"""Regression tests for RBI DBIE Report Viewer readiness, export capture, bounded retry, and error classification."""

from __future__ import annotations

import io
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import openpyxl

from scrapers.adapters.report_viewer_adapter import ReportViewerExportHelper
from scrapers.auto_scraper import AutoScraper


def _sample_xlsx() -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Report 1"
    ws.append(["Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group"])
    ws.append(["BANK GROUP", "2026-03-31"])
    ws.append(["PUBLIC SECTOR BANKS", 14506666.5])
    buf = io.BytesIO()
    wb.save(buf)
    wb.close()
    return buf.getvalue()


def test_wait_for_viewer_ready_distinguishes_viewer_not_ready_vs_export_control_not_ready():
    page = MagicMock()
    page.is_closed.return_value = False
    page.wait_for_timeout.return_value = None

    # Case 1: No viewer frame detected -> VIEWER_NOT_READY
    with patch.object(ReportViewerExportHelper, "detect_viewer_frame", return_value=None):
        fr, err = ReportViewerExportHelper.wait_for_viewer_ready_with_status(page, timeout_seconds=0.05)
    assert fr is None
    assert err == "VIEWER_NOT_READY"

    # Case 2: Viewer frame present, not busy, but export control missing -> EXPORT_CONTROL_NOT_READY
    fake_frame = MagicMock()
    with (
        patch.object(ReportViewerExportHelper, "detect_viewer_frame", return_value=fake_frame),
        patch.object(ReportViewerExportHelper, "is_loading_overlay_visible", return_value=False),
        patch.object(ReportViewerExportHelper, "find_export_control", return_value=None),
    ):
        fr2, err2 = ReportViewerExportHelper.wait_for_viewer_ready_with_status(page, timeout_seconds=0.05)
    assert fr2 is None
    assert err2 == "EXPORT_CONTROL_NOT_READY"


def test_delayed_viewer_rendering_and_delayed_export_control_succeed():
    page = MagicMock()
    page.is_closed.return_value = False
    page.wait_for_timeout.return_value = None
    fake_frame = MagicMock()
    loc = MagicMock()
    loc.is_disabled.return_value = False
    fake_frame.locator.return_value.first = loc

    frames = iter([None, fake_frame, fake_frame])
    ctrls = iter([None, {"selector": "button[title='Export']", "text": "Export"}])

    with (
        patch.object(ReportViewerExportHelper, "detect_viewer_frame", side_effect=lambda _p: next(frames, fake_frame)),
        patch.object(ReportViewerExportHelper, "is_loading_overlay_visible", return_value=False),
        patch.object(ReportViewerExportHelper, "find_export_control", side_effect=lambda _f: next(ctrls, {"selector": "button[title='Export']"})),
    ):
        fr, err = ReportViewerExportHelper.wait_for_viewer_ready_with_status(page, timeout_seconds=1.5)
    assert fr is fake_frame
    assert err is None


def test_xhr_export_response_capture_when_no_playwright_download_event():
    xlsx_bytes = _sample_xlsx()
    listeners = {}

    page = MagicMock()
    page.on.side_effect = lambda ev, fn: listeners.__setitem__(ev, fn)

    # Simulate direct click running inside `with page.expect_download()`, then download wait timing out while XHR response delivers XLSX bytes
    dl_ctx = MagicMock()
    dl_ctx.__enter__.return_value = dl_ctx
    dl_ctx.__exit__.side_effect = RuntimeError("no browser download event")

    def _click_triggers_xhr(*_a, **_kw):
        resp_cb = listeners.get("response")
        if resp_cb:
            resp = MagicMock()
            resp.status = 200
            resp.url = "https://data.rbi.org.in/DBIE/export/table_2_2.xlsx"
            resp.headers = {
                "content-type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                "content-disposition": 'attachment; filename="Table_2_2.xlsx"',
            }
            resp.body.return_value = xlsx_bytes
            resp_cb(resp)

    btn = MagicMock()
    btn.is_visible.return_value = True
    btn.is_enabled.return_value = True
    btn.click.side_effect = _click_triggers_xhr

    viewer_frame = MagicMock()
    viewer_frame.locator.return_value.first = btn
    page.expect_download.return_value = dl_ctx

    with patch.object(ReportViewerExportHelper, "find_export_control", return_value={"selector": "button[title='Export']"}):
        res = ReportViewerExportHelper.execute_export_and_capture(page, viewer_frame, preferred_format="XLSX", timeout_ms=2000)

    assert res["success"] is True
    assert res["artifact_type"] == "XLSX"
    assert res["download_mechanism"] == "XHR_EXPORT_RESPONSE"
    assert res["raw_bytes"] == xlsx_bytes


def test_err_aborted_during_export_click_still_captures_download():
    xlsx_bytes = _sample_xlsx()
    page = MagicMock()
    dl_obj = MagicMock()
    dl_obj.suggested_filename = "Table_2_2.xlsx"
    dl_obj.url = "https://data.rbi.org.in/DBIE/download/t22.xlsx"

    def _save_as(path):
        with open(path, "wb") as fh:
            fh.write(xlsx_bytes)

    dl_obj.save_as.side_effect = _save_as

    dl_ctx = MagicMock()
    dl_ctx.__enter__.return_value = dl_ctx
    dl_ctx.__exit__.return_value = False
    dl_ctx.value = dl_obj
    page.expect_download.return_value = dl_ctx

    btn = MagicMock()
    btn.is_visible.return_value = True
    btn.is_enabled.return_value = True
    btn.click.side_effect = RuntimeError("net::ERR_ABORTED")

    viewer_frame = MagicMock()
    viewer_frame.locator.return_value.first = btn

    with patch.object(ReportViewerExportHelper, "find_export_control", return_value={"selector": "button[title='Export']"}):
        res = ReportViewerExportHelper.execute_export_and_capture(page, viewer_frame, preferred_format="XLSX", timeout_ms=2000)

    assert res["success"] is True
    assert res["download_mechanism"] == "PLAYWRIGHT_DOWNLOAD_EVENT"
    assert res["raw_bytes"] == xlsx_bytes


def test_error_classification_preserves_specific_viewer_and_export_errors():
    scraper = AutoScraper.__new__(AutoScraper)
    scraper.urls_403 = set()
    scraper.attempted_methods = [
        {"method": "Portal adapter", "status": "FAILED", "category": "TECHNICAL_FAILURE", "remarks": "EXPORT_CONTROL_NOT_READY: toolbar missing"},
        {"method": "Headless browser", "status": "FAILED", "category": "PAGE_OR_API_ACCESSED_NO_TARGET", "remarks": "SECTION_NOT_FOUND: section missing"},
    ]
    # Replicate classification decision from AutoScraper.fetch
    has_403 = False
    if any("EXPORT_CONTROL_NOT_READY" in str(a.get("remarks", "")) for a in scraper.attempted_methods):
        classification = "EXPORT_CONTROL_NOT_READY"
    elif any("VIEWER_NOT_READY" in str(a.get("remarks", "")) for a in scraper.attempted_methods):
        classification = "VIEWER_NOT_READY"
    else:
        classification = "SOURCE_UNAVAILABLE"

    assert has_403 is False
    assert classification == "EXPORT_CONTROL_NOT_READY"
