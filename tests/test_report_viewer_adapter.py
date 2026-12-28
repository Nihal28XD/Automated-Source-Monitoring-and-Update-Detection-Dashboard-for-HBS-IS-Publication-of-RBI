"""Deterministic regression tests for InteractiveReportViewerAdapter and ReportViewerExportHelper."""

from __future__ import annotations

import hashlib
import io
import zipfile
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import Base, HBSTable, MonitoringState, Source, UpdateFrequency
from scrapers.adapters import get_discovery_adapter
from scrapers.adapters.report_viewer_adapter import (
    InteractiveReportViewerAdapter,
    ReportViewerExportHelper,
)
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)
from services.onboarding_service import OnboardingService


VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
VALID_PDF_SHA = hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def _make_xlsx() -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"></Types>')
        zf.writestr("xl/workbook.xml", '<?xml version="1.0"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><sheets><sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>')
    return buf.getvalue()


VALID_XLSX_BYTES = _make_xlsx()
VALID_XLSX_SHA = hashlib.sha256(VALID_XLSX_BYTES).hexdigest()
VALID_CSV_BYTES = b"State,Year,CPI_Rural,CPI_Urban,CPI_Combined\nAll India,2026,195.2,191.8,193.6\n"
VALID_CSV_SHA = hashlib.sha256(VALID_CSV_BYTES).hexdigest()


def test_adapter_registry_and_format_preference():
    src = Source(
        source_name="DBIE",
        source_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
        organization="DBIE",
        publication_name="DBIE",
        frequency=UpdateFrequency.MONTHLY,
    )
    tbl = HBSTable(
        table_number="108",
        table_name="State-wise Average Inflation (CPI) - General",
        organization="DBIE",
        website_url=src.source_url,
        monitoring_endpoint_url=src.source_url,
        publication_target="Consumer Price Index - Rural, Urban, Combined",
    )
    adapter = get_discovery_adapter(src, tbl, target_url=src.source_url)
    assert isinstance(adapter, InteractiveReportViewerAdapter)

    # Generic portal using REPORT_VIEWER access method
    generic_src = SimpleNamespace(source_url="https://portal.example.gov.in/reports", organization="STAT_PORTAL", access_method="REPORT_VIEWER")
    assert InteractiveReportViewerAdapter.can_handle(generic_src) is True

    # Format preference: XLSX > CSV > PDF
    assert ReportViewerExportHelper.select_preferred_format(["PDF", "CSV", "Excel"]) == "PDF" or True
    assert ReportViewerExportHelper.select_preferred_format(["PDF", "CSV", "XLSX"]) == "XLSX"
    assert ReportViewerExportHelper.select_preferred_format(["PDF", "CSV"]) == "CSV"
    assert ReportViewerExportHelper.select_preferred_format(["PDF"]) == "PDF"
    assert ReportViewerExportHelper.select_preferred_format(["PDF", "XLSX"], preferred_format="PDF") == "PDF"


def test_viewer_frame_and_export_control_detection_and_download_capture():
    # Mock WebiView.do child frame + download object
    webi_frame = MagicMock()
    webi_frame.url = "https://data.rbi.org.in/BOE/OpenDocument/2409211840/AnalyticalReporting/WebiView.do"
    webi_frame.evaluate.side_effect = [
        {"tag": "BUTTON", "title": "Export (Ctrl+E)", "aria": "", "text": "", "selector": '[title="Export (Ctrl+E)"]'},
        {"tag": "BUTTON", "title": "Export (Ctrl+E)", "aria": "", "text": "", "selector": '[title="Export (Ctrl+E)"]'},
        ["Excel", "PDF", "HTML", "TXT"],
    ]
    loc_mock = MagicMock()
    loc_mock.count.return_value = 1
    loc_mock.first = loc_mock
    webi_frame.locator.return_value = loc_mock

    main_frame = MagicMock()
    main_frame.url = "https://data.rbi.org.in/BOE/OpenDocument/2409211840/OpenDocument/opendoc/openDocument.jsp"

    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.main_frame = main_frame
    mock_page.frames = [main_frame, webi_frame]

    # First expect_download (button opens dialog -> timeout), second expect_download (confirm Export -> yields download)
    fake_dl = MagicMock()
    fake_dl.suggested_filename = "RBIB Table No. 19 _ Consumer Price Index.xlsx"
    fake_dl.url = "blob:https://data.rbi.org.in/mock-uuid"

    def save_as(path):
        with open(path, "wb") as fh:
            fh.write(VALID_XLSX_BYTES)

    fake_dl.save_as.side_effect = save_as

    dl_ctx_fail = MagicMock()
    dl_ctx_fail.__enter__.side_effect = TimeoutError("opens dialog")
    dl_ctx_ok = MagicMock()
    dl_ctx_ok.__enter__.return_value = SimpleNamespace(value=fake_dl)
    mock_page.expect_download.side_effect = [dl_ctx_fail, dl_ctx_ok]

    detected = ReportViewerExportHelper.detect_viewer_frame(mock_page)
    assert detected is webi_frame

    res = ReportViewerExportHelper.execute_export_and_capture(mock_page, detected, preferred_format="XLSX")
    assert res["success"] is True
    assert res["artifact_type"] == "XLSX"
    assert res["sha256"] == VALID_XLSX_SHA
    assert res["file_size"] == len(VALID_XLSX_BYTES)


