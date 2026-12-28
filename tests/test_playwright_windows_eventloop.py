"""Automated tests for Windows asyncio event loop policy compatibility,
Playwright Chromium lifecycle management, error diagnostics, and non-regression.
"""

from __future__ import annotations

import asyncio
import os
import platform
import sys
import threading
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest

from config.settings import settings
from scrapers.auto_scraper import AutoScraper
from scrapers.universal_discovery import UniversalDiscoveryEngine, UrlType
from services.browser_manager import (
    BrowserLaunchDiagnostic,
    BrowserManager,
    classify_browser_launch_error,
    discover_chromium_executable,
    ensure_windows_proactor_loop,
    get_browser_manager,
    get_event_loop_diagnostic_info,
    sanitize_diagnostic_text,
    stop_thread_playwright,
)
from utils.exceptions import ScraperError


@pytest.fixture(autouse=True)
def clean_thread_browser_state():
    """Ensure each test runs with clean thread-local Playwright state."""
    stop_thread_playwright()
    yield
    stop_thread_playwright()


# ============================================================================
# 1. Chromium launches successfully on Windows
# ============================================================================

def test_chromium_launches_successfully_on_windows():
    """Requirement 4.1: Chromium launches successfully on Windows."""
    ensure_windows_proactor_loop()

    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, timeout=20000)
        assert browser is not None
        assert browser.is_connected() is True
        version = browser.version
        assert version is not None and len(version) > 0

        page = browser.new_page()
        page.set_content("<html><body><h1>Windows Chromium Active</h1></body></html>")
        h1 = page.inner_text("h1")
        assert h1 == "Windows Chromium Active"

        page.close()
        browser.close()


# ============================================================================
# 2. Browser launches under the application's normal execution path
# ============================================================================

def test_browser_launches_under_application_normal_execution_path():
    """Requirement 4.2: Browser launches under the application's normal execution path."""
    mgr = get_browser_manager()

    test_url = "https://example.gov.in/portal"
    test_html = """
    <html>
      <head><title>RBI Publications Dashboard</title></head>
      <body>
        <div id="root">
          <a href="/reports/annual_2026.pdf">Annual Report 2026</a>
        </div>
      </body>
    </html>
    """

    # Test both tuple unpacking and direct PageSession proxy
    with mgr.page_session(test_url, timeout_ms=15000) as (page, context):
        page.set_content(test_html)
        title = page.title()
        assert title == "RBI Publications Dashboard"

        links = page.eval_on_selector_all("a", "els => els.map(e => e.href)")
        assert len(links) == 1

    # Direct variable access through PageSession proxy
    with mgr.page_session(test_url, timeout_ms=15000) as page_session:
        page_session.set_content(test_html)
        assert page_session.title() == "RBI Publications Dashboard"


# ============================================================================
# 3. Multiple discovery requests do not cause lifecycle conflicts
# ============================================================================

def test_multiple_discovery_requests_do_not_cause_lifecycle_conflicts():
    """Requirement 4.3: Multiple discovery requests (sequential and concurrent) do not cause greenlet or loop conflicts."""
    mgr = get_browser_manager()
    thread_results = []
    errors = []
    lock = threading.Lock()

    def run_worker(tid: int):
        try:
            with mgr.page_session(f"https://domain-{tid}.internal", timeout_ms=15000) as (page, context):
                page.set_content(f"<html><body><span>Worker {tid} Content</span></body></html>")
                text = page.inner_text("span")
                with lock:
                    thread_results.append((tid, text))
        except Exception as exc:
            with lock:
                errors.append(exc)

    threads = [
        threading.Thread(target=run_worker, args=(1,)),
        threading.Thread(target=run_worker, args=(2,)),
    ]

    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=25)

    assert len(errors) == 0, f"Concurrent browser execution failed: {errors}"
    assert len(thread_results) == 2
    assert sorted([r[0] for r in thread_results]) == [1, 2]


# ============================================================================
# 4. Browser shutdown works after successful acquisition
# ============================================================================

def test_browser_shutdown_works_after_successful_acquisition():
    """Requirement 4.4: Browser shutdown works after successful acquisition and cleans up all resources."""
    mgr = BrowserManager(max_concurrency=2, default_timeout_ms=10000)

    with mgr.page_session("https://example.com/test", timeout_ms=10000) as (page, ctx):
        page.set_content("<html><body>Shutdown Test</body></html>")
        assert "Shutdown Test" in page.inner_text("body")

    # Before shutdown, context was closed and removed
    assert len(mgr._active_contexts) == 0

    # Execute shutdown
    mgr.shutdown()
    assert mgr._is_closed is True
    assert len(mgr._thread_instances) == 0

    # Ensure calling after shutdown raises ScraperError cleanly
    with pytest.raises(ScraperError) as exc_info:
        mgr._ensure_browser()
    assert "shut down" in str(exc_info.value).lower()


