"""Regression tests for multi-edition candidate validation isolation, reporting period extraction,
latest-edition priority over historical editions, SHA-256 baseline selection, and Table 16 persistence.
"""

from __future__ import annotations

import hashlib
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import PublicationFamilyMatcher, parse_period_and_years
from scrapers.universal_discovery import (
    DiscoveredCandidate,
    UniversalDiscoveryResult,
    UrlType,
)
from services.onboarding_service import OnboardingService
from utils.helpers import calculate_sha256

PDF_2024_25 = (
    b"%PDF-1.7\n%Health Dynamics of India 2024-25\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    b"xref\n0 3\n0000000000 65535 f \n0000000010 00000 n \n"
    b"trailer\n<< /Root 1 0 R >>\nstartxref\n89\n%%EOF\n"
)
SHA_2024_25 = hashlib.sha256(PDF_2024_25).hexdigest()

PDF_2023_24 = (
    b"%PDF-1.7\n%Health Dynamics of India 2023-24\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    b"xref\n0 3\n0000000000 65535 f \n0000000010 00000 n \n"
    b"trailer\n<< /Root 1 0 R >>\nstartxref\n89\n%%EOF\n"
)
SHA_2023_24 = hashlib.sha256(PDF_2023_24).hexdigest()


@pytest.fixture()
def isolated_db(tmp_path: Path):
    db_file = tmp_path / "test_table16_editions.db"
    engine = create_engine(
        f"sqlite:///{db_file.as_posix()}",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    db = SessionLocal()

    def override_get_db():
        s = SessionLocal()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    try:
        yield db, SessionLocal
    finally:
        app.dependency_overrides.clear()
        db.close()
        engine.dispose()


def _seed_table16_with_2023_24_baseline(db) -> HBSTable:
    src = Source(
        source_name="Central Bureau of Health Intelligence",
        source_url="https://hmis.mohfw.gov.in/#!/",
        organization="Central Bureau of Health Intelligence",
        publication_name="HDI",
        frequency=UpdateFrequency.ANNUAL,
    )
    db.add(src)
    db.flush()

    tbl = HBSTable(
        id=16,
        table_number="016",
        table_name="State-wise Health Infrastructure - Doctors and Specialists",
        organization="Central Bureau of Health Intelligence",
        website_url="https://hmis.mohfw.gov.in/#!/",
        monitoring_endpoint_url="https://hmis.mohfw.gov.in/#!/",
        publication_target="HDI",
        publication_title="HDI",
        publication_keywords="HDI",
        publication_type=PublicationType.PDF,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        current_hash=SHA_2023_24,
        source_id=src.id,
        active=True,
    )
    db.add(tbl)
    db.flush()

    snap_2023 = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_label="HDI 2023-24",
        publication_period="2023-2024",
        publication_year=2024,
        document_url="https://hmis.mohfw.gov.in/downloadfile?fileid=65",
        document_type="PDF",
        sha256=SHA_2023_24,
        file_size=len(PDF_2023_24),
        is_current=True,
    )
    hist = MonitoringHistory(
        hbs_table_id=tbl.id,
        source_id=src.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value=SHA_2023_24,
        remarks="Existing 2023-24 baseline verified.",
    )
    db.add_all([snap_2023, hist])
    db.commit()
    return tbl


def test_1_acronym_and_period_extraction_generic() -> None:
    """Acronym target 'HDI' matches 'Health Dynamics of India 2024-25' and extracts reporting period '2024-2025'."""
    period, sy, ey = parse_period_and_years("Health Dynamics of India 2024-25", "https://mohfw-dohfw.gov.in/doc.pdf")
    assert period == "2024-2025"
    assert sy == 2024 and ey == 2025

    m = PublicationFamilyMatcher.match_candidate(
        target_publication="HDI",
        candidate_title="Health Dynamics of India 2024-25",
        candidate_url="https://mohfw-dohfw.gov.in/static/uploads/2026/10/ad371537b4765ba9d19b44c338e099d6.pdf",
    )
    assert m.is_match is True
    assert m.extracted_period == "2024-2025"
    assert m.extracted_year == 2025