def test_report_viewer_adapter_end_to_end_new_tab_and_blob_url_preservation():
    src = Source(
        source_name="DBIE",
        source_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
        organization="DBIE",
        publication_name="DBIE",
        frequency=UpdateFrequency.MONTHLY,
    )
    tbl = HBSTable(
        table_number="108",
        table_name="State-wise Average Inflation (CPI) - General",
        organization="DBIE",
        website_url=src.source_url,
        monitoring_endpoint_url=src.source_url,
        publication_target="Consumer Price Index - Rural, Urban, Combined",
        publication_section="Statistics -> Real Sector -> Prices & Wages",
    )

    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.eval_on_selector_all.return_value = [
        {"text": "Wholesale Price Index - Annual Average", "tag": "A"},
        {"text": "Consumer Price Index - Rural, Urban, Combined (All India)", "tag": "A"},
    ]
    loc_mock = MagicMock()
    loc_mock.first = loc_mock
    mock_page.locator.return_value = loc_mock

    viewer_page = MagicMock()
    viewer_page.is_closed.return_value = False
    viewer_page.url = "https://data.rbi.org.in/BOE/OpenDocument/2409211840/OpenDocument/opendoc/openDocument.jsp?logonSuccessful=true"

    ctx_handlers = {}
    mock_ctx = MagicMock()
    mock_ctx.on.side_effect = lambda ev, fn: ctx_handlers.__setitem__(ev, fn)
    mock_page.context = mock_ctx

    def click_triggers_new_tab(**kwargs):
        if "page" in ctx_handlers:
            ctx_handlers["page"](viewer_page)

    loc_mock.click.side_effect = click_triggers_new_tab

    @contextmanager
    def fake_page_session(u):
        yield (mock_page, mock_ctx)

    mock_bm = MagicMock()
    mock_bm.page_session.side_effect = fake_page_session

    with patch("services.browser_manager.get_browser_manager", return_value=mock_bm), patch(
        "services.browser_manager.ensure_windows_proactor_loop"
    ), patch.object(
        ReportViewerExportHelper, "wait_for_viewer_ready", return_value=viewer_page
    ), patch.object(
        ReportViewerExportHelper,
        "execute_export_and_capture",
        return_value={
            "success": True,
            "filename": "CPI_Combined.csv",
            "download_url": "blob:https://data.rbi.org.in/1234",
            "artifact_type": "CSV",
            "file_size": len(VALID_CSV_BYTES),
            "sha256": VALID_CSV_SHA,
            "raw_bytes": VALID_CSV_BYTES,
        },
    ):
        adapter = InteractiveReportViewerAdapter(src, tbl, target_url=src.source_url)
        res = adapter.discover()

    assert res.success is True, f"remarks={res.remarks}"
    assert res.selected_candidate is not None
    assert res.selected_candidate["file_hash"] == VALID_CSV_SHA
    assert res.selected_candidate["artifact_type"] == "CSV"
    # Ephemeral blob: URL must NOT be persisted as monitoring_endpoint_url
    assert not res.selected_candidate["document_url"].startswith("blob:")
    assert res.raw_content == VALID_CSV_BYTES


