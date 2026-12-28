"""Regression suite for HTTP 403 handling, interactive browser lifecycle, and manual fallback."""

from __future__ import annotations

import base64
import threading
import time
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    DiscoveryStageStatus,
    HBSTable,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.acquisition_strategy_manager import AcquisitionStrategyManager, SitemapStrategy
from scrapers.http_client import ProductionHTTPClient
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from scrapers.publication_listing_scraper import PublicationMetadata
from scrapers.universal_discovery import UniversalDiscoveryEngine
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveSessionError,
    InteractiveSessionState,
)
from services.onboarding_service import OnboardingService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator
from utils.exceptions import AccessDeniedError
from utils.helpers import calculate_sha256, now_utc


def _build_valid_sample_pdf() -> bytes:
    """Build a valid single-page PDF fixture so PyMuPDF content validation passes."""
    import fitz

    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), "India Tourism Statistics 2024 Annual Publication")
    data = doc.tobytes()
    doc.close()
    return data


VALID_SAMPLE_PDF = _build_valid_sample_pdf()


@pytest.fixture(autouse=True)
def reset_interactive_sessions():
    mgr = InteractiveBrowserManager.get_instance()
    mgr.cleanup_all()
    mgr._sessions.clear()
    mgr._workers.clear()
    yield
    mgr.cleanup_all()
    mgr._sessions.clear()
    mgr._workers.clear()