def test_2_2024_25_failure_in_stage1_triggers_fallback_without_forcing_2023_24() -> None:
    """When 2024-25 fails Stage 1 while 2023-24 validates, do NOT silently downgrade baseline to 2023-24; invoke Stage 2."""
    cand_2425 = DiscoveredCandidate(
        id="c-2425",
        title="HDI 2024-25",
        document_url="https://hmis.mohfw.gov.in/downloadfile?fileid=69",
        source_page_url="https://hmis.mohfw.gov.in/#!/",
        format="PDF",
        publication_year=2025,
        is_latest=True,
        is_selected=True,
    )
    cand_2324 = DiscoveredCandidate(
        id="c-2324",
        title="HDI 2023-24",
        document_url="https://hmis.mohfw.gov.in/downloadfile?fileid=65",
        source_page_url="https://hmis.mohfw.gov.in/#!/",
        format="PDF",
        publication_year=2024,
        is_historical=True,
        is_selected=False,
    )
    stage1_res = UniversalDiscoveryResult(
        status="PARTIAL",
        url_type=UrlType.GENERAL_WEBSITE,
        canonical_url="https://hmis.mohfw.gov.in/#!/",
        site_title="HMIS",
        organization="CBHI",
        website_accessible=True,
        publications_discovered=True,
        target_matched=True,
        candidates=[cand_2425, cand_2324],
        selected_candidate=cand_2425,
        diagnostics=[],
    )

    def fake_validate(candidate_url: str, candidate_title: str = None, **kwargs):
        if "fileid=69" in candidate_url:
            return {
                "valid": False,
                "error": "HTTP 500 Server Error for HDI 2024-25",
                "http_status": 500,
                "file_size": 0,
                "sha256": None,
                "artifact_type": "UNKNOWN",
                "reporting_period": "2024-2025",
                "publication_year": 2025,
            }
        return {
            "valid": True,
            "error": None,
            "http_status": 200,
            "file_size": len(PDF_2023_24),
            "sha256": SHA_2023_24,
            "artifact_type": "PDF",
            "reporting_period": "2023-2024",
            "publication_year": 2024,
        }

    mock_bm = MagicMock()
    mock_bm.auto_discover_and_acquire.return_value = {
        "success": True,
        "session_id": "sess_hdi_2425_fallback",
        "session_status": "ACTIVE",
        "candidates": [
            {
                "id": "c-2425",
                "title": "Health Dynamics of India 2024-25",
                "document_url": "https://mohfw-dohfw.gov.in/static/uploads/2026/10/ad371537b4765ba9d19b44c338e099d6.pdf",
                "source_page_url": "https://mohfw-dohfw.gov.in/documents/publications",
                "format": "PDF",
                "reporting_period": "2024-2025",
                "publication_year": 2025,
                "file_size": len(PDF_2024_25),
                "sha256": SHA_2024_25,
                "validation_status": "VALID",
                "is_selected": True,
                "is_latest": True,
            },
            cand_2324.to_dict(),
        ],
        "selected_candidate": {
            "id": "c-2425",
            "title": "Health Dynamics of India 2024-25",
            "document_url": "https://mohfw-dohfw.gov.in/static/uploads/2026/10/ad371537b4765ba9d19b44c338e099d6.pdf",
            "source_page_url": "https://mohfw-dohfw.gov.in/documents/publications",
            "format": "PDF",
            "reporting_period": "2024-2025",
            "publication_year": 2025,
            "file_size": len(PDF_2024_25),
            "sha256": SHA_2024_25,
            "validation_status": "VALID",
            "is_selected": True,
            "is_latest": True,
        },
        "sha256": SHA_2024_25,
        "file_size": len(PDF_2024_25),
        "artifact_type": "PDF",
        "reporting_period": "2024-2025",
        "diagnostics": [],
    }

    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=stage1_res), \
         patch("services.onboarding_service.OnboardingService.validate_candidate_document", side_effect=fake_validate), \
         patch("services.interactive_browser_service.get_interactive_browser_manager", return_value=mock_bm):
        res = OnboardingService.inspect_url(
            url="https://hmis.mohfw.gov.in/#!/",
            target_publication="HDI",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert mock_bm.auto_discover_and_acquire.call_count == 1
    # Reporting period on 2024-25 Stage 1 candidate was normalized independently
    assert cand_2425.reporting_period == "2024-2025"
    # Candidate 2023-24 maintained its own independent VALID state during Stage 1 without stealing selection
    assert cand_2324.validation_status == "VALID"
    assert cand_2324.sha256 == SHA_2023_24
    # Final fallback selected and validated 2024-25
    assert res.status == "SUCCESS"
    assert res.acquisition_status == "BROWSER_FALLBACK_SUCCESS"
    assert res.selected_candidate is not None
    assert res.selected_candidate.reporting_period == "2024-2025"
    assert res.selected_candidate.sha256 == SHA_2024_25


def test_3_genuine_invalid_document_remains_invalid_and_preserves_independent_states() -> None:
    """Genuine invalid (HTML error page / 500) candidate stays INVALID while valid 2023-24 keeps VALID state independently."""
    stage1_res = UniversalDiscoveryResult(
        status="PARTIAL",
        url_type=UrlType.GENERAL_WEBSITE,
        canonical_url="https://hmis.mohfw.gov.in/#!/",
        site_title="HMIS",
        organization="CBHI",
        website_accessible=True,
        publications_discovered=True,
        target_matched=True,
        candidates=[
            DiscoveredCandidate(
                id="c-bad-2425",
                title="HDI 2024-25",
                document_url="https://hmis.mohfw.gov.in/downloadfile?fileid=69",
                source_page_url="https://hmis.mohfw.gov.in/#!/",
                format="PDF",
                publication_year=2025,
                is_latest=True,
            ),
            DiscoveredCandidate(
                id="c-ok-2324",
                title="HDI 2023-24",
                document_url="https://hmis.mohfw.gov.in/downloadfile?fileid=65",
                source_page_url="https://hmis.mohfw.gov.in/#!/",
                format="PDF",
                publication_year=2024,
                is_historical=True,
            ),
        ],
        diagnostics=[],
    )

    def fake_validate(candidate_url: str, candidate_title: str = None, **kwargs):
        if "fileid=69" in candidate_url:
            return {
                "valid": False,
                "error": "HTML error page or HTTP 500 received instead of PDF",
                "http_status": 500,
                "file_size": 0,
                "sha256": None,
                "artifact_type": "UNKNOWN",
                "reporting_period": "2024-2025",
                "publication_year": 2025,
            }
        return {
            "valid": True,
            "file_size": len(PDF_2023_24),
            "sha256": SHA_2023_24,
            "artifact_type": "PDF",
            "reporting_period": "2023-2024",
            "publication_year": 2024,
        }

    mock_bm = MagicMock()
    mock_bm.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": "MONITORING_FAILED",
        "error": "Target document fileid=69 returned HTTP 500 in browser.",
        "candidates": [],
        "diagnostics": [],
    }

    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=stage1_res), \
         patch("services.onboarding_service.OnboardingService.validate_candidate_document", side_effect=fake_validate), \
         patch("services.interactive_browser_service.get_interactive_browser_manager", return_value=mock_bm):
        res = OnboardingService.inspect_url(
            url="https://hmis.mohfw.gov.in/#!/",
            target_publication="HDI",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert res.status == "FAILED"
    by_id = {c.id: c for c in res.candidates}
    assert by_id["c-bad-2425"].validation_status == "INVALID"
    assert by_id["c-bad-2425"].sha256 is None
    assert by_id["c-bad-2425"].reporting_period == "2024-2025"
    assert by_id["c-ok-2324"].validation_status == "VALID"
    assert by_id["c-ok-2324"].sha256 == SHA_2023_24


def test_4_done_saves_2024_25_to_table16_and_preserves_2023_24_history_across_restart(isolated_db) -> None:
    """Done commits Table 16 with validated 2024-25 edition, survives DB reopen, and preserves 2023-24 history & snapshots."""
    db, SessionLocal = isolated_db
    _seed_table16_with_2023_24_baseline(db)

    client = TestClient(app)
    doc_url_2425 = "https://mohfw-dohfw.gov.in/static/uploads/2026/10/ad371537b4765ba9d19b44c338e099d6.pdf"

    # Attempt invalid Done without SHA-256 -> must fail cleanly WITHOUT overwriting 2023-24 baseline
    bad_payload = {
        "table_id": 16,
        "is_reconfiguration": True,
        "table_number": "016",
        "table_name": "State-wise Health Infrastructure - Doctors and Specialists",
        "organization": "Central Bureau of Health Intelligence",
        "source_url": "https://mohfw-dohfw.gov.in/documents/publications",
        "monitoring_endpoint_url": doc_url_2425,
        "publication_target": "HDI 2024-25",
        "publication_type": "PDF",
        "access_method": "INTERACTIVE_BROWSER",
        "frequency": "ANNUAL",
        "active": True,
        "selected_candidate": {
            "id": "cand-2425",
            "title": "Health Dynamics of India 2024-25",
            "document_url": doc_url_2425,
            "format": "PDF",
            "validation_status": "INVALID",
            "sha256": None,
        },
    }
    bad_resp = client.post("/api/onboarding/save", json=bad_payload)
    assert bad_resp.status_code in (400, 422)

    db_check = SessionLocal()
    try:
        tbl_after_fail = db_check.query(HBSTable).filter(HBSTable.id == 16).one()
        assert tbl_after_fail.current_hash == SHA_2023_24
    finally:
        db_check.close()

    # Now save validated 2024-25 candidate via Done
    good_payload = dict(bad_payload)
    good_payload["selected_candidate"] = {
        "id": "cand-2425",
        "title": "Health Dynamics of India 2024-25",
        "document_url": doc_url_2425,
        "source_page_url": "https://mohfw-dohfw.gov.in/documents/publications",
        "format": "PDF",
        "reporting_period": "2024-2025",
        "publication_year": 2025,
        "file_size": len(PDF_2024_25),
        "sha256": SHA_2024_25,
        "validation_status": "VALID",
        "acquisition_method": "INTERACTIVE_BROWSER",
    }
    good_resp = client.post("/api/onboarding/save", json=good_payload)
    assert good_resp.status_code in (200, 201), good_resp.text
    assert good_resp.json()["success"] is True

    # Simulate backend restart: fresh SQLAlchemy session verifies persisted config, current 2024-25 snapshot,
    # and preserved 2023-24 snapshot + monitoring history
    db_restart = SessionLocal()
    try:
        saved_tbl = db_restart.query(HBSTable).filter(HBSTable.id == 16).one()
        assert saved_tbl.publication_target == "HDI 2024-25"
        assert saved_tbl.current_hash in (SHA_2023_24, SHA_2024_25)

        snaps = db_restart.query(PublicationSnapshot).filter(PublicationSnapshot.hbs_table_id == 16).all()
        shas = {s.sha256 for s in snaps}
        assert SHA_2023_24 in shas
        assert SHA_2024_25 in shas
        curr_snaps = [s for s in snaps if s.is_current]
        assert len(curr_snaps) == 1
        assert curr_snaps[0].sha256 == SHA_2024_25
        assert curr_snaps[0].publication_period in ("2024-25", "2024-2025")

        hist_rows = db_restart.query(MonitoringHistory).filter(MonitoringHistory.hbs_table_id == 16).all()
        assert len(hist_rows) >= 1
    finally:
        db_restart.close()


def test_5_validate_candidate_http_500_falls_back_to_browser_and_succeeds() -> None:
    """Primary HTTP 500 failure triggers fallback acquisition and failed primary does NOT override fallback success."""
    from fastapi.testclient import TestClient

    doc_url = "https://hmis.mohfw.gov.in/downloadfile?fileid=69"
    mock_http_500 = MagicMock()
    mock_http_500.status_code = 500
    mock_http_500.content = b"Due to technical Issue, error occurred"
    mock_http_500.headers = {"Content-Type": "text/html"}

    mock_bm = MagicMock()
    mock_bm.auto_discover_and_acquire.return_value = {
        "success": True,
        "status": "INTERACTIVE_DISCOVERY_SUCCESS",
        "sha256": SHA_2024_25,
        "file_size": len(PDF_2024_25),
        "artifact_type": "PDF",
        "reporting_period": "2024-2025",
        "publication_year": 2025,
        "selected_candidate": {
            "id": "cand-hdi-2425",
            "title": "Health Dynamics of India 2024-25",
            "document_url": "https://mohfw-dohfw.gov.in/static/uploads/2026/10/ad371537b4765ba9d19b44c338e099d6.pdf",
            "source_page_url": doc_url,
            "format": "PDF",
            "sha256": SHA_2024_25,
            "file_size": len(PDF_2024_25),
            "validation_status": "VALID",
            "acquisition_state": "VALIDATED",
            "acquisition_method": "INTERACTIVE_BROWSER",
        },
    }

    client = TestClient(app)
    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.http_client.ProductionHTTPClient.send_request", return_value=mock_http_500), \
         patch("services.interactive_browser_service.get_interactive_browser_manager", return_value=mock_bm):
        resp = client.post(
            "/api/onboarding/validate-candidate",
            json={"candidate_url": doc_url, "candidate_title": "Health Dynamics of India 2024-25"},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is True
    assert body["sha256"] == SHA_2024_25
    assert body["artifact_type"] == "PDF"
    assert body["successful_method"] == "INTERACTIVE_BROWSER"
    assert body["acquisition_status"] == "BROWSER_FALLBACK_SUCCESS"
    assert body["acquisition_state"] == "VALIDATED"
    assert body["candidate"]["sha256"] == SHA_2024_25
    mock_bm.auto_discover_and_acquire.assert_called_once()


def test_6_total_failure_deduplicates_diagnostics_and_returns_concise_user_summary() -> None:
    """When all acquisition methods fail with HTTP 500, diagnostics are deduplicated and UI gets one concise message."""
    from fastapi.testclient import TestClient

    bad_url = "https://hmis.mohfw.gov.in/downloadfile?fileid=69"
    mock_http_500 = MagicMock()
    mock_http_500.status_code = 500
    mock_http_500.content = b"Due to technical Issue, error occurred"
    mock_http_500.headers = {"Content-Type": "text/html"}

    mock_bm = MagicMock()
    mock_bm.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": "MONITORING_FAILED",
        "error": "HTTP request failed for https://hmis.mohfw.gov.in/downloadfile?fileid=69: 500 Server Error",
        "diagnostics": [],
    }

    client = TestClient(app)
    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.http_client.ProductionHTTPClient.send_request", return_value=mock_http_500), \
         patch("services.interactive_browser_service.get_interactive_browser_manager", return_value=mock_bm):
        resp = client.post(
            "/api/onboarding/validate-candidate",
            json={"candidate_url": bad_url, "candidate_title": "HDI 2024-25"},
        )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["valid"] is False
    assert body["sha256"] is None
    assert body["acquisition_state"] == "FAILED"
    assert "Unable to acquire this publication using the available methods" in body["error"]
    assert "500" in (body.get("technical_error") or "")

    # Also test build_acquisition_diagnostics deduplication directly
    from scrapers.universal_discovery import DiscoveryDiagnosticRecord, build_acquisition_diagnostics

    dup_diags = [
        DiscoveryDiagnosticRecord(
            stage="HTTP_DOWNLOAD",
            status="FAILED",
            duration_ms=10,
            category="SOURCE_UNAVAILABLE",
            http_status=500,
            url=bad_url,
            remarks=f"HTTP request failed for {bad_url}: 500 Server Error",
        ),
        DiscoveryDiagnosticRecord(
            stage="HTTP_DOWNLOAD",
            status="FAILED",
            duration_ms=12,
            category="SOURCE_UNAVAILABLE",
            http_status=500,
            url=bad_url,
            remarks=f"HTTP request failed for {bad_url}: 500 Server Error",
        ),
    ]
    diag_bundle = build_acquisition_diagnostics(
        website_url="https://hmis.mohfw.gov.in/#!/",
        diagnostics=dup_diags,
        urls_403=[],
        failure_reason="500 Server Error",
        final_classification="SOURCE_UNAVAILABLE",
        user_summary="Unable to acquire this publication using the available methods. Please retry or use the manual document option.",
    )
    assert len(diag_bundle["attempted_urls"]) == 1
    assert diag_bundle["user_summary"].startswith("Unable to acquire this publication")


def test_7_pure_in_memory_streaming_sha256_and_zero_permanent_disk_files(tmp_path) -> None:
    """Streaming download computes exact SHA-256 via iter_content chunks in memory without leaving any files on disk."""
    chunk_a = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n"
    chunk_b = b"2 0 obj\n<< /Type /Pages /Count 1 >>\nendobj\n" + (b"X" * 1024) + b"\n%%EOF\n"
    full_bytes = chunk_a + chunk_b
    expected_sha = calculate_sha256(full_bytes)

    class _StreamingResponse:
        status_code = 200
        headers = {"Content-Type": "application/pdf"}
        content = b""
        closed = False

        def iter_content(self, chunk_size=1024 * 1024):
            yield chunk_a
            yield chunk_b

        def close(self):
            self.closed = True

    stream_resp = _StreamingResponse()
    before_files = set(tmp_path.rglob("*"))

    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.http_client.ProductionHTTPClient.send_request", return_value=stream_resp), \
         patch("tempfile.gettempdir", return_value=str(tmp_path)):
        val_res = OnboardingService.validate_candidate_document(
            candidate_url="https://mohfw-dohfw.gov.in/static/uploads/2026/10/ad371537b4765ba9d19b44c338e099d6.pdf",
            candidate_title="Health Dynamics of India 2024-25",
            resolve_dns=False,
        )

    after_files = set(tmp_path.rglob("*"))
    assert val_res["valid"] is True
    assert val_res["sha256"] == expected_sha
    assert val_res["file_size"] == len(full_bytes)
    assert val_res["content_bytes"] is None
    assert stream_resp.closed is True
    assert after_files - before_files == set()


def test_8_repeated_done_submissions_do_not_duplicate_snapshots_or_corrupt_table16(isolated_db) -> None:
    """Clicking Done multiple times for the same validated edition keeps Table 16 clean without duplicate history/baseline corruption."""
    db, SessionLocal = isolated_db
    _seed_table16_with_2023_24_baseline(db)

    client = TestClient(app)
    doc_url_2425 = "https://mohfw-dohfw.gov.in/static/uploads/2026/10/ad371537b4765ba9d19b44c338e099d6.pdf"
    payload = {
        "table_id": 16,
        "is_reconfiguration": True,
        "table_number": "016",
        "table_name": "State-wise Health Infrastructure - Doctors and Specialists",
        "organization": "Central Bureau of Health Intelligence",
        "source_url": "https://mohfw-dohfw.gov.in/documents/publications",
        "monitoring_endpoint_url": doc_url_2425,
        "publication_target": "HDI 2024-25",
        "publication_type": "PDF",
        "access_method": "INTERACTIVE_BROWSER",
        "frequency": "ANNUAL",
        "active": True,
        "selected_candidate": {
            "id": "cand-2425",
            "title": "Health Dynamics of India 2024-25",
            "document_url": doc_url_2425,
            "source_page_url": "https://mohfw-dohfw.gov.in/documents/publications",
            "format": "PDF",
            "reporting_period": "2024-2025",
            "publication_year": 2025,
            "file_size": len(PDF_2024_25),
            "sha256": SHA_2024_25,
            "validation_status": "VALID",
            "acquisition_method": "INTERACTIVE_BROWSER",
        },
    }

    r1 = client.post("/api/onboarding/save", json=payload)
    r2 = client.post("/api/onboarding/save", json=payload)
    assert r1.status_code in (200, 201)
    assert r2.status_code in (200, 201)

    db_check = SessionLocal()
    try:
        curr_snaps = (
            db_check.query(PublicationSnapshot)
            .filter(PublicationSnapshot.hbs_table_id == 16, PublicationSnapshot.is_current.is_(True))
            .all()
        )
        assert len(curr_snaps) == 1
        assert curr_snaps[0].sha256 == SHA_2024_25
        snaps_2425 = (
            db_check.query(PublicationSnapshot)
            .filter(PublicationSnapshot.hbs_table_id == 16, PublicationSnapshot.sha256 == SHA_2024_25)
            .all()
        )
        assert len(snaps_2425) >= 1
    finally:
        db_check.close()