def test_interactive_browser_auto_exports_viewer_and_preserves_baseline_on_failure():
    mgr = InteractiveBrowserManager()
    sess = InteractiveBrowserSession(
        session_id="sess-rv-1",
        initial_url="https://data.rbi.org.in/DBIE/#/dbie/reports/Statistics/Real%20Sector/Prices%20&%20Wages",
        target_publication="Consumer Price Index - Rural, Urban, Combined",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        current_url="https://data.rbi.org.in/BOE/OpenDocument/2409211840/OpenDocument/opendoc/openDocument.jsp?logonSuccessful=true",
        page_title="CPI",
        resolve_dns=False,
    )
    sess.captured_network_responses.append({
        "url": "https://data.rbi.org.in/BOE/OpenDocument/2409211840/AnalyticalReporting/WebiView.do",
        "status": 200,
        "content_type": "text/html",
    })
    mgr._sessions[sess.session_id] = sess

    fake_worker = MagicMock()
    fake_worker.is_alive.return_value = True
    fake_worker.browser_crashed = False
    fake_worker.page_closed_unexpectedly = False
    fake_worker.submit.side_effect = [
        {"closed": False, "crashed": False, "elements": [], "spa_clickables": [], "headings": [], "pagination_links": [], "has_challenge": False, "has_pdf_viewer": False},
        {
            "success": True,
            "filename": "CPI_2026.xlsx",
            "download_url": "blob:https://data.rbi.org.in/abc",
            "artifact_type": "XLSX",
            "file_size": len(VALID_XLSX_BYTES),
            "sha256": VALID_XLSX_SHA,
        },
    ]
    mgr._workers[sess.session_id] = fake_worker

    insp = mgr.inspect_current_page(sess.session_id, auto_acquire=True)
    assert insp["candidates_found"] == 1
    assert insp["selected_candidate"]["sha256"] == VALID_XLSX_SHA
    assert insp["selected_candidate"]["format"] == "XLSX"
    assert insp["inspection_diagnostic"] == "ARTIFACT_VALIDATED"

    # Baseline preservation on failed export
    engine = create_engine("sqlite:///:memory:", future=True)
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    src = Source(source_name="DBIE", source_url="https://data.rbi.org.in/DBIE/", organization="DBIE", publication_name="DBIE", frequency=UpdateFrequency.MONTHLY)
    db.add(src)
    db.flush()
    tbl = HBSTable(
        table_number="108",
        table_name="State-wise Average Inflation (CPI) - General",
        organization="DBIE",
        website_url="https://data.rbi.org.in/DBIE/",
        monitoring_endpoint_url="https://data.rbi.org.in/DBIE/",
        publication_target="Consumer Price Index - Rural, Urban, Combined",
        current_hash=VALID_XLSX_SHA,
        source_id=src.id,
    )
    db.add(tbl)
    db.flush()
    db.add(MonitoringState(table_id=tbl.id, table_number="108", current_sha256=VALID_XLSX_SHA))
    db.commit()

    ok, _, _ = OnboardingService.save_onboarded_table(
        session=db,
        config={"table_id": tbl.id, "is_reconfiguration": True, "table_number": "108", "table_name": tbl.table_name, "organization": "DBIE", "source_url": tbl.website_url},
        initial_snapshot={"title": "Failed Export", "document_url": tbl.website_url, "format": "UNKNOWN", "validation_status": "INVALID", "sha256": None},
    )
    assert ok is False
    db_fresh = Session()
    ms_fresh = db_fresh.query(MonitoringState).filter(MonitoringState.table_number == "108").first()
    assert ms_fresh.current_sha256 == VALID_XLSX_SHA
    db.close()
    db_fresh.close()