def _make_mock_response(status_code: int, content: bytes = b"", headers: Dict[str, str] | None = None, url: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    resp.text = content.decode("utf-8", errors="replace") if content else ""
    resp.headers = headers or {}
    resp.url = url
    return resp


# ---------------------------------------------------------------------------
# 1. All discovery URLs return 403
# ---------------------------------------------------------------------------


def test_1_all_discovery_urls_return_403_classified_and_stops_retrying():
    requested_urls: List[str] = []

    def mock_send(self, method: str, url: str, **kwargs):
        requested_urls.append(f"{method}:{url}")
        if kwargs.get("raise_for_access_denied", False):
            raise AccessDeniedError(f"HTTP 403 Forbidden for {url}", source_url=url, http_status=403)
        return _make_mock_response(403, b"<html><title>Access Denied</title></html>", {"Content-Type": "text/html"}, url=url)

    with patch.object(ProductionHTTPClient, "send_request", mock_send), patch(
        "scrapers.universal_discovery.UniversalDiscoveryEngine._discover_via_playwright",
        return_value=([], "", "BROWSER_ACCESS_DENIED: Access denied (HTTP 403 Forbidden)", {"http_status": 403}),
    ):
        engine = UniversalDiscoveryEngine(
            url="https://restricted.gov.in/publications",
            mode="discover_all",
            timeout_seconds=10,
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.final_classification == "ACCESS_RESTRICTED"
    assert res.http_status == 403
    assert "https://restricted.gov.in/publications" in res.urls_403
    assert res.acquisition_diagnostics is not None
    assert res.acquisition_diagnostics["final_classification"] == "ACCESS_RESTRICTED"
    assert "https://restricted.gov.in/publications" in res.acquisition_diagnostics["urls_403"]

    # Ensure inaccessible robots.txt / sitemap / RSS endpoints were NOT hammered repeatedly
    robots_calls = [u for u in requested_urls if "robots.txt" in u]
    sitemap_calls = [u for u in requested_urls if "sitemap" in u]
    feed_calls = [u for u in requested_urls if "/feed" in u or "/rss" in u]
    assert len(robots_calls) <= 1
    assert len(sitemap_calls) <= 1
    assert len(feed_calls) == 0


# ---------------------------------------------------------------------------
# 2. Only robots.txt returns 403
# ---------------------------------------------------------------------------


def test_2_robots_txt_403_stops_sitemap_probing_without_ignoring_restrictions():
    requested_urls: List[str] = []

    def mock_send(method: str, url: str, **kwargs):
        requested_urls.append(url)
        if url.endswith("/robots.txt"):
            return _make_mock_response(403, b"Forbidden", {"Content-Type": "text/plain"}, url=url)
        return _make_mock_response(200, b"<urlset></urlset>", {"Content-Type": "application/xml"}, url=url)

    mock_http = MagicMock()
    mock_http.send_request.side_effect = mock_send

    strat = SitemapStrategy(http_client=mock_http, resolve_dns=False)
    res = strat.discover("https://portal.gov.in/reports")

    assert res.status == "ACCESS_RESTRICTED"
    assert res.classification == "ACCESS_RESTRICTED"
    assert "https://portal.gov.in/robots.txt" in res.urls_403
    # Must stop cleanly after robots.txt 403 rather than probing /sitemap.xml, /sitemap_index.xml, etc.
    assert requested_urls == ["https://portal.gov.in/robots.txt"]
    assert res.candidates == []


# ---------------------------------------------------------------------------
# 3. One page returns 403 while another official document URL is accessible
# ---------------------------------------------------------------------------


def test_3_partial_403_succeeds_on_accessible_official_document_url():
    def mock_send(self, method: str, url: str, **kwargs):
        if "blocked-doc.pdf" in url:
            if kwargs.get("raise_for_access_denied", False):
                raise AccessDeniedError(f"HTTP 403 Forbidden for {url}", source_url=url, http_status=403)
            return _make_mock_response(403, b"Access Denied", {"Content-Type": "text/html"}, url=url)
        if "accessible-doc.pdf" in url:
            if method == "HEAD":
                return _make_mock_response(
                    200,
                    b"",
                    {"Content-Type": "application/pdf", "Content-Length": str(len(VALID_SAMPLE_PDF))},
                    url=url,
                )
            return _make_mock_response(
                200,
                VALID_SAMPLE_PDF,
                {"Content-Type": "application/pdf"},
                url=url,
            )
        html = (
            "<html><head><title>Ministry Reports</title></head><body>"
            '<a href="https://data.gov.in/files/blocked-doc.pdf">India Tourism Statistics 2025 (Latest)</a>'
            '<a href="https://data.gov.in/files/accessible-doc.pdf">India Tourism Statistics 2024</a>'
            "</body></html>"
        ).encode("utf-8")
        return _make_mock_response(200, html, {"Content-Type": "text/html"}, url=url)

    with patch.object(ProductionHTTPClient, "send_request", mock_send):
        engine = UniversalDiscoveryEngine(
            url="https://data.gov.in/publications",
            mode="discover_all",
            timeout_seconds=10,
            resolve_dns=False,
        )
        res = engine.inspect()

    assert res.status == "SUCCESS"
    assert res.final_classification == "SUCCESS"
    assert res.document_validated is True
    assert res.selected_candidate is not None
    assert "accessible-doc.pdf" in res.selected_candidate.document_url
    # Intermediate 403 URL is recorded without blocking or overwriting SUCCESS
    assert "https://data.gov.in/files/blocked-doc.pdf" in res.urls_403


# ---------------------------------------------------------------------------
# 4. Repeated inspection works in an ACTIVE session & blocks concurrent inspect
# ---------------------------------------------------------------------------


def test_4_repeated_inspection_works_in_active_session_and_prevents_concurrent():
    mgr = InteractiveBrowserManager.get_instance()

    def handle_portal(route: Any) -> None:
        route.fulfill(
            status=200,
            content_type="text/html",
            body=(
                "<html><head><title>Tourism Statistics Portal</title></head><body>"
                '<a href="/static/tourism_stats_2024.pdf">Tourism Report 2024</a>'
                "</body></html>"
            ),
        )

    session = mgr.start_session(
        url="https://example.gov.in/tourism",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )

    assert session.status == InteractiveSessionState.ACTIVE.value

    # Run 3 sequential inspections without closing browser context or page
    for _ in range(3):
        insp = mgr.inspect_current_page(session.session_id)
        assert insp["status"] == InteractiveSessionState.ACTIVE.value
        assert insp["candidates_found"] == 1
        assert mgr.get_session_status(session.session_id)["status"] == InteractiveSessionState.ACTIVE.value

    # Verify concurrent inspection rejection
    acquired = session._inspect_lock.acquire(blocking=False)
    assert acquired is True
    try:
        with pytest.raises(InteractiveSessionError) as exc_info:
            mgr.inspect_current_page(session.session_id)
        assert exc_info.value.http_status == 409
    finally:
        session._inspect_lock.release()
        mgr.close_session(session.session_id)


# ---------------------------------------------------------------------------
# 5. Inspection against a CLOSED session returns meaningful HTTP 410 error
# ---------------------------------------------------------------------------


def test_5_inspect_against_closed_session_returns_410_with_clear_error():
    from backend.app import app

    mgr = InteractiveBrowserManager.get_instance()

    def handle_portal(route: Any) -> None:
        route.fulfill(status=200, content_type="text/html", body="<html><body><a href='/doc.pdf'>Report</a></body></html>")

    session = mgr.start_session(
        url="https://example.gov.in/portal",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )
    sid = session.session_id
    assert mgr.close_session(sid) is True
    assert mgr.close_session(sid) is True  # cleanup must be idempotent

    client = TestClient(app)
    resp = client.post(f"/api/onboarding/interactive-browser/{sid}/inspect")
    assert resp.status_code in (409, 410)
    detail = resp.json()["detail"]
    assert "CLOSED" in detail
    assert "Start a new browser session" in detail


# ---------------------------------------------------------------------------
# 6. Expired sessions transition to EXPIRED and can be replaced cleanly
# ---------------------------------------------------------------------------


def test_6_expired_session_transitions_to_expired_and_can_be_replaced():
    from backend.app import app

    mgr = InteractiveBrowserManager.get_instance()

    def handle_portal(route: Any) -> None:
        route.fulfill(status=200, content_type="text/html", body="<html><body><a href='/doc.pdf'>Doc</a></body></html>")

    session = mgr.start_session(
        url="https://example.gov.in/expiring",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )
    old_sid = session.session_id
    session.inactivity_timeout_seconds = 1.0
    session.last_activity_at = now_utc() - timedelta(seconds=10)

    # Probe status triggers expiry check and cleanup without overwriting EXPIRED to CLOSED
    st = mgr.get_session_status(old_sid)
    assert st["status"] == InteractiveSessionState.EXPIRED.value
    assert st["failure_reason"] == "BROWSER_SESSION_EXPIRED"

    client = TestClient(app)
    resp = client.post(f"/api/onboarding/interactive-browser/{old_sid}/inspect")
    assert resp.status_code == 410
    assert "expired" in resp.json()["detail"].lower()

    # Replacement session with same URL gets a fresh ACTIVE session ID
    replacement = mgr.start_session(
        url="https://example.gov.in/expiring",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )
    assert replacement.session_id != old_sid
    assert replacement.status == InteractiveSessionState.ACTIVE.value
    mgr.close_session(replacement.session_id)


# ---------------------------------------------------------------------------
# 7. Browser crashes do not leave stale ACTIVE sessions
# ---------------------------------------------------------------------------


def test_7_browser_crash_marks_session_failed_and_prevents_stale_active_state():
    from backend.app import app

    mgr = InteractiveBrowserManager.get_instance()

    def handle_portal(route: Any) -> None:
        route.fulfill(status=200, content_type="text/html", body="<html><body>Portal</body></html>")

    session = mgr.start_session(
        url="https://example.gov.in/crash-check",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )
    sid = session.session_id
    worker = mgr._workers[sid]

    # Simulate underlying Playwright browser crash (browser.close inside worker)
    worker.submit(lambda w: w.browser.close())
    time.sleep(0.2)

    st = mgr.get_session_status(sid)
    assert st["status"] in (InteractiveSessionState.FAILED.value, InteractiveSessionState.CLOSED.value)

    client = TestClient(app)
    resp = client.post(f"/api/onboarding/interactive-browser/{sid}/inspect")
    assert resp.status_code in (409, 410, 422)


# ---------------------------------------------------------------------------
# 8. Multiple inspections / keep_session_open do not close browser prematurely
# ---------------------------------------------------------------------------


def test_8_auto_discover_with_keep_session_open_leaves_session_alive_for_user():
    mgr = InteractiveBrowserManager.get_instance()

    def handle_empty_landing(route: Any) -> None:
        # Landing page with no direct PDF links (simulates landing homepage before navigation)
        route.fulfill(status=200, content_type="text/html", body="<html><body><h1>Welcome Portal</h1></body></html>")

    res = mgr.auto_discover_and_acquire(
        url="https://example.gov.in/landing",
        headless=True,
        keep_session_open=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_empty_landing},
    )

    assert res["success"] is False
    sid = res["session_id"]
    assert sid is not None
    # Normal pages without anti-bot challenges remain ACTIVE (WAITING_FOR_USER is reserved for challenges)
    assert res["session_status"] == InteractiveSessionState.ACTIVE.value

    # Session must still be inspectable (NOT CLOSED!)
    insp = mgr.inspect_current_page(sid)
    assert insp["session_id"] == sid
    assert insp["status"] == InteractiveSessionState.ACTIVE.value
    mgr.close_session(sid)


# ---------------------------------------------------------------------------
# 9. Repeated start requests do not create duplicate browser sessions
# ---------------------------------------------------------------------------


def test_9_repeated_start_requests_reuse_active_session_unless_force_new():
    mgr = InteractiveBrowserManager.get_instance()

    def handle_portal(route: Any) -> None:
        route.fulfill(status=200, content_type="text/html", body="<html><body>Portal</body></html>")

    s1 = mgr.start_session(
        url="https://example.gov.in/dedup",
        target_publication="Tourism Statistics",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )
    s2 = mgr.start_session(
        url="https://example.gov.in/dedup",
        target_publication="Tourism Statistics",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )
    assert s2.session_id == s1.session_id
    assert len([s for s in mgr._sessions.values() if s.status == "ACTIVE"]) == 1

    # Explicit force_new spawns a replacement and closes the old session cleanly
    s3 = mgr.start_session(
        url="https://example.gov.in/dedup",
        target_publication="Tourism Statistics",
        headless=True,
        resolve_dns=False,
        force_new=True,
        route_handlers={"https://example.gov.in/**": handle_portal},
    )
    assert s3.session_id != s1.session_id
    assert s1.status == InteractiveSessionState.CLOSED.value
    assert s3.status == InteractiveSessionState.ACTIVE.value
    mgr.close_session(s3.session_id)


# ---------------------------------------------------------------------------
# 10. Manual document URL selection & validation works
# ---------------------------------------------------------------------------


def test_10_manual_document_url_validation_succeeds_and_returns_metadata():
    def mock_send(self, method: str, url: str, **kwargs):
        return _make_mock_response(200, VALID_SAMPLE_PDF, {"Content-Type": "application/pdf"}, url=url)

    with patch.object(ProductionHTTPClient, "send_request", mock_send):
        res = OnboardingService.validate_candidate_document(
            candidate_url="https://master-tourism.digifootprint.gov.in/static/uploads/India_Tourism_Statistics_2024.pdf",
            candidate_title="India Tourism Statistics 2024",
            timeout_seconds=10,
            resolve_dns=False,
        )

    assert res["valid"] is True
    assert res["artifact_type"] == "PDF"
    assert res["sha256"] == calculate_sha256(VALID_SAMPLE_PDF)
    assert res["publication_year"] == 2024
    assert res["candidate"] is not None
    assert res["candidate"]["acquisition_method"] == "MANUAL_URL"
    assert res["candidate"]["validation_status"] == "VALID"


# ---------------------------------------------------------------------------
# 11. Manual file upload validation works via API endpoint
# ---------------------------------------------------------------------------


def test_11_manual_file_upload_validates_pdf_and_computes_sha256():
    from backend.app import app

    client = TestClient(app)
    b64_pdf = base64.b64encode(VALID_SAMPLE_PDF).decode("ascii")

    resp = client.post(
        "/api/onboarding/upload-document",
        json={
            "filename": "India_Tourism_Statistics_2024-25.pdf",
            "content_base64": b64_pdf,
            "content_type": "application/pdf",
            "publication_title": "India Tourism Statistics",
            "website_url": "https://tourism.gov.in/",
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert data["valid"] is True
    assert data["artifact_type"] == "PDF"
    assert data["sha256"] == calculate_sha256(VALID_SAMPLE_PDF)
    assert data["reporting_period"] in ("2024-25", "2024-2025")
    assert data["candidate"]["acquisition_method"] == "MANUAL_FILE_UPLOAD"

    # Reject corrupted/non-document HTML upload with HTTP 422
    bad_resp = client.post(
        "/api/onboarding/upload-document",
        json={
            "filename": "access_denied.pdf",
            "content_base64": base64.b64encode(b"<html><body>Access Denied</body></html>").decode("ascii"),
            "content_type": "text/html",
        },
    )
    assert bad_resp.status_code == 422


# ---------------------------------------------------------------------------
# 12. Failed discovery preserves existing baseline configuration and SHA-256
# ---------------------------------------------------------------------------


def test_12_failed_discovery_preserves_existing_baseline_config_and_hash(db_session: Session):
    db = db_session
    existing_hash = "a" * 64
    src = Source(
        source_name="Ministry of Tourism",
        organization="Ministry of Tourism",
        source_url="https://tourism.gov.in/",
        publication_name="India Tourism Statistics",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.INTERACTIVE_BROWSER,
    )
    db.add(src)
    db.flush()

    tbl = HBSTable(
        source_id=src.id,
        table_number="TOUR-1",
        table_name="India Tourism Statistics",
        organization="Ministry of Tourism",
        website_url="https://tourism.gov.in/",
        monitoring_endpoint_url="https://master-tourism.digifootprint.gov.in/static/uploads/existing.pdf",
        publication_title="India Tourism Statistics 2023",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.INTERACTIVE_BROWSER,
        current_hash=existing_hash,
        active=True,
    )
    db.add(tbl)
    db.flush()

    snap = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_label="India Tourism Statistics 2023",
        publication_period="2023",
        publication_year=2023,
        document_url="https://master-tourism.digifootprint.gov.in/static/uploads/existing.pdf",
        document_type="PDF",
        file_size=12345,
        sha256=existing_hash,
        is_current=True,
    )
    db.add(snap)
    db.commit()
    tbl_id = tbl.id

    # Reject saving an unvalidated / 403 candidate onto existing table
    ok, msg, _ = OnboardingService.save_onboarded_table(
        session=db,
        config={
            "table_id": tbl_id,
            "table_number": "TOUR-1",
            "table_name": "Should Not Overwrite",
            "organization": "Ministry of Tourism",
            "source_url": "https://tourism.gov.in/",
        },
        initial_snapshot={
            "document_url": "https://tourism.gov.in/blocked.pdf",
            "title": "Blocked Report",
            "validation_status": "ACCESS_RESTRICTED",
            "sha256": None,
        },
    )
    assert ok is False
    assert "failed validation" in msg.lower() or "access" in msg.lower()

    refreshed = db.scalar(select(HBSTable).where(HBSTable.id == tbl_id))
    assert refreshed is not None
    assert refreshed.current_hash == existing_hash
    assert refreshed.table_name == "India Tourism Statistics"
    all_tables = db.scalars(select(HBSTable)).all()
    assert len(all_tables) == 1
    cur_snap = db.scalar(
        select(PublicationSnapshot).where(
            PublicationSnapshot.hbs_table_id == tbl_id,
            PublicationSnapshot.is_current.is_(True),
        )
    )
    assert cur_snap is not None
    assert cur_snap.sha256 == existing_hash


# ---------------------------------------------------------------------------
# 13. Successful fallback acquisition overrides intermediate 403 failures
# ---------------------------------------------------------------------------


def test_13_successful_fallback_overrides_intermediate_403_in_final_result():
    def mock_send(self, method: str, url: str, **kwargs):
        if kwargs.get("raise_for_access_denied", False):
            raise AccessDeniedError(f"HTTP 403 Forbidden for {url}", source_url=url, http_status=403)
        return _make_mock_response(403, b"Access Denied", {"Content-Type": "text/html"}, url=url)

    mock_s2_res = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "session_id": "sess-fallback-ok",
        "session_status": "ACTIVE",
        "last_activity_at": "2026-11-25T10:00:00+00:00",
        "selected_candidate": {
            "id": "cand-ok",
            "title": "India Tourism Statistics 2024",
            "document_url": "https://master-tourism.digifootprint.gov.in/static/uploads/its_2024.pdf",
            "source_page_url": "https://tourism.gov.in/documents/publications",
            "format": "PDF",
            "confidence_score": 0.96,
            "discovery_method": "INTERACTIVE_BROWSER",
            "validation_status": "VALID",
        },
        "candidates": [
            {
                "id": "cand-ok",
                "title": "India Tourism Statistics 2024",
                "document_url": "https://master-tourism.digifootprint.gov.in/static/uploads/its_2024.pdf",
                "source_page_url": "https://tourism.gov.in/documents/publications",
                "format": "PDF",
                "confidence_score": 0.96,
                "discovery_method": "INTERACTIVE_BROWSER",
                "validation_status": "VALID",
            }
        ],
        "raw_content": VALID_SAMPLE_PDF,
        "sha256": calculate_sha256(VALID_SAMPLE_PDF),
        "file_size": len(VALID_SAMPLE_PDF),
        "document_type": "PDF",
        "artifact_type": "PDF",
        "document_url": "https://master-tourism.digifootprint.gov.in/static/uploads/its_2024.pdf",
        "reporting_period": "2024",
        "publication_year": 2024,
        "diagnostics": [],
    }

    with patch.object(ProductionHTTPClient, "send_request", mock_send), patch(
        "scrapers.universal_discovery.UniversalDiscoveryEngine._discover_via_playwright",
        return_value=([], "", "BROWSER_ACCESS_DENIED: Access denied (HTTP 403 Forbidden)", {"http_status": 403}),
    ), patch.object(
        InteractiveBrowserManager,
        "auto_discover_and_acquire",
        return_value=mock_s2_res,
    ), patch(
        "services.shared_acquisition_service.SharedAcquisitionService.find_verified_shared_artifact",
        return_value=None,
    ):
        inspect_res = OnboardingService.inspect_url(
            url="https://tourism.gov.in/",
            target_publication="India Tourism Statistics",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert inspect_res.status == "SUCCESS"
    assert inspect_res.final_classification == "SUCCESS"
    assert inspect_res.successful_acquisition_method == "INTERACTIVE_BROWSER"
    assert inspect_res.manual_intervention_required is False
    assert "https://tourism.gov.in/" in inspect_res.urls_403
    assert inspect_res.acquisition_diagnostics is not None
    assert inspect_res.acquisition_diagnostics["final_classification"] == "SUCCESS"
    assert inspect_res.acquisition_diagnostics["successful_acquisition_method"] == "INTERACTIVE_BROWSER"
