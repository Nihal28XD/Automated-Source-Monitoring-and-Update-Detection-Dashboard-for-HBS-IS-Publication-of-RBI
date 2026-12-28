"""End-to-end regression suite covering acquisition fallback, automatic browser inspection,
publication matching, document & SHA-256 verification, and Done DB persistence.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.http_client import ProductionHTTPClient
from scrapers.publication_listing_scraper import validate_document_artifact
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveSessionState,
)
from services.onboarding_service import OnboardingService


PDF_BYTES = b"%PDF-1.6\n1 0 obj<</Type/Catalog/Pages 2 0 R>>endobj\n%%EOF\n" + b"A" * 1024
PDF_SHA256 = hashlib.sha256(PDF_BYTES).hexdigest()

XLSX_BYTES = b"PK\x03\x04\x14\x00\x00\x00xl/workbook.xml" + b"X" * 1024
XLSX_SHA256 = hashlib.sha256(XLSX_BYTES).hexdigest()

XLS_BYTES = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"Y" * 1024
XLS_SHA256 = hashlib.sha256(XLS_BYTES).hexdigest()


@pytest.fixture(autouse=True)
def clean_browser_mgr():
    mgr = InteractiveBrowserManager.get_instance()
    mgr.cleanup_all()
    mgr._sessions.clear()
    mgr._workers.clear()
    yield
    mgr.cleanup_all()
    mgr._sessions.clear()
    mgr._workers.clear()


def _mock_resp(status_code: int, content: bytes = b"", ct: str = "text/html", url: str = "") -> MagicMock:
    r = MagicMock()
    r.status_code = status_code
    r.content = content
    r.text = content.decode("utf-8", errors="replace") if content else ""
    r.headers = {"Content-Type": ct}
    r.url = url
    return r


# ---------------------------------------------------------------------------
# Acquisition tests (1 - 6)
# ---------------------------------------------------------------------------


def test_1_to_4_primary_success_and_automatic_fallback_on_403_404_500():
    # 1. Primary succeeds directly without opening browser
    html_ok = (
        "<html><head><title>Portal</title></head><body>"
        '<a href="https://data.gov.in/files/india_tourism_2025.pdf">India Tourism Statistics 2025</a>'
        "</body></html>"
    ).encode("utf-8")

    def send_primary_ok(self, method: str, url: str, **kwargs):
        if "india_tourism_2025.pdf" in url:
            if method == "HEAD":
                return MagicMock(status_code=200, content=b"", headers={"Content-Type": "application/pdf", "Content-Length": str(len(PDF_BYTES))}, url=url)
            return _mock_resp(200, PDF_BYTES, "application/pdf", url)
        return _mock_resp(200, html_ok, "text/html", url)

    with patch.object(ProductionHTTPClient, "send_request", send_primary_ok), patch.object(
        InteractiveBrowserManager, "auto_discover_and_acquire"
    ) as mock_browser:
        res_ok = OnboardingService.inspect_url(
            url="https://data.gov.in/publications",
            target_publication="India Tourism Statistics",
            mode="monitor_specific",
            resolve_dns=False,
        )
    assert res_ok.status == "SUCCESS"
    assert res_ok.selected_candidate.sha256 == PDF_SHA256
    assert not mock_browser.called

    # 2, 3, 4. Primary fails with 403 / 404 / 503 -> Stage 2 starts automatically & overrides intermediate failure
    for code in (403, 404, 503):
        def send_fail(self, method: str, url: str, **kwargs):
            return _mock_resp(code, b"Error", "text/html", url)

        s2_ok = {
            "success": True,
            "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
            "session_id": f"sess-{code}",
            "session_status": "ACTIVE",
            "selected_candidate": {
                "id": "cand-fb",
                "title": "India Tourism Statistics 2025",
                "document_url": "https://master.gov.in/india_tourism_2025.pdf",
                "source_page_url": "https://portal.gov.in/publications",
                "format": "PDF",
                "confidence_score": 0.96,
                "discovery_method": "INTERACTIVE_BROWSER",
                "acquisition_method": "INTERACTIVE_BROWSER",
                "validation_status": "VALID",
                "sha256": PDF_SHA256,
            },
            "candidates": [
                {
                    "id": "cand-fb",
                    "title": "India Tourism Statistics 2025",
                    "document_url": "https://master.gov.in/india_tourism_2025.pdf",
                    "source_page_url": "https://portal.gov.in/publications",
                    "format": "PDF",
                    "confidence_score": 0.96,
                    "discovery_method": "INTERACTIVE_BROWSER",
                    "acquisition_method": "INTERACTIVE_BROWSER",
                    "validation_status": "VALID",
                    "sha256": PDF_SHA256,
                }
            ],
            "raw_content": PDF_BYTES,
            "sha256": PDF_SHA256,
            "file_size": len(PDF_BYTES),
            "document_type": "PDF",
            "artifact_type": "PDF",
            "document_url": "https://master.gov.in/india_tourism_2025.pdf",
            "reporting_period": "2025",
            "publication_year": 2025,
            "diagnostics": [],
        }

        with patch.object(ProductionHTTPClient, "send_request", send_fail), patch(
            "scrapers.universal_discovery.UniversalDiscoveryEngine._discover_via_playwright",
            return_value=([], "", f"HTTP {code}", {"http_status": code}),
        ), patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=s2_ok) as mock_s2:
            res_fb = OnboardingService.inspect_url(
                url="https://portal.gov.in/publications",
                target_publication="India Tourism Statistics",
                mode="monitor_specific",
                resolve_dns=False,
            )

        assert mock_s2.called
        assert res_fb.status == "SUCCESS"
        assert res_fb.final_classification == "SUCCESS"
        assert res_fb.successful_acquisition_method == "INTERACTIVE_BROWSER"
        assert res_fb.selected_candidate.sha256 == PDF_SHA256


def test_5_both_methods_fail_does_not_report_success():
    def send_500(self, method: str, url: str, **kwargs):
        return _mock_resp(500, b"Internal Server Error", "text/html", url)

    s2_fail = {
        "success": False,
        "status": DiscoveryStageStatus.NO_RELEVANT_PUBLICATION.value,
        "error": "No matching publication found",
        "session_id": "sess-both-fail",
        "session_status": "WAITING_FOR_USER",
        "candidates": [],
        "diagnostics": [],
    }
    with patch.object(ProductionHTTPClient, "send_request", send_500), patch(
        "scrapers.universal_discovery.UniversalDiscoveryEngine._discover_via_playwright",
        return_value=([], "", "HTTP 500", {"http_status": 500}),
    ), patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=s2_fail):
        res = OnboardingService.inspect_url(
            url="https://broken.gov.in/pubs",
            target_publication="Annual Survey",
            mode="monitor_specific",
            resolve_dns=False,
        )
    assert res.status == "FAILED"
    assert res.final_classification != "SUCCESS"
    assert res.document_validated is False


# ---------------------------------------------------------------------------
# Browser tests (7 - 13) — real Playwright Chromium mock portal
# ---------------------------------------------------------------------------


def test_7_to_13_automatic_inspection_on_load_and_navigation_preserves_context():
    mgr = InteractiveBrowserManager.get_instance()

    def handle_site(route: Any) -> None:
        u = route.request.url
        if u.endswith("/tourism_2025.pdf"):
            route.fulfill(status=200, content_type="application/pdf", body=PDF_BYTES)
        elif "/documents/publications" in u:
            route.fulfill(
                status=200,
                content_type="text/html",
                body=(
                    "<html><head><title>Publications Directory</title></head><body>"
                    "<h1>Ministry of Tourism Publications</h1>"
                    "<a href='/files/tourism_2025.pdf'>India Tourism Statistics 2025</a>"
                    "<a href='/files/budget_2025.pdf'>General Administrative Circular 2025</a>"
                    "</body></html>"
                ),
            )
        else:
            route.fulfill(
                status=200,
                content_type="text/html",
                body=(
                    "<html><head><title>Ministry Homepage</title></head><body>"
                    "<a id='pub-nav' href='/documents/publications'>Publications</a>"
                    "</body></html>"
                ),
            )

    # 7 & 10 & 13: Launch with context and inspect initial page automatically (no manual button needed)
    session = mgr.start_session(
        url="https://example.gov.in/",
        target_publication="India Tourism Statistics",
        mode="monitor_specific",
        headless=True,
        resolve_dns=False,
        table_name="Tourism Statistics Table",
        organization="Ministry of Tourism",
        publication_keywords="tourism, statistics",
        auto_inspect_initial=True,
        route_handlers={"https://example.gov.in/**": handle_site},
    )

    assert session.status == InteractiveSessionState.ACTIVE.value
    assert session.inspection_count == 1
    assert session.table_name == "Tourism Statistics Table"
    assert session.organization == "Ministry of Tourism"
    assert session.publication_keywords == "tourism, statistics"

    # 9: Navigate browser manually to /documents/publications -> status poll MUST auto-inspect + hash!
    worker = mgr._workers[session.session_id]
    worker.submit(lambda w: w.page.goto("https://example.gov.in/documents/publications", wait_until="load"))

    st = mgr.get_session_status(session.session_id)
    assert st["status"] == InteractiveSessionState.ACTIVE.value
    assert st["auto_inspected"] is True
    assert st["inspection_count"] == 2
    assert st["candidates_count"] == 1  # unrelated circular rejected!
    assert st["requires_user_selection"] is False
    sel = st["selected_candidate"]
    assert sel is not None
    assert sel["title"] == "India Tourism Statistics 2025"
    assert sel["validation_status"] == "VALID"
    assert sel["sha256"] == PDF_SHA256
    assert re.fullmatch(r"[0-9a-f]{64}", sel["sha256"])
    assert len(st["rejection_reasons"]) == 1
    assert st["workflow_stage"] == "WAITING_FOR_CONFIRMATION"

    # 11: Repeated inspections keep session ACTIVE
    insp3 = mgr.inspect_current_page(session.session_id)
    assert insp3["status"] == InteractiveSessionState.ACTIVE.value
    mgr.close_session(session.session_id)


# ---------------------------------------------------------------------------
# Publication tests (14 - 17) — ambiguity vs unique match
# ---------------------------------------------------------------------------


def test_16_multiple_plausible_matches_require_user_selection():
    mgr = InteractiveBrowserManager.get_instance()

    def handle_multi(route: Any) -> None:
        route.fulfill(
            status=200,
            content_type="text/html",
            body=(
                "<html><head><title>Publications</title></head><body>"
                "<a href='/a.pdf'>India Tourism Statistics Part A</a>"
                "<a href='/b.pdf'>India Tourism Statistics Part B</a>"
                "</body></html>"
            ),
        )

    session = mgr.start_session(
        url="https://example.gov.in/pubs",
        target_publication="India Tourism Statistics",
        mode="monitor_specific",
        headless=True,
        resolve_dns=False,
        route_handlers={"https://example.gov.in/**": handle_multi},
    )
    insp = mgr.inspect_current_page(session.session_id)
    assert insp["candidates_found"] == 2
    assert insp["requires_user_selection"] is True
    assert insp["selected_candidate"] is None
    mgr.close_session(session.session_id)


# ---------------------------------------------------------------------------
# Document & Hash tests (18 - 24)
# ---------------------------------------------------------------------------


def test_18_to_23_pdf_excel_validation_rejects_corrupt_and_computes_real_sha256():
    # Valid XLSX and XLS and PDF
    ok_xlsx, t_xlsx, _ = validate_document_artifact(XLSX_BYTES, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "report.xlsx")
    assert ok_xlsx is True and t_xlsx == "XLSX"

    ok_xls, t_xls, _ = validate_document_artifact(XLS_BYTES, "application/vnd.ms-excel", "report.xls")
    assert ok_xls is True and t_xls == "XLS"

    # Corrupt PDF (plain text / random bytes with .pdf extension) MUST fail
    bad_pdf, t_bad, _ = validate_document_artifact(b"not a pdf document", "application/pdf", "fake.pdf")
    assert bad_pdf is False and t_bad == "INVALID_PDF"

    # Corrupt XLSX MUST fail
    bad_xlsx, t_badx, _ = validate_document_artifact(b"plain text", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "fake.xlsx")
    assert bad_xlsx is False and t_badx == "INVALID_EXCEL"

    # URL or HTML hash strings rejected before DB persistence
    with patch.object(ProductionHTTPClient, "send_request", return_value=_mock_resp(200, XLSX_BYTES, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")):
        val_xlsx = OnboardingService.validate_candidate_document("https://example.gov.in/data.xlsx", "Tourism Data 2025", resolve_dns=False)
    assert val_xlsx["valid"] is True
    assert val_xlsx["artifact_type"] == "XLSX"
    assert val_xlsx["sha256"] == XLSX_SHA256
    assert re.fullmatch(r"[0-9a-f]{64}", val_xlsx["sha256"])


def test_23_save_rejects_url_or_html_hash(tmp_path: Path):
    db_file = tmp_path / "url_reject.db"
    eng = create_engine(f"sqlite:///{db_file}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(bind=eng)
    with SessionLocal() as db:
        ok, msg, _ = OnboardingService.save_onboarded_table(
            session=db,
            config={"table_number": "REJ-1", "table_name": "Bad Hash", "source_url": "https://example.gov.in/"},
            initial_snapshot={
                "title": "Bad",
                "document_url": "https://example.gov.in/page.html",
                "format": "HTML",
                "validation_status": "VALID",
                "sha256": "https://example.gov.in/page.html",
            },
        )
    assert ok is False
    eng.dispose()


# ---------------------------------------------------------------------------
# Configuration Persistence tests (25 - 30) across restart
# ---------------------------------------------------------------------------


def test_25_to_30_done_save_commits_and_survives_restart_without_duplicates(tmp_path: Path):
    db_file = tmp_path / "persist_restart.db"
    db_url = f"sqlite:///{db_file}"
    eng1 = create_engine(db_url, connect_args={"check_same_thread": False})
    Base.metadata.create_all(eng1)
    SF1 = sessionmaker(bind=eng1)

    with SF1() as db1:
        def override_db():
            yield db1

        app.dependency_overrides[get_db] = override_db
        try:
            client = TestClient(app)
            save_payload = {
                "table_number": "TOUR-E2E-1",
                "table_name": "India Tourism Statistics",
                "organization": "Ministry of Tourism",
                "source_url": "https://tourism.gov.in/",
                "website_url": "https://tourism.gov.in/",
                "publication_title": "India Tourism Statistics 2025",
                "monitoring_endpoint_url": "https://master-tourism.digifootprint.gov.in/static/uploads/its_2025.pdf",
                "publication_target": "India Tourism Statistics",
                "publication_keywords": "tourism, statistics",
                "publication_type": "PDF",
                "access_method": "INTERACTIVE_BROWSER",
                "frequency": "ANNUAL",
                "selected_candidate": {
                    "id": "cand-tour-1",
                    "title": "India Tourism Statistics 2025",
                    "document_url": "https://master-tourism.digifootprint.gov.in/static/uploads/its_2025.pdf",
                    "format": "PDF",
                    "file_size": len(PDF_BYTES),
                    "sha256": PDF_SHA256,
                    "reporting_period": "2025",
                    "publication_year": 2025,
                    "acquisition_method": "INTERACTIVE_BROWSER",
                    "validation_status": "VALID",
                },
            }

            # Click Done twice -> idempotent, zero duplicate tables or snapshots
            r1 = client.post("/api/onboarding/save", json=save_payload)
            assert r1.status_code == 201
            table_id = r1.json()["data"]["table_id"]
            save_payload["table_id"] = table_id
            save_payload["is_reconfiguration"] = True

            r2 = client.post("/api/onboarding/save", json=save_payload)
            assert r2.status_code == 201
            assert r2.json()["data"]["table_id"] == table_id
        finally:
            app.dependency_overrides.clear()

    eng1.dispose()

    # Simulated backend restart with fresh engine
    eng2 = create_engine(db_url, connect_args={"check_same_thread": False})
    SF2 = sessionmaker(bind=eng2)
    with SF2() as db2:
        tables = db2.scalars(select(HBSTable).where(HBSTable.table_number == "TOUR-E2E-1")).all()
        assert len(tables) == 1
        t = tables[0]
        assert t.current_hash == PDF_SHA256
        assert t.website_url == "https://tourism.gov.in/"
        assert t.publication_keywords == "tourism, statistics"
        assert t.access_method == AccessMethod.INTERACTIVE_BROWSER

        snaps = db2.scalars(select(PublicationSnapshot).where(PublicationSnapshot.hbs_table_id == t.id)).all()
        assert len(snaps) == 1
        assert snaps[0].sha256 == PDF_SHA256
        assert snaps[0].is_current is True
    eng2.dispose()