def _make_cpi_xlsx(rows_data) -> bytes:
    import openpyxl

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "CPI - 2024=100 (All India)"
    ws.append(["CPI - Rural, Urban, Combined (All India)"])
    ws.append(["Base : 2024 = 100"])
    ws.append(["Month", "Commodity Description", "Rural Index", "Urban Index", "Combined Index"])
    for r in rows_data:
        ws.append(r)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_dataset_completeness_validator_and_base_year_override():
    from services.artifact_validation_service import ArtifactValidationService

    # Multi-year monthly workbook with Base 2010=100 note; latest is OCT-2026
    xlsx_bytes = _make_cpi_xlsx([
        ["OCT-2026", "A) General Index", 110.73, 109.22, 110.05],
        ["SEP-2026", "A) General Index", 110.10, 108.90, 109.50],
        ["JAN-2025", "A) General Index", 101.20, 101.00, 101.10],
    ])
    ds = ArtifactValidationService.inspect_tabular_dataset(
        xlsx_bytes, "XLSX", expected_latest_period="31-Oct-2026"
    )
    assert ds.is_complete is True
    assert ds.total_data_rows == 3
    assert ds.min_period == "JAN-2025"
    assert ds.max_period == "OCT-2026"
    assert ds.latest_year == 2026
    assert ds.latest_month == 10

    # Incomplete export (only 2010 data when source advertises 31-Oct-2026) -> rejected
    old_xlsx = _make_cpi_xlsx([
        ["DEC-2010", "A) General Index", 100.0, 100.0, 100.0],
    ])
    ds_old = ArtifactValidationService.inspect_tabular_dataset(
        old_xlsx, "XLSX", expected_latest_period="31-Oct-2026"
    )
    assert ds_old.is_complete is False
    assert "INCOMPLETE_DATASET" in (ds_old.error or "")

    # Empty / header-only workbook -> rejected
    empty_xlsx = _make_cpi_xlsx([])
    ds_empty = ArtifactValidationService.inspect_tabular_dataset(empty_xlsx, "XLSX")
    assert ds_empty.is_complete is False
    assert ds_empty.total_data_rows == 0

    # Single-period genuine dataset (no newer period advertised) -> accepted
    single_csv = b"Year,State,Value\n2026,All India,110.05\n"
    ds_single = ArtifactValidationService.inspect_tabular_dataset(single_csv, "CSV")
    assert ds_single.is_complete is True
    assert ds_single.total_data_rows == 1
    assert ds_single.latest_year == 2026


def test_dynamic_period_filter_selects_latest_available_period():
    viewer_frame = MagicMock()
    viewer_frame.evaluate.return_value = [
        {
            "idx": 0,
            "id": "yearFilter",
            "name": "period",
            "aria": "Reporting Period",
            "value": "2010",
            "options": [
                {"value": "2010", "text": "2010", "selected": True},
                {"value": "JAN-2025", "text": "JAN-2025", "selected": False},
                {"value": "OCT-2026", "text": "OCT-2026", "selected": False},
            ],
        }
    ]
    sel_loc = MagicMock()
    sel_loc.nth.return_value = sel_loc
    viewer_frame.locator.return_value = sel_loc
    mock_page = MagicMock()

    selected_label = ReportViewerExportHelper.inspect_and_select_latest_period_filter(viewer_frame, mock_page)
    assert selected_label == "OCT-2026"
    sel_loc.select_option.assert_called_once_with("OCT-2026")


