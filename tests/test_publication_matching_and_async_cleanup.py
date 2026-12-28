"""Regression tests for publication qualifier conflict matching and async browser cleanup."""

from __future__ import annotations

import asyncio
import http.server
import socketserver
import threading
import warnings
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import PublicationFamilyMatcher
from scrapers.generic_discovery_engine import GenericInteractiveDiscoveryEngine
from services.artifact_validation_service import ArtifactValidationService


@pytest.mark.parametrize(
    "target,candidate",
    [
        ("Gross Value Added", "Net Value Added Report of India"),
        ("Gross Value Added", "Value Added Tax Report of India"),
        ("Gross State Domestic Product at Current Prices", "Gross State Domestic Product at Constant Prices"),
        ("Nominal GDP", "Real GDP Growth Estimates 2026"),
        ("Consumer Price Index", "Wholesale Price Index Monthly Bulletin"),
        ("Rural Unemployment Rate", "Urban Unemployment Rate Report"),
        ("Exports of Principal Commodities", "Imports of Principal Commodities"),
        ("Direct Tax Collections", "Indirect Tax Collections Summary"),
        ("Domestic Debt Statistics", "External Debt Statistics 2026"),
        ("Assets of Scheduled Commercial Banks", "Liabilities of Scheduled Commercial Banks"),
    ],
)
def test_conflicting_or_partial_short_titles_rejected(target: str, candidate: str) -> None:
    res = PublicationFamilyMatcher.match_candidate(
        target_publication=target,
        candidate_title=candidate,
    )
    assert res.is_match is False, f"Expected '{candidate}' to be rejected for '{target}', got {res}"
    assert res.confidence_score == 0.0


@pytest.mark.parametrize(
    "target,candidate",
    [
        ("Gross Value Added", "Gross Value Added Report 2026"),
        ("Gross State Value Added", "West Bengal GSVA/NSVA by economic activities"),
        ("West Bengal", "West Bengal GSVA/NSVA by economic activities"),
        ("Gross State Domestic Product at Current Prices", "Gross State Domestic Product at Current Prices 2025-26"),
        ("Current Account Deficit", "Current Account Deficit Quarterly Bulletin 2026"),
    ],
)
def test_valid_and_combined_titles_accepted(target: str, candidate: str) -> None:
    res = PublicationFamilyMatcher.match_candidate(
        target_publication=target,
        candidate_title=candidate,
    )
    assert res.is_match is True, f"Expected '{candidate}' to match '{target}', got {res}"
    assert res.confidence_score >= 0.80


def test_wrong_series_pdf_cannot_replace_existing_baseline(db_session: Session) -> None:
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "Net Value Added Report of India 2026")
    wrong_bytes = doc.tobytes()
    doc.close()

    res = ArtifactValidationService.verify_acquisition_integrity(
        wrong_bytes,
        filename="nva_2026.pdf",
        mime_type="application/pdf",
        expected_title="Gross Value Added",
        candidate_title="Net Value Added Report of India 2026",
        strict_semantic=True,
    )
    assert res.verification_status != "VALIDATED"


def test_browser_download_sync_no_unawaited_coroutine_on_runtime_error() -> None:
    eng = GenericInteractiveDiscoveryEngine(MagicMock())

    mock_page = MagicMock()
    mock_page.close = AsyncMock()
    mock_ctx = MagicMock()
    mock_ctx.new_page = AsyncMock(return_value=mock_page)
    mock_ctx.close = AsyncMock()
    mock_browser = MagicMock()
    mock_browser.new_context = AsyncMock(side_effect=RuntimeError("Simulated context launch error"))
    mock_browser.close = AsyncMock()
    mock_pw = MagicMock()
    mock_pw.chromium.launch = AsyncMock(return_value=mock_browser)
    mock_cm = MagicMock()
    mock_cm.__aenter__ = AsyncMock(return_value=mock_pw)
    mock_cm.__aexit__ = AsyncMock(return_value=False)

    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always", RuntimeWarning)
        with patch("playwright.async_api.async_playwright", return_value=mock_cm):
            with pytest.raises(RuntimeError, match="Simulated context launch error"):
                eng._browser_download_sync("http://127.0.0.1/report.pdf")

    unawaited = [w for w in caught if "was never awaited" in str(w.message)]
    assert not unawaited, f"Unawaited coroutine warning emitted: {[str(w.message) for w in unawaited]}"
    assert mock_browser.close.await_count == 1


def test_browser_download_sync_inside_running_loop_closes_resources() -> None:
    eng = GenericInteractiveDiscoveryEngine(MagicMock())
    payload = b"col1,col2\n1,2\n"

    class _Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/csv")
            self.send_header("Content-Disposition", "attachment; filename=sample.csv")
            self.end_headers()
            self.wfile.write(payload)

    httpd = socketserver.TCPServer(("127.0.0.1", 0), _Handler)
    port = httpd.server_address[1]
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()

    try:
        async def _call_from_loop():
            return eng._browser_download_sync(f"http://127.0.0.1:{port}/sample.csv")

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", RuntimeWarning)
            data, fname = asyncio.run(_call_from_loop())

        assert data == payload
        assert fname == "sample.csv"
        unawaited = [w for w in caught if "was never awaited" in str(w.message)]
        assert not unawaited, f"Unawaited coroutine warning emitted: {[str(w.message) for w in unawaited]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