# ============================================================================
# 5. Browser launch failures produce actionable diagnostics
# ============================================================================

def test_browser_launch_failures_produce_actionable_diagnostics():
    """Requirement 4.5: Browser launch failures produce structured, actionable diagnostics with tracebacks."""
    # Test 5a: NotImplementedError from incompatible event loop policy
    simulated_exc = NotImplementedError("asyncio.subprocess_exec not implemented on SelectorEventLoop")
    diag = classify_browser_launch_error(
        simulated_exc,
        executable_path=r"C:\fake\chrome.exe",
        traceback_str="Traceback:\n  File 'test.py', line 12, in <module>\n    raise NotImplementedError()",
        event_loop_policy="WindowsSelectorEventLoopPolicy",
        event_loop_type="_WindowsSelectorEventLoop (running)",
        stages=[{"stage": "EVENT_LOOP_POLICY_CHECK", "status": "FAILED"}],
    )

    assert diag.category == "EVENT_LOOP_INCOMPATIBILITY"
    assert "WindowsProactorEventLoopPolicy" in diag.remediation
    assert "WindowsSelectorEventLoop" in diag.summary
    assert diag.traceback is not None
    assert diag.event_loop_policy == "WindowsSelectorEventLoopPolicy"
    assert len(diag.stages) == 1

    # Test 5b: Sensitive credentials are never logged in diagnostics
    dirty_msg = "Error connecting to https://user:super_secret_pw@example.gov.in/api?token=secret_token_123"
    clean_msg = sanitize_diagnostic_text(dirty_msg)
    assert "super_secret_pw" not in clean_msg
    assert "secret_token_123" not in clean_msg
    assert ":***@" in clean_msg
    assert "token=***" in clean_msg


# ============================================================================
# 6. Linux/Render browser functionality remains intact
# ============================================================================

def test_linux_render_browser_functionality_remains_intact(monkeypatch):
    """Requirement 4.6: Linux/Render browser discovery and flags remain intact."""
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")

    # Ensure windows proactor call on Linux is a safe no-op
    # (should not raise or alter anything)
    ensure_windows_proactor_loop()

    # Verify Linux-specific diagnostic remediation
    missing_binary_exc = RuntimeError("Executable doesn't exist at /ms-playwright/chromium-1140/chrome-linux/chrome")
    diag = classify_browser_launch_error(missing_binary_exc)
    assert diag.category == "MISSING_CHROMIUM_BINARY"
    assert "--with-deps chromium" in diag.remediation
    assert "install_browser_dependencies.sh" in diag.remediation


# ============================================================================
# 7. Existing API, static HTML, and direct-document acquisition continue working
# ============================================================================

def test_existing_api_static_html_and_direct_doc_continue_working():
    """Requirement 4.7: Direct document URL discovery functions without triggering browser fallback."""
    direct_pdf_url = "https://statbureau.gov.in/reports/Monetary_Policy_Report_2026.pdf"
    sample_pdf_bytes = b"%PDF-1.7\nSample Publication PDF Content for Universal Discovery Test\n" + (b"0" * 512)

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = sample_pdf_bytes
    mock_resp.headers = {"Content-Type": "application/pdf", "Content-Length": str(len(sample_pdf_bytes))}

    with patch("scrapers.http_client.ProductionHTTPClient.send_request", return_value=mock_resp):
        engine = UniversalDiscoveryEngine(direct_pdf_url, resolve_dns=False)
        res = engine.inspect()

        assert res.website_accessible is True
        assert res.url_type == UrlType.DIRECT_DOCUMENT
        assert res.document_validated is True
        assert res.selected_candidate is not None
        assert res.selected_candidate.format == "PDF"
        assert res.selected_candidate.document_url == direct_pdf_url


def test_resilient_recovery_from_injected_selector_policy():
    """Verify BrowserManager.verify_headless_browser auto-recovers from WindowsSelectorEventLoopPolicy."""
    if sys.platform != "win32":
        pytest.skip("Windows-specific event loop recovery test")

    from services.browser_manager import stop_thread_playwright
    stop_thread_playwright()

    from asyncio import WindowsSelectorEventLoopPolicy
    asyncio.set_event_loop_policy(WindowsSelectorEventLoopPolicy())

    success, msg, details = BrowserManager.verify_headless_browser(timeout_ms=15000)
    assert success is True, f"Failed to recover from selector policy: {msg}"
    assert details["browser_version"] is not None
    assert details["event_loop_policy"] == "WindowsProactorEventLoopPolicy"