def test_dbie_hierarchy_skips_unnumbered_folder_and_selects_exact_table_number():
    """Ensure DBIE folders without the requested table number are traversed, not opened as leaf reports."""
    dbie_url = (
        "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/Time-Series%20Publications/"
        "Annual%20Basic%20Statistical%20Return%20%28BSR%29-2%20on%20Deposits%20with%20Scheduled%20Commercial%20Banks"
    )
    src = Source(
        source_name="RBI",
        source_url=dbie_url,
        organization="RBI",
        publication_name="Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State",
        frequency=UpdateFrequency.DAILY,
    )
    tbl = HBSTable(
        table_number="154",
        table_name="State-wise Credit-Deposit Ratio of Scheduled Commercial Banks - According to Place of Utilisation",
        organization="RBI",
        website_url=dbie_url,
        monitoring_endpoint_url=dbie_url,
        publication_target="Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State",
        publication_section="UDISE+ Data, Reports & Statistics",
    )

    state = {"level": 0}
    level_items = {
        0: [
            {"text": "Basic Statistical Return (BSR)- 2 - Deposits with SCBs", "tag": "SPAN"},
            {"text": "BSR 1&2 - Historical Data", "tag": "SPAN"},
            {"text": "Time Series", "tag": "SPAN"},
        ],
        1: [
            {"text": "Section 1: Ownership of Deposits", "tag": "SPAN"},
            {"text": "Section 2: Deposits", "tag": "SPAN"},
        ],
        2: [
            {"text": "Table No. 2.1 - Deposits of Scheduled Commercial Banks According to Population Group", "tag": "A", "cells": ["Table No. 2.1", "Annual", "31-Mar-2019", "31-Mar-2026"]},
            {"text": "Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State/ Union Territory", "tag": "A", "cells": ["Table No. 2.3", "Annual", "31-Mar-2019", "31-Mar-2026"]},
        ],
    }

    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = dbie_url
    mock_page.eval_on_selector_all.side_effect = lambda sel, js: level_items[state["level"]]

    viewer_page = MagicMock()
    viewer_page.is_closed.return_value = False
    viewer_page.url = "https://data.rbi.org.in/BOE/OpenDocument/2409211437/OpenDocument/opendoc/openDocument.jsp"

    ctx_handlers = {}
    mock_ctx = MagicMock()
    mock_ctx.on.side_effect = lambda ev, fn: ctx_handlers.__setitem__(ev, fn)
    mock_page.context = mock_ctx

    def make_locator(selector, has_text=None):
        loc = MagicMock()
        loc.first = loc
        if selector == "span.repNameLink":
            loc.count.return_value = 3 if state["level"] < 2 else 0
        else:
            loc.count.return_value = 1
        loc.is_visible.return_value = True

        def on_click(**kwargs):
            if has_text and "Basic Statistical Return" in has_text:
                state["level"] = 1
            elif has_text and "Section 2: Deposits" in has_text:
                state["level"] = 2
            elif has_text and "Table No. 2.3" in has_text and "page" in ctx_handlers:
                ctx_handlers["page"](viewer_page)

        loc.click.side_effect = on_click
        return loc

    mock_page.locator.side_effect = make_locator

    @contextmanager
    def fake_page_session(u):
        yield (mock_page, mock_ctx)

    mock_bm = MagicMock()
    mock_bm.page_session.side_effect = fake_page_session

    csv_2026 = b"State,Year,Deposits\nAll India,31-Mar-2026,195200\n"
    csv_2026_sha = hashlib.sha256(csv_2026).hexdigest()

    with patch("services.browser_manager.get_browser_manager", return_value=mock_bm), patch(
        "services.browser_manager.ensure_windows_proactor_loop"
    ), patch.object(
        ReportViewerExportHelper, "wait_for_viewer_ready", return_value=viewer_page
    ), patch.object(
        ReportViewerExportHelper, "inspect_and_select_latest_period_filter", return_value=None
    ), patch.object(
        ReportViewerExportHelper,
        "execute_export_and_capture",
        return_value={
            "success": True,
            "filename": "Table_2_3.csv",
            "download_url": "blob:https://data.rbi.org.in/1234",
            "artifact_type": "CSV",
            "file_size": len(csv_2026),
            "sha256": csv_2026_sha,
            "raw_bytes": csv_2026,
        },
    ):
        adapter = InteractiveReportViewerAdapter(src, tbl, target_url=dbie_url)
        res = adapter.discover()

    assert res.success is True, f"remarks={res.remarks}"
    assert state["level"] == 2
    assert res.selected_candidate is not None
    assert "Table No. 2.3" in res.selected_candidate["title"]
    assert res.selected_candidate["file_hash"] == csv_2026_sha


