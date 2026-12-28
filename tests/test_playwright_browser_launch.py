"""Comprehensive unit and integration tests for Playwright browser automation launch,
error diagnostics, safe retries, and dynamic publication acquisition.
"""

from __future__ import annotations

import os
import platform
import sys
from datetime import datetime, timezone
from typing import Any, Dict
from unittest.mock import MagicMock, Mock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from config.settings import settings
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringState,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.auto_scraper import AutoScraper
from scrapers.playwright_scraper import PlaywrightScraper
from services.browser_manager import (
    BrowserLaunchDiagnostic,
    BrowserManager,
    classify_browser_launch_error,
    discover_chromium_executable,
    get_browser_manager,
    stop_thread_playwright,
)
from utils.exceptions import ScraperError


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture(autouse=True)
def clean_thread_playwright_state():
    """Ensure mock or real Playwright instances do not leak across test boundaries."""
    yield
    stop_thread_playwright()


@pytest.fixture
def db_session() -> Session:
    """Isolated in-memory SQLite database session."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def sample_source_and_table(db_session: Session):
    """Fixture providing a mock source and HBS table configured with AUTO override."""
    source = Source(
        id=777,
        source_name="Dynamic Portal Source",
        organization="Ministry of Statistics",
        frequency=UpdateFrequency.ANNUAL,
        source_url="https://example.gov.in/portal",
        publication_name="Annual Dynamic Report",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db_session.add(source)
    db_session.flush()

    table = HBSTable(
        id=888,
        table_number="777",
        table_name="Table 777 - Dynamic Data",
        source_id=source.id,
        frequency=UpdateFrequency.ANNUAL,
        monitoring_endpoint_url="https://example.gov.in/portal/dynamic",
        access_method="AUTO",
        target_type="DOCUMENT",
        publication_target="Annual Dynamic Report",
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    return source, table


# ============================================================================
# 1. Minimal Headless Chromium Launch Verification
# ============================================================================

def test_minimal_headless_chromium_launch_verification():
    """Requirement 5: Verify browser launch with a minimal headless Chromium test.

    Launches headless Chromium, opens a blank page, executes navigator.userAgent,
    and guarantees all resources are cleaned up.
    """
    success, message, details = BrowserManager.verify_headless_browser(timeout_ms=20000)

    assert success is True, f"Headless Chromium verification failed: {message}"
    assert "Headless Chromium verified successfully" in message
    assert details["browser_version"] is not None
    assert details["user_agent"] is not None
    assert "HeadlessChrome" in details["user_agent"] or "Chrome" in details["user_agent"]
    assert details["platform"] is not None
    assert details["python_executable"] == sys.executable


# ============================================================================
# 2. Error Diagnostics Classification and Remediation Tests
# ============================================================================

def test_classify_missing_chromium_binary_error():
    """Requirement 2 & 7: Categorize missing Chromium binary with actionable remediation."""
    simulated_exc = RuntimeError(
        "Executable doesn't exist at C:\\Users\\user\\AppData\\Local\\ms-playwright\\chromium-1140\\chrome-win\\chrome.exe\n"
        "Please run the following command to download new browsers:\n\n    playwright install"
    )

    diag = classify_browser_launch_error(simulated_exc)

    assert diag.category == "MISSING_CHROMIUM_BINARY"
    assert "binary was not found" in diag.summary.lower()
    assert "playwright install" in diag.remediation
    assert diag.platform is not None
    assert "RuntimeError" in diag.underlying_exception


def test_classify_missing_system_dependencies_error():
    """Requirement 4 & 7: Categorize missing Linux OS libraries with package remediation."""
    simulated_exc = Exception(
        "Host system is missing dependencies to run browsers.\n"
        "Missing libraries:\n"
        "  libnss3.so\n  libatk-1.0.so.0\n  libasound.so.2\n"
        "Please install them with: playwright install-deps chromium"
    )

    diag = classify_browser_launch_error(simulated_exc)

    assert diag.category == "MISSING_SYSTEM_DEPENDENCIES"
    assert "missing required shared system libraries" in diag.summary.lower()
    assert "playwright install-deps chromium" in diag.remediation
    assert "libnss3" in diag.remediation


def test_classify_sandbox_or_permission_error():
    """Requirement 7: Categorize container sandbox and permission failures."""
    simulated_exc = PermissionError("[Errno 13] Permission denied: '/usr/bin/chromium' or sandbox initialization failed")

    diag = classify_browser_launch_error(simulated_exc)

    assert diag.category == "SANDBOX_OR_PERMISSION_ERROR"
    assert "--no-sandbox" in diag.remediation


def test_classify_launch_timeout_error():
    """Requirement 6 & 7: Categorize launch timeout with config remediation."""
    simulated_exc = TimeoutError("Chromium launch timed out after 30000 ms")

    diag = classify_browser_launch_error(simulated_exc)

    assert diag.category == "LAUNCH_TIMEOUT"
    assert "BROWSER_LAUNCH_TIMEOUT_MS" in diag.remediation


# ============================================================================
# 3. Executable Path Discovery
# ============================================================================

def test_discover_chromium_executable_priority(monkeypatch, tmp_path):
    """Browser executable discovery respects priority: explicit > settings > env > system."""
    fake_explicit = tmp_path / "explicit_chrome.exe"
    fake_explicit.write_text("dummy")

    fake_setting = tmp_path / "setting_chrome.exe"
    fake_setting.write_text("dummy")

    fake_env = tmp_path / "env_chrome.exe"
    fake_env.write_text("dummy")

    # 1. Explicit path overrides all
    monkeypatch.setattr(settings, "browser_executable_path", str(fake_setting))
    monkeypatch.setenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH", str(fake_env))
    found = discover_chromium_executable(str(fake_explicit))
    assert found == os.path.abspath(str(fake_explicit))

    # 2. Setting overrides env
    found = discover_chromium_executable(None)
    assert found == os.path.abspath(str(fake_setting))

    # 3. Env overrides system
    monkeypatch.setattr(settings, "browser_executable_path", None)
    found = discover_chromium_executable(None)
    assert found == os.path.abspath(str(fake_env))


# ============================================================================
# 4. Safe Retries and Teardown in BrowserManager
# ============================================================================

def test_browser_manager_safe_retry_on_transient_launch_failure():
    """Requirement 6: BrowserManager retries transient launch failures and performs clean teardown."""
    mgr = BrowserManager(max_concurrency=1, default_timeout_ms=5000)

    mock_playwright = MagicMock()
    mock_browser = MagicMock()
    mock_browser.version = "130.0.0.0"
    mock_browser.is_connected.return_value = True

    # First attempt raises transient error, second attempt succeeds
    mock_playwright.chromium.launch.side_effect = [
        RuntimeError("Transient socket or process bind collision"),
        mock_browser,
    ]

    try:
        with patch("playwright.sync_api.sync_playwright") as mock_pw_init:
            mock_pw_init.return_value.start.return_value = mock_playwright
            browser = mgr._ensure_browser()

            assert browser is mock_browser
            assert mock_playwright.chromium.launch.call_count == 2
    finally:
        mgr.shutdown()
        stop_thread_playwright()

    assert mgr._is_closed is True


def test_browser_manager_handles_terminal_launch_failure_with_rich_diagnostic():
    """Requirement 7: BrowserManager formats rich diagnostic on terminal launch failure."""
    mgr = BrowserManager(max_concurrency=1, default_timeout_ms=5000)

    missing_err = RuntimeError(
        "Executable doesn't exist at C:\\path\\to\\chrome.exe\n"
        "Please run the following command to download new browsers:\n    playwright install"
    )

    try:
        with patch("playwright.sync_api.sync_playwright") as mock_pw_init, \
             patch.object(mgr, "attempt_auto_install_chromium", return_value=False):
            mock_pw = MagicMock()
            mock_pw.chromium.launch.side_effect = missing_err
            mock_pw_init.return_value.start.return_value = mock_pw

            with pytest.raises(ScraperError) as exc_info:
                mgr._ensure_browser()

            err_text = str(exc_info.value)
            assert "BROWSER_LAUNCH_FAILED [MISSING_CHROMIUM_BINARY]" in err_text
            assert "Remediation:" in err_text
            assert "playwright install" in err_text
            assert sys.executable in err_text
    finally:
        mgr.shutdown()
        stop_thread_playwright()


# ============================================================================
# 5. AutoScraper Diagnostic Preservation on Browser Launch Failure
# ============================================================================

def test_autoscraper_records_rich_diagnostic_on_browser_launch_failure(
    sample_source_and_table,
):
    """AutoScraper records exact classified diagnostic when Playwright launch fails."""
    source, table = sample_source_and_table
    auto_scraper = AutoScraper(source=source, hbs_table=table)

    simulated_launch_error = ScraperError(
        "BROWSER_LAUNCH_FAILED [MISSING_CHROMIUM_BINARY]: Playwright Chromium browser binary was not found.\n"
        "Platform: Linux (x86_64) | Python: /usr/local/bin/python\n"
        "Remediation: python -m playwright install --with-deps chromium"
    )

    # Simulate static HTML failing (e.g. dynamic SPA shell)
    mock_html_resp = MagicMock()
    mock_html_resp.status_code = 200
    mock_html_resp.headers = {"Content-Type": "text/html"}
    mock_html_resp.text = "<html><body><div id='app'></div></body></html>"
    mock_html_resp.content = mock_html_resp.text.encode("utf-8")

    with patch.object(auto_scraper, "safe_request", return_value=mock_html_resp), \
         patch("scrapers.auto_scraper.PlaywrightScraper") as mock_pw_cls:

        mock_pw_inst = MagicMock()
        mock_pw_inst.fetch.side_effect = simulated_launch_error
        mock_pw_cls.return_value = mock_pw_inst

        raw = auto_scraper.fetch()

        assert raw == b""
        meta = auto_scraper.extract_metadata(raw)
        assert meta.acquisition_mode == "AUTO_DETECT_FAILED"

        # Verify attempted methods include PLAYWRIGHT_BROWSER:ERROR with rich diagnostic
        pw_attempts = [a for a in auto_scraper.attempted_methods if a["method"] == "PLAYWRIGHT_BROWSER"]
        assert len(pw_attempts) == 1
        assert pw_attempts[0]["status"] == "ERROR"
        assert "MISSING_CHROMIUM_BINARY" in pw_attempts[0]["remarks"]
        assert "playwright install --with-deps chromium" in pw_attempts[0]["remarks"]

        # Ensure validation returns False (never false NO_CHANGE)
        assert auto_scraper.validate(meta) is False


# ============================================================================
# 6. Real Playwright Page Session Lifecycle & Cleanup
# ============================================================================

def test_real_headless_page_session_lifecycle():
    """Verify live page_session yields valid page/context and cleans up cleanly."""
    mgr = get_browser_manager()

    with mgr.page_session("https://example.com", timeout_ms=10000) as (page, context):
        assert page is not None
        assert context is not None
        # Page can evaluate JS in real headless Chromium
        result = page.evaluate("() => 1 + 1")
        assert result == 2

    # Context should be closed and removed from active list
    assert context not in mgr._active_contexts
