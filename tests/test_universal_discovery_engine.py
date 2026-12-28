"""Comprehensive tests for Universal Publication Discovery and Acquisition Engine (all 14 scenarios)."""

from __future__ import annotations

import functools
import io
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Dict, Tuple

import openpyxl
import pytest
from playwright.sync_api import sync_playwright

from services.automated_strategy_runner import (
    AutomatedStrategyOutcome,
    AutomatedStrategyRunner,
    AutomatedStrategySpec,
)
from services.publication_matching_service import PublicationMatchingService
from services.universal_discovery_engine import (
    CandidateRankingService,
    InteractiveDiscoveryEngine,
    NavigationGraph,
    PublicationTitleMatcher,
    VisitedPageRegistry,
)


def _build_valid_xlsx(title: str, sheet: str = "Data", period: str = "Nov 2026") -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet
    ws.append([title])
    ws.append(["Period", "Rural", "Urban", "Combined"])
    ws.append([period, 185.2, 182.4, 183.9])
    ws.append(["Oct 2026", 184.1, 181.7, 183.0])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def _build_routes() -> Dict[str, Tuple[int, str, bytes]]:
    xlsx_direct = _build_valid_xlsx("Direct Wholesale Price Index")
    xlsx_nested = _build_valid_xlsx("Nested Category Inflation Report")
    xlsx_deep = _build_valid_xlsx("Deep Level 3 Monetary Survey")
    xlsx_page2 = _build_valid_xlsx("Paginated Industrial Production Index")
    xlsx_search = _build_valid_xlsx("Searchable Consumer Food Price Index")
    xlsx_js = _build_valid_xlsx("JS Rendered External Sector Report")
    xlsx_export = _build_valid_xlsx("Dashboard Export Balance of Payments")
    xlsx_popup = _build_valid_xlsx("Popup Viewer Fiscal Deficit Report")
    xlsx_blob = _build_valid_xlsx("Blob Export Credit Growth Report")

    routes: Dict[str, Tuple[int, str, bytes]] = {
        "/": (
            200,
            "text/html",
            b"""<html><head><title>Portal Home</title></head><body>
            <h1>Economic Statistics Portal</h1>
            <form action="/search" method="get">
              <input type="search" name="q" placeholder="Search publications" />
            </form>
            <ul>
              <li><a href="/files/direct_wpi.xlsx">Direct Wholesale Price Index</a></li>
              <li><a href="/cat/prices">Prices and Inflation Category</a></li>
              <li><a href="/cat/monetary">Monetary and Banking</a></li>
              <li><a href="/listing?page=1">All Publications Listing</a></li>
              <li><a href="/js-listing">Dynamic JS Publications</a></li>
              <li><a href="/dashboard-export">Interactive Dashboard Viewer</a></li>
              <li><a href="/popup-host">Popup Report Host</a></li>
              <li><a href="/blob-host">Blob Export Host</a></li>
              <li><a href="/broken-export">Broken HTML Export</a></li>
            </ul>
            </body></html>""",
        ),
        "/files/direct_wpi.xlsx": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_direct,
        ),
        "/cat/prices": (
            200,
            "text/html",
            b"""<html><body><h2>Prices Category</h2>
            <a href="/files/nested_inflation.xlsx">Nested Category Inflation Report</a>
            </body></html>""",
        ),
        "/files/nested_inflation.xlsx": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_nested,
        ),
        "/cat/monetary": (
            200,
            "text/html",
            b"""<html><body><h2>Monetary</h2>
            <a href="/cat/monetary/sub1">Banking Submenu</a>
            </body></html>""",
        ),
        "/cat/monetary/sub1": (
            200,
            "text/html",
            b"""<html><body><h3>Banking Submenu</h3>
            <a href="/cat/monetary/sub1/deep">Detailed Surveys</a>
            </body></html>""",
        ),
        "/cat/monetary/sub1/deep": (
            200,
            "text/html",
            b"""<html><body><h4>Detailed Surveys</h4>
            <a href="/files/deep_monetary.xlsx">Deep Level 3 Monetary Survey</a>
            </body></html>""",
        ),
        "/files/deep_monetary.xlsx": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_deep,
        ),
        "/listing?page=1": (
            200,
            "text/html",
            b"""<html><body><h2>Publications Page 1</h2>
            <a href="/files/unrelated1.xlsx">Weekly Statistical Supplement</a>
            <a href="/listing?page=2" rel="next">Next</a>
            </body></html>""",
        ),
        "/listing?page=2": (
            200,
            "text/html",
            b"""<html><body><h2>Publications Page 2</h2>
            <a href="/files/paginated_iip.xlsx">Paginated Industrial Production Index</a>
            </body></html>""",
        ),
        "/files/paginated_iip.xlsx": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_page2,
        ),
        "/search": (
            200,
            "text/html",
            b"""<html><body><h2>Search Results</h2>
            <a href="/files/search_cfpi.xlsx">Searchable Consumer Food Price Index</a>
            </body></html>""",
        ),
        "/files/search_cfpi.xlsx": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_search,
        ),
        "/js-listing": (
            200,
            "text/html",
            b"""<html><body><h2>JS Publications</h2><div id="list"></div>
            <script>
              document.getElementById('list').innerHTML =
                '<a href="/files/js_external.xlsx">JS Rendered External Sector Report</a>';
            </script></body></html>""",
        ),
        "/files/js_external.xlsx": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_js,
        ),
        "/dashboard-export": (
            200,
            "text/html",
            b"""<html><body><h2>Interactive Dashboard Export</h2>
            <button onclick="window.location='/files/dashboard_bop.xlsx'">Export</button>
            </body></html>""",
        ),
        "/files/dashboard_bop.xlsx": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_export,
        ),
        "/popup-host": (
            200,
            "text/html",
            b"""<html><body><h2>Popup Host</h2>
            <button onclick="window.open('/popup-viewer', '_blank')">Export</button>
            </body></html>""",
        ),
        "/popup-viewer": (
            200,
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            xlsx_popup,
        ),
        "/blob-host": (
            200,
            "text/html",
            (
                "<html><body><h2>Blob Export Host</h2>"
                "<button id='exp' onclick='doBlob()'>Export</button>"
                "<script>function doBlob(){ "
                "const b64='" + __import__("base64").b64encode(xlsx_blob).decode("ascii") + "';"
                "const bin=atob(b64); const arr=new Uint8Array(bin.length);"
                "for(let i=0;i<bin.length;i++) arr[i]=bin.charCodeAt(i);"
                "const blob=new Blob([arr], {type:'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'});"
                "const u=URL.createObjectURL(blob); URL.revokeObjectURL(u); }"
                "</script></body></html>"
            ).encode("utf-8"),
        ),
        "/broken-export": (
            200,
            "text/html",
            b"""<html><body><h2>Broken Export</h2>
            <a href="/files/fake.xlsx">Broken HTML Export Document</a>
            </body></html>""",
        ),
        "/files/fake.xlsx": (
            200,
            "text/html",
            b"<html><body><h1>404 Error Page Disguised as Excel</h1></body></html>",
        ),
    }
    return routes