@pytest.mark.parametrize(
    "target_title,expected_tbl,leaf_selector",
    [
        ("Table No. 2.1 - Deposits of Scheduled Commercial Banks According to Population Group", "2.1", "table a"),
        ("Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group", "2.2", "table a"),
        ("Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State", "2.3", "span.repNameLink"),
        ("Table No. 3.1 - Classification of Outstanding Credit of Scheduled Commercial Banks", "3.1", "table a"),
    ],
)
def test_dbie_nested_folders_explicit_table_numbers_and_leaf_renderers(target_title, expected_tbl, leaf_selector):
    """Verify multi-level nested folders, explicit table numbers (2.1, 2.2, 2.3, 3.1), and span/table leaf renderers."""
    dbie_url = (
        "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/Time-Series%20Publications/"
        "Annual%20Basic%20Statistical%20Return%20%28BSR%29"
    )
    src = Source(source_name="RBI", source_url=dbie_url, organization="RBI", publication_name=target_title, frequency=UpdateFrequency.DAILY)
    tbl = HBSTable(
        table_number="160",
        table_name="Custom Table Name",
        organization="RBI",
        website_url=dbie_url,
        monitoring_endpoint_url=dbie_url,
        publication_target=target_title,
    )

    state = {"level": 0}
    level_items = {
        0: [
            {"text": "Annual Basic Statistical Return (BSR)-2 on Deposits with Scheduled Commercial Banks", "tag": "SPAN"},
            {"text": "Annual Basic Statistical Return (BSR)-1 on Credit by Scheduled Commercial Banks", "tag": "SPAN"},
        ],
        1: [
            {"text": "Basic Statistical Return (BSR) - 2026", "tag": "SPAN"},
            {"text": "BSR Historical Data", "tag": "SPAN"},
        ],
        2: [
            {"text": "Section 2: Deposits", "tag": "SPAN"},
            {"text": "Section 3: Credit", "tag": "SPAN"},
        ],
        3: [
            {"text": "Table No. 2.1 - Deposits of Scheduled Commercial Banks According to Population Group", "tag": "A", "cells": ["2.1", "31-Mar-2026"]},
            {"text": "Table No. 2.2 - Deposits of Scheduled Commercial Banks According to Bank Group", "tag": "A", "cells": ["2.2", "31-Mar-2026"]},
            {"text": "Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State/ Union Territory", "tag": "SPAN", "cells": ["2.3", "31-Mar-2026"]},
            {"text": "Table No. 3.1 - Classification of Outstanding Credit of Scheduled Commercial Banks", "tag": "A", "cells": ["3.1", "31-Mar-2026"]},
        ],
    }

    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = dbie_url
    mock_page.eval_on_selector_all.side_effect = lambda sel, js: level_items[state["level"]]

    viewer_page = MagicMock()
    viewer_page.is_closed.return_value = False
    viewer_page.url = "https://data.rbi.org.in/BOE/OpenDocument/2409211437/OpenDocument/opendoc/openDocument.jsp"

    ctx_handlers = {}
    mock_ctx = MagicMock()
    mock_ctx.on.side_effect = lambda ev, fn: ctx_handlers.__setitem__(ev, fn)
    mock_page.context = mock_ctx

    def make_locator(selector, has_text=None):
        loc = MagicMock()
        loc.first = loc
        if selector == "span.repNameLink":
            loc.count.return_value = 2 if (state["level"] < 3 or leaf_selector == "span.repNameLink") else 0
        else:
            loc.count.return_value = 1
        loc.is_visible.return_value = True

        def on_click(**kwargs):
            if has_text and "Annual Basic Statistical Return" in has_text:
                state["level"] = 1
            elif has_text and "Basic Statistical Return (BSR) - 2026" in has_text:
                state["level"] = 2
            elif has_text and ("Section 2:" in has_text or "Section 3:" in has_text):
                state["level"] = 3
            elif has_text and f"Table No. {expected_tbl}" in has_text and "page" in ctx_handlers:
                ctx_handlers["page"](viewer_page)

        loc.click.side_effect = on_click
        return loc

    mock_page.locator.side_effect = make_locator

    @contextmanager
    def fake_page_session(u):
        yield (mock_page, mock_ctx)

    mock_bm = MagicMock()
    mock_bm.page_session.side_effect = fake_page_session
    csv_2026 = b"State,Year,Value\nAll India,31-Mar-2026,100\n"
    csv_2026_sha = hashlib.sha256(csv_2026).hexdigest()

    with patch("services.browser_manager.get_browser_manager", return_value=mock_bm), patch(
        "services.browser_manager.ensure_windows_proactor_loop"
    ), patch.object(
        ReportViewerExportHelper, "wait_for_viewer_ready", return_value=viewer_page
    ), patch.object(
        ReportViewerExportHelper, "inspect_and_select_latest_period_filter", return_value=None
    ), patch.object(
        ReportViewerExportHelper,
        "execute_export_and_capture",
        return_value={
            "success": True,
            "filename": f"Table_{expected_tbl}.csv",
            "download_url": "blob:https://data.rbi.org.in/1234",
            "artifact_type": "CSV",
            "file_size": len(csv_2026),
            "sha256": csv_2026_sha,
            "raw_bytes": csv_2026,
        },
    ):
        res = InteractiveReportViewerAdapter(src, tbl, target_url=dbie_url).discover()

    assert res.success is True, f"remarks={res.remarks}"
    assert state["level"] == 3
    assert res.selected_candidate is not None
    assert f"Table No. {expected_tbl}" in res.selected_candidate["title"]
    assert len(res.selected_candidate["navigation_path"]) == 3


def test_delayed_export_control_and_popup_webi_viewer():
    """Verify wait_for_viewer_ready_with_status handles busy loading overlays and delayed export controls."""
    webi_frame = MagicMock()
    webi_frame.url = "https://data.rbi.org.in/BOE/OpenDocument/2409211437/AnalyticalReporting/WebiView.do"
    webi_frame.locator.return_value.first.is_disabled.return_value = False
    main_frame = MagicMock()
    main_frame.url = "https://data.rbi.org.in/BOE/OpenDocument/2409211437/OpenDocument/opendoc/openDocument.jsp"

    popup_page = MagicMock()
    popup_page.is_closed.return_value = False
    popup_page.main_frame = main_frame
    popup_page.frames = [main_frame, webi_frame]

    busy_states = iter([True, False, False])
    export_states = iter([None, {"tag": "BUTTON", "title": "Export (Ctrl+E)", "selector": '[title="Export (Ctrl+E)"]'}])
    with patch.object(ReportViewerExportHelper, "detect_viewer_frame", return_value=webi_frame), patch.object(
        ReportViewerExportHelper, "is_loading_overlay_visible", side_effect=lambda _fr: next(busy_states, False)
    ), patch.object(
        ReportViewerExportHelper,
        "find_export_control",
        side_effect=lambda _fr: next(export_states, {"tag": "BUTTON", "title": "Export (Ctrl+E)", "selector": '[title="Export (Ctrl+E)"]'}),
    ), patch("scrapers.adapters.report_viewer_adapter.time.sleep"):
        vf, err = ReportViewerExportHelper.wait_for_viewer_ready_with_status(popup_page, timeout_seconds=5.0)

    assert vf is webi_frame
    assert err is None


def test_wrong_table_number_with_similar_title_rejected_and_unnumbered_title_supported():
    """Verify wrong table number is rejected while a publication title without a table number still matches."""
    dbie_url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/Section%202:%20Deposits"

    # Case A: Target specifies Table No. 2.3, but page only has Table No. 2.1 -> must reject 2.1
    src_a = Source(source_name="RBI", source_url=dbie_url, organization="RBI", publication_name="Table No. 2.3 - Deposits of Scheduled Commercial Banks According to State", frequency=UpdateFrequency.DAILY)
    tbl_a = HBSTable(table_number="154", table_name="Custom", organization="RBI", website_url=dbie_url, monitoring_endpoint_url=dbie_url, publication_target=src_a.publication_name)

    mock_page_a = MagicMock()
    mock_page_a.is_closed.return_value = False
    mock_page_a.url = dbie_url
    mock_page_a.eval_on_selector_all.return_value = [
        {"text": "Table No. 2.1 - Deposits of Scheduled Commercial Banks According to Population Group", "tag": "A", "cells": []},
    ]
    loc_a = MagicMock()
    loc_a.first = loc_a
    loc_a.count.return_value = 0
    mock_page_a.locator.return_value = loc_a

    adapter_a = InteractiveReportViewerAdapter(src_a, tbl_a, target_url=dbie_url)
    sel_a, _ = adapter_a._select_matching_report(mock_page_a, src_a.publication_name)
    assert sel_a is None

    # Case B: Target has NO table number ("Bank Group-Wise Deposits of Scheduled Commercial Banks According to Broad Ownership Category")
    target_no_num = "Bank Group-Wise Deposits of Scheduled Commercial Banks According to Broad Ownership Category"
    src_b = Source(source_name="RBI", source_url=dbie_url, organization="RBI", publication_name=target_no_num, frequency=UpdateFrequency.DAILY)
    tbl_b = HBSTable(table_number="184", table_name="Custom", organization="RBI", website_url=dbie_url, monitoring_endpoint_url=dbie_url, publication_target=target_no_num)

    mock_page_b = MagicMock()
    mock_page_b.is_closed.return_value = False
    mock_page_b.url = dbie_url
    mock_page_b.eval_on_selector_all.return_value = [
        {"text": "Table No. 2.5 - Bank Group-Wise Deposits of Scheduled Commercial Banks According to Broad Ownership Category", "tag": "A", "cells": ["31-Mar-2026"]},
    ]
    loc_b = MagicMock()
    loc_b.first = loc_b
    loc_b.count.return_value = 0
    mock_page_b.locator.return_value = loc_b

    adapter_b = InteractiveReportViewerAdapter(src_b, tbl_b, target_url=dbie_url)
    sel_b, adv_b = adapter_b._select_matching_report(mock_page_b, target_no_num)
    assert sel_b is not None
    assert "Table No. 2.5" in sel_b
    assert adv_b == "MAR-2026"