class _FixtureHandler(BaseHTTPRequestHandler):
    routes: Dict[str, Tuple[int, str, bytes]] = {}

    def do_GET(self) -> None:
        path = self.path
        if path.startswith("/search?"):
            path = "/search"
        entry = self.routes.get(path)
        if not entry:
            self.send_response(404)
            self.end_headers()
            return
        status, ctype, body = entry
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        if path.startswith("/files/") or path == "/popup-viewer":
            fname = path.split("/")[-1]
            if not fname.endswith(".xlsx"):
                fname = "popup.xlsx"
            self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args) -> None:
        return


@pytest.fixture(scope="module")
def local_portal_url():
    _FixtureHandler.routes = _build_routes()
    server = ThreadingHTTPServer(("127.0.0.1", 0), _FixtureHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


def test_publication_title_matcher_and_custom_table_name_isolation():
    # Exact / punctuation / abbreviation matching
    assert PublicationTitleMatcher.match(
        "Consumer Price Index - Rural, Urban, Combined (All India)",
        "CPI - Rural / Urban / Combined (All-India)",
    ).matched is True

    # Generic terms alone must not match unrelated publications
    generic_only = PublicationTitleMatcher.match(
        "Consumer Price Index - Rural, Urban, Combined (All India)",
        "RBI Consumer Price Index for Industrial Workers",
    )
    assert generic_only.matched is False

    # Geography conflict must not match
    geo_conflict = PublicationTitleMatcher.match(
        "Consumer Price Index - Rural, Urban, Combined (All India)",
        "Consumer Price Index - Rural, Urban, Combined (State-Wise)",
    )
    assert geo_conflict.matched is False

    # Custom table_name must not override expected_publication_title
    summary = PublicationMatchingService.match_and_rank(
        candidates=[
            {"title": "Direct Wholesale Price Index", "document_url": "https://example.org/wpi.xlsx"},
            {"title": "Custom Label Report", "document_url": "https://example.org/custom.xlsx"},
        ],
        expected_publication_title="Direct Wholesale Price Index",
        table_name="Custom Label Report",
    )
    assert summary.matched_candidates
    assert summary.matched_candidates[0]["title"] == "Direct Wholesale Price Index"


def test_visited_registry_and_navigation_graph_prevent_loops():
    reg = VisitedPageRegistry()
    graph = NavigationGraph(registry=reg)
    assert graph.add_destination("https://example.com/a/?b=2&a=1#frag", "A", depth=0, score=0.5)
    assert not graph.add_destination("https://example.com/a?a=1&b=2", "A dup", depth=0, score=0.9)
    node = graph.pop_next()
    assert node is not None
    reg.mark_visited(node.url, dom_text="hello world")
    assert reg.is_visited("https://example.com/a?a=1&b=2")
    assert reg.is_dom_seen("hello world")
    assert graph.pop_next() is None


def test_scenarios_1_to_9_and_13_14_interactive_discovery(local_portal_url, monkeypatch):
    # Allow localhost in SSRF validator for local test fixture server
    monkeypatch.setattr("services.universal_discovery_engine.validate_safe_url", lambda u: (True, None))

    engine = InteractiveDiscoveryEngine(max_depth=4, max_pages=20, max_pagination_hops=4)
    cases = [
        ("1_direct", "/", "Direct Wholesale Price Index", "BASELINE_ESTABLISHED", "XLSX"),
        ("2_nested", "/", "Nested Category Inflation Report", "BASELINE_ESTABLISHED", "XLSX"),
        ("3_deep_3_levels", "/", "Deep Level 3 Monetary Survey", "BASELINE_ESTABLISHED", "XLSX"),
        ("4_pagination", "/listing?page=1", "Paginated Industrial Production Index", "BASELINE_ESTABLISHED", "XLSX"),
        ("5_search", "/", "Searchable Consumer Food Price Index", "BASELINE_ESTABLISHED", "XLSX"),
        ("6_js_rendered", "/js-listing", "JS Rendered External Sector Report", "BASELINE_ESTABLISHED", "XLSX"),
        ("7_dashboard_export", "/dashboard-export", "Interactive Dashboard Viewer", "DISCOVERY_FAILED", None),
        ("13_not_found", "/", "Nonexistent Completely Unrelated Publication XYZ", "DISCOVERY_FAILED", None),
        ("14_invalid_html", "/broken-export", "Broken HTML Export Document", "INVALID_ARTIFACT", "HTML"),
    ]

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for name, path, pub_title, expected_status, expected_fmt in cases:
                ctx = browser.new_context(accept_downloads=True)
                pg = ctx.new_page()
                trace = engine.discover_and_acquire(pg, ctx, f"{local_portal_url}{path}", pub_title)
                assert trace.final_status == expected_status, f"{name}: got {trace.final_status} ({trace.failure_reason})"
                assert trace.starting_url == f"{local_portal_url}{path}"
                assert trace.publication_title == pub_title
                assert trace.discovery_paths_inspected
                if expected_status == "BASELINE_ESTABLISHED":
                    assert trace.byte_size > 0
                    assert trace.document_format == expected_fmt
                    assert trace.sha256 and len(trace.sha256) == 64
                    assert trace.validation_result == "VALID"
                ctx.close()

            # Scenario 7b, 8, 9: direct viewer/export/popup/blob capture via ReportViewerHandler
            from services.universal_discovery_engine import ReportViewerHandler
            for path, expected_mech in (
                ("/dashboard-export", "BROWSER_DOWNLOAD"),
                ("/popup-host", "BROWSER_DOWNLOAD"),
                ("/blob-host", "BLOB_EXPORT"),
            ):
                ctx = browser.new_context(accept_downloads=True)
                from services.universal_discovery_engine import DocumentExportHandler
                DocumentExportHandler.install_blob_hook(ctx)
                pg = ctx.new_page()
                pg.goto(f"{local_portal_url}{path}", wait_until="domcontentloaded")
                res = ReportViewerHandler.find_and_export(pg, timeout_ms=8000)
                assert res.success is True, f"{path}: {res.failure_reason}"
                assert len(res.raw_bytes) > 0
                assert res.mechanism in (expected_mech, "XHR_RESPONSE", "POPUP_EXPORT")
                ctx.close()
        finally:
            browser.close()


def test_publication_title_matcher_distinguishes_table_numbers_2_1_vs_2_10_vs_2_11():
    target = "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    m_21 = PublicationTitleMatcher.match(
        target, "Table No. 2.1 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_210 = PublicationTitleMatcher.match(
        target, "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_211 = PublicationTitleMatcher.match(
        target, "Table No. 2.11 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    assert m_21.matched is False
    assert "2.1" in m_21.reason and "2.10" in m_21.reason
    assert m_210.matched is True and m_210.score == 1.0
    assert m_211.matched is False
    assert "2.11" in m_211.reason and "2.10" in m_211.reason


def test_universal_engine_traverses_nested_spa_folder_and_preserves_failure_reason():
    from unittest.mock import MagicMock, patch
    from services.universal_discovery_engine import InteractiveDiscoveryEngine, ExportCaptureResult

    engine = InteractiveDiscoveryEngine(max_pages=4, max_depth=3, max_pagination_hops=1)
    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR"
    mock_ctx = MagicMock()
    mock_ctx.pages = [mock_page]

    # Step 1: folder link with partial match >= 0.25; Step 2: leaf report fails export -> failure_reason preserved
    snaps = [
        {
            "title": "DBIE",
            "bodyText": "Basic Statistical Return Deposits",
            "links": [],
            "clickables": [{"text": "Section 2: Deposits of Scheduled Commercial Banks", "uid": "uid-1", "parentCtx": ""}],
            "hasSearch": False,
        },
        {
            "title": "Section 2",
            "bodyText": "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
            "links": [],
            "clickables": [{"text": "Table No. 2.10 - Deposits of Scheduled Commercial Banks", "uid": "uid-2", "parentCtx": "Section 2"}],
            "hasSearch": False,
        },
    ]

    def fake_click(pg, ctx, cand, trace, clicked_keys):
        clicked_keys.add((cand.selector_hint or cand.title).lower())
        if "Section 2" in cand.title:
            pg.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR/Section2"
            return ExportCaptureResult(success=False, failure_reason="Folder navigation"), pg
        return ExportCaptureResult(success=False, failure_reason="EXPORT_CONTROL_NOT_READY"), pg

    with patch.object(engine, "_wait_for_spa_content_ready"), patch.object(
        engine, "_extract_page_snapshot", side_effect=snaps
    ), patch.object(engine, "_click_interactive_candidate", side_effect=fake_click), patch.object(
        engine, "_try_pagination_next", return_value=False
    ):
        trace = engine.discover_and_acquire(
            mock_page,
            mock_ctx,
            "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR",
            "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
        )

    assert len(trace.discovery_paths_inspected) == 2
    assert trace.selected_candidate == "Table No. 2.10 - Deposits of Scheduled Commercial Banks"
    assert trace.final_status == "DISCOVERY_FAILED"
    assert trace.failure_reason == "EXPORT_CONTROL_NOT_READY"


def test_scenarios_10_to_12_automated_pipeline_exhaustion():
    # Scenario 10 & 11: First automated strategy fails, later automated strategy succeeds without browser
    runner = AutomatedStrategyRunner()
    calls = []

    def fail_first():
        calls.append("first")
        return AutomatedStrategyOutcome(succeeded=False, error_message="First method not applicable")

    def succeed_second():
        calls.append("second")
        return AutomatedStrategyOutcome(succeeded=True, artifact=b"PK\x03\x04valid", artifact_acquired=True, validation_passed=True)

    res = runner.run(
        [
            AutomatedStrategySpec(name="Direct HTTP", is_applicable=lambda: (True, None), execute=fail_first),
            AutomatedStrategySpec(name="Static HTML", is_applicable=lambda: (True, None), execute=succeed_second),
        ]
    )
    assert res.success is True
    assert res.winning_strategy == "Static HTML"
    assert calls == ["first", "second"]

    # Scenario 12: All automated strategies fail -> exhaustive attempts recorded before Stage 2
    res_fail = runner.run(
        [
            AutomatedStrategySpec(name="Direct HTTP", is_applicable=lambda: (True, None), execute=fail_first),
            AutomatedStrategySpec(
                name="Static HTML",
                is_applicable=lambda: (True, None),
                execute=lambda: AutomatedStrategyOutcome(succeeded=False, error_message="No link on static page"),
            ),
        ]
    )
    assert res_fail.success is False
    assert len(res_fail.attempts) == 2


def test_exhaustive_traversal_5_sections_10_listings_and_discovery_incomplete(local_portal_url, monkeypatch):
    """Verify 5 unrelated sections + 3 nested levels + 10 listings + later page + DISCOVERY_INCOMPLETE."""
    monkeypatch.setattr("services.universal_discovery_engine.validate_safe_url", lambda u: (True, None))

    # Add a 5-section + 3-nested-level + 10-listing portal route set dynamically
    target_xlsx = _build_valid_xlsx("Target Regional Credit Survey")
    extra_routes = {
        "/exhaustive": (
            200,
            "text/html",
            b"""<html><body>
            <a href="/ex/sec1">Unrelated Section 1</a>
            <a href="/ex/sec2">Unrelated Section 2</a>
            <a href="/ex/sec3">Unrelated Section 3</a>
            <a href="/ex/sec4">Unrelated Section 4</a>
            <a href="/ex/sec5">Unrelated Section 5</a>
            <a href="/ex/cat1">Credit and Banking Surveys</a>
            </body></html>""",
        ),
        "/ex/sec1": (200, "text/html", b"<html><body><a href='/ex/u1.xlsx'>Unrelated Item 1</a><a href='/ex/u2.xlsx'>Unrelated Item 2</a></body></html>"),
        "/ex/sec2": (200, "text/html", b"<html><body><a href='/ex/u3.xlsx'>Unrelated Item 3</a><a href='/ex/u4.xlsx'>Unrelated Item 4</a></body></html>"),
        "/ex/sec3": (200, "text/html", b"<html><body><a href='/ex/u5.xlsx'>Unrelated Item 5</a><a href='/ex/u6.xlsx'>Unrelated Item 6</a></body></html>"),
        "/ex/sec4": (200, "text/html", b"<html><body><a href='/ex/u7.xlsx'>Unrelated Item 7</a><a href='/ex/u8.xlsx'>Unrelated Item 8</a></body></html>"),
        "/ex/sec5": (200, "text/html", b"<html><body><a href='/ex/u9.xlsx'>Unrelated Item 9</a><a href='/ex/u10.xlsx'>Unrelated Item 10</a></body></html>"),
        "/ex/cat1": (200, "text/html", b"<html><body><a href='/ex/cat1/sub'>Regional Banking Subcategory</a></body></html>"),
        "/ex/cat1/sub": (200, "text/html", b"<html><body><a href='/ex/cat1/sub/list?p=1'>Survey Listings</a></body></html>"),
        "/ex/cat1/sub/list?p=1": (200, "text/html", b"<html><body><a href='/ex/u1.xlsx'>Old Bulletin</a><a href='/ex/cat1/sub/list?p=2' rel='next'>Next</a></body></html>"),
        "/ex/cat1/sub/list?p=2": (200, "text/html", b"<html><body><a href='/ex/target_credit.xlsx'>Target Regional Credit Survey</a></body></html>"),
        "/ex/target_credit.xlsx": (200, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", target_xlsx),
    }
    _FixtureHandler.routes.update(extra_routes)

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(accept_downloads=True)
            pg = ctx.new_page()

            # 1. Exhaustive traversal finds the target across 5 unrelated sections, 3 nested levels, and page 2
            engine = InteractiveDiscoveryEngine(max_depth=5, max_pages=20, max_pagination_hops=4)
            trace = engine.discover_and_acquire(pg, ctx, f"{local_portal_url}/exhaustive", "Target Regional Credit Survey")
            assert trace.final_status == "BASELINE_ESTABLISHED", trace.failure_reason
            assert trace.byte_size == len(target_xlsx)
            assert trace.sha256 and len(trace.sha256) == 64
            assert len(trace.discovery_paths_inspected) >= 4

            # 2. When max_pages limit is reached with unvisited branches remaining -> DISCOVERY_INCOMPLETE
            tight_engine = InteractiveDiscoveryEngine(max_depth=5, max_pages=2, max_pagination_hops=1)
            trace_inc = tight_engine.discover_and_acquire(pg, ctx, f"{local_portal_url}/exhaustive", "Completely Absent Target XYZ")
            assert trace_inc.final_status == "DISCOVERY_INCOMPLETE"
            ctx.close()
        finally:
            browser.close()


def test_publication_title_matcher_distinguishes_table_numbers_2_1_vs_2_10_vs_2_11():
    target = "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    m_21 = PublicationTitleMatcher.match(
        target, "Table No. 2.1 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_210 = PublicationTitleMatcher.match(
        target, "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_211 = PublicationTitleMatcher.match(
        target, "Table No. 2.11 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    assert m_21.matched is False
    assert "2.1" in m_21.reason and "2.10" in m_21.reason
    assert m_210.matched is True and m_210.score == 1.0
    assert m_211.matched is False
    assert "2.11" in m_211.reason and "2.10" in m_211.reason


def test_universal_engine_traverses_nested_spa_folder_and_preserves_failure_reason():
    from unittest.mock import MagicMock, patch
    from services.universal_discovery_engine import InteractiveDiscoveryEngine, ExportCaptureResult

    engine = InteractiveDiscoveryEngine(max_pages=4, max_depth=3, max_pagination_hops=1)
    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR"
    mock_ctx = MagicMock()
    mock_ctx.pages = [mock_page]

    # Step 1: folder link with partial match >= 0.25; Step 2: leaf report fails export -> failure_reason preserved
    snaps = [
        {
            "title": "DBIE",
            "bodyText": "Basic Statistical Return Deposits",
            "links": [],
            "clickables": [{"text": "Section 2: Deposits of Scheduled Commercial Banks", "uid": "uid-1", "parentCtx": ""}],
            "hasSearch": False,
        },
        {
            "title": "Section 2",
            "bodyText": "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
            "links": [],
            "clickables": [{"text": "Table No. 2.10 - Deposits of Scheduled Commercial Banks", "uid": "uid-2", "parentCtx": "Section 2"}],
            "hasSearch": False,
        },
    ]

    def fake_click(pg, ctx, cand, trace, clicked_keys):
        clicked_keys.add((cand.selector_hint or cand.title).lower())
        if "Section 2" in cand.title:
            pg.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR/Section2"
            return ExportCaptureResult(success=False, failure_reason="Folder navigation"), pg
        return ExportCaptureResult(success=False, failure_reason="EXPORT_CONTROL_NOT_READY"), pg

    with patch.object(engine, "_wait_for_spa_content_ready"), patch.object(
        engine, "_extract_page_snapshot", side_effect=snaps
    ), patch.object(engine, "_click_interactive_candidate", side_effect=fake_click), patch.object(
        engine, "_try_pagination_next", return_value=False
    ):
        trace = engine.discover_and_acquire(
            mock_page,
            mock_ctx,
            "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR",
            "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
        )

    assert len(trace.discovery_paths_inspected) == 2
    assert trace.selected_candidate == "Table No. 2.10 - Deposits of Scheduled Commercial Banks"
    assert trace.final_status == "DISCOVERY_FAILED"
    assert trace.failure_reason == "EXPORT_CONTROL_NOT_READY"


def test_delayed_export_control_and_viewer_closure_after_download(local_portal_url, monkeypatch):
    """Verify delayed export button (500ms) is detected and viewer closing after download still succeeds."""
    from services.universal_discovery_engine import DocumentExportHandler, ReportViewerHandler

    monkeypatch.setattr("services.universal_discovery_engine.validate_safe_url", lambda u: (True, None))
    delayed_xlsx = _build_valid_xlsx("Delayed Export Report")
    _FixtureHandler.routes["/delayed-export"] = (
        200,
        "text/html",
        b"""<html><body><h2>Async Viewer</h2><div id="toolbar"></div>
        <script>
          setTimeout(() => {
            const btn = document.createElement('button');
            btn.innerText = 'Export';
            btn.onclick = () => {
              window.location = '/files/delayed_rep.xlsx';
              setTimeout(() => { window.close(); }, 300);
            };
            document.getElementById('toolbar').appendChild(btn);
          }, 500);
        </script></body></html>""",
    )
    _FixtureHandler.routes["/files/delayed_rep.xlsx"] = (
        200,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        delayed_xlsx,
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(accept_downloads=True)
            DocumentExportHandler.install_blob_hook(ctx)
            pg = ctx.new_page()
            pg.goto(f"{local_portal_url}/delayed-export", wait_until="domcontentloaded")
            res = ReportViewerHandler.find_and_export(pg, timeout_ms=8000)
            assert res.success is True, res.failure_reason
            assert res.raw_bytes == delayed_xlsx
            ctx.close()
        finally:
            browser.close()


def test_publication_title_matcher_distinguishes_table_numbers_2_1_vs_2_10_vs_2_11():
    target = "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    m_21 = PublicationTitleMatcher.match(
        target, "Table No. 2.1 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_210 = PublicationTitleMatcher.match(
        target, "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_211 = PublicationTitleMatcher.match(
        target, "Table No. 2.11 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    assert m_21.matched is False
    assert "2.1" in m_21.reason and "2.10" in m_21.reason
    assert m_210.matched is True and m_210.score == 1.0
    assert m_211.matched is False
    assert "2.11" in m_211.reason and "2.10" in m_211.reason


def test_universal_engine_traverses_nested_spa_folder_and_preserves_failure_reason():
    from unittest.mock import MagicMock, patch
    from services.universal_discovery_engine import InteractiveDiscoveryEngine, ExportCaptureResult

    engine = InteractiveDiscoveryEngine(max_pages=4, max_depth=3, max_pagination_hops=1)
    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR"
    mock_ctx = MagicMock()
    mock_ctx.pages = [mock_page]

    # Step 1: folder link with partial match >= 0.25; Step 2: leaf report fails export -> failure_reason preserved
    snaps = [
        {
            "title": "DBIE",
            "bodyText": "Basic Statistical Return Deposits",
            "links": [],
            "clickables": [{"text": "Section 2: Deposits of Scheduled Commercial Banks", "uid": "uid-1", "parentCtx": ""}],
            "hasSearch": False,
        },
        {
            "title": "Section 2",
            "bodyText": "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
            "links": [],
            "clickables": [{"text": "Table No. 2.10 - Deposits of Scheduled Commercial Banks", "uid": "uid-2", "parentCtx": "Section 2"}],
            "hasSearch": False,
        },
    ]

    def fake_click(pg, ctx, cand, trace, clicked_keys):
        clicked_keys.add((cand.selector_hint or cand.title).lower())
        if "Section 2" in cand.title:
            pg.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR/Section2"
            return ExportCaptureResult(success=False, failure_reason="Folder navigation"), pg
        return ExportCaptureResult(success=False, failure_reason="EXPORT_CONTROL_NOT_READY"), pg

    with patch.object(engine, "_wait_for_spa_content_ready"), patch.object(
        engine, "_extract_page_snapshot", side_effect=snaps
    ), patch.object(engine, "_click_interactive_candidate", side_effect=fake_click), patch.object(
        engine, "_try_pagination_next", return_value=False
    ):
        trace = engine.discover_and_acquire(
            mock_page,
            mock_ctx,
            "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR",
            "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
        )

    assert len(trace.discovery_paths_inspected) == 2
    assert trace.selected_candidate == "Table No. 2.10 - Deposits of Scheduled Commercial Banks"
    assert trace.final_status == "DISCOVERY_FAILED"
    assert trace.failure_reason == "EXPORT_CONTROL_NOT_READY"


def test_spa_click_only_portal_without_hrefs(local_portal_url, monkeypatch):
    """Verify InteractiveDiscoveryEngine discovers & exports click-only SPA/SAP elements without href."""
    monkeypatch.setattr("services.universal_discovery_engine.validate_safe_url", lambda u: (True, None))
    spa_xlsx = _build_valid_xlsx("Consumer Price Index - Rural, Urban, Combined (All India)")
    _FixtureHandler.routes["/spa-portal"] = (
        200,
        "text/html",
        b"""<html><body><h2>SPA Report Tree</h2><div id="tree">Loading...</div>
        <script>
          setTimeout(() => {
            document.getElementById('tree').innerHTML = `
              <table>
                <tr><td><span class="repNameLink" style="cursor:pointer" onclick="window.open('/spa-viewer', '_blank')">Wholesale Price Index (Monthly)</span></td></tr>
                <tr><td><span class="repNameLink" style="cursor:pointer" onclick="window.open('/spa-viewer', '_blank')">Consumer Price Index - Rural, Urban, Combined (All India)</span></td></tr>
              </table>
            `;
          }, 450);
        </script></body></html>""",
    )
    _FixtureHandler.routes["/spa-viewer"] = (
        200,
        "text/html",
        b"""<html><body><h3>SAP WebI Viewer</h3>
        <button onclick="document.getElementById('dlg').style.display='block'">Export</button>
        <div id="dlg" role="dialog" style="display:none">
          <button onclick="window.location='/files/spa_cpi.xlsx'">OK</button>
        </div></body></html>""",
    )
    _FixtureHandler.routes["/files/spa_cpi.xlsx"] = (
        200,
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        spa_xlsx,
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            ctx = browser.new_context(accept_downloads=True)
            pg = ctx.new_page()
            engine = InteractiveDiscoveryEngine(max_depth=3, max_pages=10, max_pagination_hops=2)
            trace = engine.discover_and_acquire(
                pg,
                ctx,
                f"{local_portal_url}/spa-portal",
                "Consumer Price Index - Rural, Urban, Combined (All India)",
            )
            assert trace.final_status == "BASELINE_ESTABLISHED", trace.failure_reason
            assert trace.selected_candidate == "Consumer Price Index - Rural, Urban, Combined (All India)"
            assert trace.byte_size == len(spa_xlsx)
            assert trace.document_format == "XLSX"
            assert trace.sha256 and len(trace.sha256) == 64
            assert any(p.startswith("click:") for p in trace.discovery_paths_inspected)
            ctx.close()
        finally:
            browser.close()


def test_publication_title_matcher_distinguishes_table_numbers_2_1_vs_2_10_vs_2_11():
    target = "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    m_21 = PublicationTitleMatcher.match(
        target, "Table No. 2.1 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_210 = PublicationTitleMatcher.match(
        target, "Table No. 2.10 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    m_211 = PublicationTitleMatcher.match(
        target, "Table No. 2.11 - Population Group and Bank Group-Wise Deposits of Scheduled Commercial Banks"
    )
    assert m_21.matched is False
    assert "2.1" in m_21.reason and "2.10" in m_21.reason
    assert m_210.matched is True and m_210.score == 1.0
    assert m_211.matched is False
    assert "2.11" in m_211.reason and "2.10" in m_211.reason


def test_universal_engine_traverses_nested_spa_folder_and_preserves_failure_reason():
    from unittest.mock import MagicMock, patch
    from services.universal_discovery_engine import InteractiveDiscoveryEngine, ExportCaptureResult

    engine = InteractiveDiscoveryEngine(max_pages=4, max_depth=3, max_pagination_hops=1)
    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR"
    mock_ctx = MagicMock()
    mock_ctx.pages = [mock_page]

    # Step 1: folder link with partial match >= 0.25; Step 2: leaf report fails export -> failure_reason preserved
    snaps = [
        {
            "title": "DBIE",
            "bodyText": "Basic Statistical Return Deposits",
            "links": [],
            "clickables": [{"text": "Section 2: Deposits of Scheduled Commercial Banks", "uid": "uid-1", "parentCtx": ""}],
            "hasSearch": False,
        },
        {
            "title": "Section 2",
            "bodyText": "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
            "links": [],
            "clickables": [{"text": "Table No. 2.10 - Deposits of Scheduled Commercial Banks", "uid": "uid-2", "parentCtx": "Section 2"}],
            "hasSearch": False,
        },
    ]

    def fake_click(pg, ctx, cand, trace, clicked_keys):
        clicked_keys.add((cand.selector_hint or cand.title).lower())
        if "Section 2" in cand.title:
            pg.url = "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR/Section2"
            return ExportCaptureResult(success=False, failure_reason="Folder navigation"), pg
        return ExportCaptureResult(success=False, failure_reason="EXPORT_CONTROL_NOT_READY"), pg

    with patch.object(engine, "_wait_for_spa_content_ready"), patch.object(
        engine, "_extract_page_snapshot", side_effect=snaps
    ), patch.object(engine, "_click_interactive_candidate", side_effect=fake_click), patch.object(
        engine, "_try_pagination_next", return_value=False
    ):
        trace = engine.discover_and_acquire(
            mock_page,
            mock_ctx,
            "https://data.rbi.org.in/DBIE/#/dbie/reports/Publication/BSR",
            "Table No. 2.10 - Deposits of Scheduled Commercial Banks",
        )

    assert len(trace.discovery_paths_inspected) == 2
    assert trace.selected_candidate == "Table No. 2.10 - Deposits of Scheduled Commercial Banks"
    assert trace.final_status == "DISCOVERY_FAILED"
    assert trace.failure_reason == "EXPORT_CONTROL_NOT_READY"