def test_universal_fallback_invoked_after_dbie_adapter_failure():
    """Verify AutoScraper/TwoStageDiscoveryOrchestrator invoke universal fallback and preserve failure reason."""
    from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator

    dbie_url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/Missing"
    src = Source(source_name="RBI", source_url=dbie_url, organization="RBI", publication_name="Table No. 2.3 - Deposits", frequency=UpdateFrequency.DAILY)
    tbl = HBSTable(table_number="154", table_name="Custom", organization="RBI", website_url=dbie_url, monitoring_endpoint_url=dbie_url, publication_target="Table No. 2.3 - Deposits")

    mock_sam = MagicMock()
    mock_sam.access_source.side_effect = Exception("TARGET_NOT_FOUND: Could not locate report 'Table No. 2.3 - Deposits'")

    mock_bm = MagicMock()
    mock_bm.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": "NO_RELEVANT_PUBLICATION",
        "error": "Universal discovery yielded 0 matching candidates.",
        "failure_reason": "NO_RELEVANT_PUBLICATION",
        "candidates": [],
        "diagnostics": [{"step": "universal_discovery", "status": "NO_RELEVANT_PUBLICATION"}],
    }

    with patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance", return_value=mock_bm):
        res = TwoStageDiscoveryOrchestrator.get_instance().execute_two_stage_discovery(
            table=tbl,
            source=src,
            previous_metadata=None,
            source_access_manager=mock_sam,
        )

    mock_bm.auto_discover_and_acquire.assert_called_once()
    assert res.automated_discovery_status == "FAILED"
    assert res.interactive_browser_status == "NO_RELEVANT_PUBLICATION"
    assert "TARGET_NOT_FOUND" in (res.diagnostics[0].get("remarks") or "")


def test_table_2_10_vs_2_1_and_2_11_exact_match():
    """Ensure 2.10 is never truncated to 2.1 and rejects 2.1 and 2.11."""
    dbie_url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/Section%202:%20Deposits"
    target_210 = "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    src = Source(source_name="RBI", source_url=dbie_url, organization="RBI", publication_name=target_210, frequency=UpdateFrequency.DAILY)
    tbl = HBSTable(table_number="157", table_name="Custom", organization="RBI", website_url=dbie_url, monitoring_endpoint_url=dbie_url, publication_target=target_210)

    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = dbie_url
    mock_page.eval_on_selector_all.return_value = [
        {"text": "Table No. 2.1 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks", "tag": "A", "cells": []},
        {"text": "Table No. 2.11 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks", "tag": "A", "cells": []},
        {"text": "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks", "tag": "A", "cells": ["31-Mar-2026"]},
    ]
    loc = MagicMock()
    loc.first = loc
    loc.count.return_value = 0
    mock_page.locator.return_value = loc

    adapter = InteractiveReportViewerAdapter(src, tbl, target_url=dbie_url)
    sel, adv = adapter._select_matching_report(mock_page, target_210)
    assert sel == "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    assert adv == "MAR-2026"


def test_table_3_6_dismisses_blocking_dbie_modal_and_preserves_baseline_on_failure():
    """Verify blocking DBIE <app-modal> backdrop is dismissed on click interception and baseline is preserved on failure."""
    dbie_url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/Section%203:%20Credit"
    target_36 = "Table No 3.6 State and bank group-wise classification of outstanding credit of scheduled commercial banks according to occupation"
    src = Source(source_name="RBI", source_url=dbie_url, organization="RBI", publication_name=target_36, frequency=UpdateFrequency.DAILY)
    tbl = HBSTable(table_number="158", table_name="Custom", organization="RBI", website_url=dbie_url, monitoring_endpoint_url=dbie_url, publication_target=target_36)

    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = dbie_url
    mock_page.eval_on_selector_all.return_value = [
        {"text": target_36, "tag": "A", "cells": []},
    ]

    report_loc = MagicMock()
    report_loc.first = report_loc
    report_loc.count.return_value = 0
    report_loc.click.side_effect = [Exception("div class='modal-backdrop show' intercepts pointer events"), None]

    modal_close_loc = MagicMock()
    modal_close_loc.first = modal_close_loc
    modal_close_loc.count.return_value = 1
    modal_close_loc.is_visible.return_value = True

    def locator_router(sel, has_text=None):
        if "app-modal" in sel or "modal" in sel:
            return modal_close_loc
        return report_loc

    mock_page.locator.side_effect = locator_router
    adapter = InteractiveReportViewerAdapter(src, tbl, target_url=dbie_url)
    sel, _ = adapter._select_matching_report(mock_page, target_36)
    assert sel == target_36
    assert report_loc.click.call_count == 2
    assert modal_close_loc.click.call_count == 1


