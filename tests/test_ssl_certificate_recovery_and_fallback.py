"""Regression tests for secure SSL/TLS certificate recovery, AIA intermediate completion,
enterprise CA support, interactive-browser fallback, and SHA-256 baseline persistence.
"""

from __future__ import annotations

import hashlib
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import certifi
import pytest
import requests
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    DiscoveryStageStatus,
    HBSTable,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.http_client import ProductionHTTPClient
from scrapers.universal_discovery import DiscoveredCandidate, DiscoveryDiagnosticRecord, UniversalDiscoveryResult, UrlType
from services.onboarding_service import OnboardingService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator
from utils.exceptions import SSLCertificateVerificationFailure

SAMPLE_PDF_BYTES = (
    b"%PDF-1.4\n"
    b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
    b"2 0 obj\n<< /Type /Pages /Kids [] /Count 0 >>\nendobj\n"
    b"xref\n0 3\n0000000000 65535 f \n0000000010 00000 n \n"
    b"trailer\n<< /Root 1 0 R >>\nstartxref\n89\n%%EOF\n"
)
SAMPLE_PDF_SHA256 = hashlib.sha256(SAMPLE_PDF_BYTES).hexdigest()


@pytest.fixture()
def isolated_db(tmp_path: Path):
    db_file = tmp_path / "test_ssl_recovery.db"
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


def _make_pdf_response(url: str, content: bytes = SAMPLE_PDF_BYTES, status_code: int = 200) -> requests.Response:
    resp = requests.Response()
    resp.status_code = status_code
    resp.url = url
    resp._content = content
    resp.headers["Content-Type"] = "application/pdf"
    return resp


def test_1_valid_ssl_certificate_normal_download_succeeds() -> None:
    """Valid TLS certificate: normal verification succeeds without fallback retries or verify=False."""
    url = "https://official.gov.in/reports/nhp-valid.pdf"
    client = ProductionHTTPClient(total_timeout=15, max_retries=0)
    verify_calls: List[Any] = []

    def fake_request(method: str = "", url: str = "", **kwargs: Any) -> requests.Response:
        verify_calls.append(kwargs.get("verify"))
        assert kwargs.get("verify") not in (False, None), "TLS verification must remain enabled"
        return _make_pdf_response(url)

    with patch.object(client._session, "request", side_effect=fake_request), \
         patch("scrapers.http_client.resolve_aia_intermediate_bundle", return_value=None):
        resp = client.send_request("GET", url, timeout=15)

    assert resp.status_code == 200
    assert resp.content == SAMPLE_PDF_BYTES
    assert len(verify_calls) == 1
    assert getattr(resp, "_ssl_recovery_status", None) is None


def test_2_missing_ca_in_primary_bundle_recovers_via_certifi_and_enterprise_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing CA in primary bundle: updated certifi or explicit enterprise CA bundle retry succeeds strictly."""
    url = "https://cbhidghs.mohfw.gov.in/sites/default/files/NHP/NHP-2023-Last-Final.pdf"
    stale_bundle = tmp_path / "stale_bundle.pem"
    stale_bundle.write_text("# empty stale bundle\n", encoding="utf-8")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(stale_bundle))

    enterprise_bundle = tmp_path / "enterprise_proxy_ca.pem"
    enterprise_bundle.write_text("-----BEGIN CERTIFICATE-----\nMIIB_FAKE_ENT\n-----END CERTIFICATE-----\n", encoding="utf-8")
    monkeypatch.setenv("ENTERPRISE_CA_BUNDLE", str(enterprise_bundle))

    client = ProductionHTTPClient(total_timeout=15, max_retries=0)
    verify_trace: List[str] = []

    def fake_request(method: str = "", url: str = "", **kwargs: Any) -> requests.Response:
        v = str(kwargs.get("verify"))
        verify_trace.append(v)
        assert kwargs.get("verify") is not False, "Must never disable verify"
        # Primary stale bundle AND certifi-only fail, then ENTERPRISE_CA_BUNDLE succeeds!
        if "certifi_plus_enterprise" in v:
            return _make_pdf_response(url)
        raise requests.exceptions.SSLError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate"
        )

    with patch.object(client._session, "request", side_effect=fake_request), \
         patch("scrapers.http_client.resolve_aia_intermediate_bundle", return_value=None):
        resp = client.send_request("GET", url, timeout=15)

    assert resp.status_code == 200
    assert getattr(resp, "_ssl_recovery_status", None) == "CA_BUNDLE_RETRY_SUCCESS"
    ssl_diag = getattr(resp, "_ssl_diagnostics", {})
    assert ssl_diag["ca_bundle_label"] == "ENTERPRISE_CA_BUNDLE"
    assert len(verify_trace) >= 3
    assert any("cacert.pem" in p for p in verify_trace)


def test_2b_incomplete_chain_recovers_strictly_via_aia_intermediate_chaining(tmp_path: Path) -> None:
    """Incomplete TLS server chain recovers cleanly via RFC 5280 AIA intermediate chaining."""
    url = "https://cbhidghs.mohfw.gov.in/sites/default/files/NHP/NHP-2023-Last-Final.pdf"
    aia_pem = tmp_path / "aia_chain.pem"
    aia_pem.write_text("# certifi + intermediate CA\n", encoding="utf-8")

    client = ProductionHTTPClient(total_timeout=15, max_retries=0)
    verify_calls: List[str] = []

    def fake_request(method: str = "", url: str = "", **kwargs: Any) -> requests.Response:
        v = str(kwargs.get("verify"))
        verify_calls.append(v)
        if v == str(aia_pem):
            return _make_pdf_response(url)
        raise requests.exceptions.SSLError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: unable to get local issuer certificate"
        )

    with patch.object(client._session, "request", side_effect=fake_request), \
         patch("scrapers.http_client.resolve_aia_intermediate_bundle", return_value=str(aia_pem)):
        resp = client.send_request("GET", url, timeout=15)

    assert resp.status_code == 200
    assert getattr(resp, "_ssl_recovery_status", None) == "CA_BUNDLE_RETRY_SUCCESS"
    assert getattr(resp, "_ssl_diagnostics", {})["ca_bundle_label"] == "AIA_INTERMEDIATE_CHAIN"
    assert verify_calls[-1] == str(aia_pem)


def test_3_invalid_or_self_signed_certificate_fails_securely() -> None:
    """Self-signed or untrusted certificate: strict TLS fails cleanly with SSL_CERTIFICATE_FAILURE (no verify=False)."""
    url = "https://self-signed.example.gov.in/report.pdf"
    client = ProductionHTTPClient(total_timeout=15, max_retries=0)
    verify_values: List[Any] = []

    def fake_request(method: str = "", url: str = "", **kwargs: Any) -> requests.Response:
        verify_values.append(kwargs.get("verify"))
        assert kwargs.get("verify") not in (False, None), "Security violation: verify=False attempted"
        raise requests.exceptions.SSLError(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self signed certificate (_ssl.c:1108)"
        )

    with patch.object(client._session, "request", side_effect=fake_request), \
         patch("scrapers.http_client.resolve_aia_intermediate_bundle", return_value=None):
        with pytest.raises(SSLCertificateVerificationFailure) as exc_info:
            client.send_request("GET", url, timeout=15)

    assert exc_info.value.classification == "SSL_CERTIFICATE_FAILURE"
    assert False not in verify_values

    # Also verify OnboardingService.validate_candidate_document returns SSL_CERTIFICATE_FAILURE
    with patch("scrapers.http_client.ProductionHTTPClient.send_request", side_effect=exc_info.value), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)):
        val_res = OnboardingService.validate_candidate_document(url, resolve_dns=False)

    assert val_res["valid"] is False
    assert val_res["classification"] == "SSL_CERTIFICATE_FAILURE"
    assert val_res["acquisition_status"] == "SSL_CERTIFICATE_FAILURE"
    assert "self signed certificate" in (val_res.get("certificate_error") or "")
    assert val_res["sha256"] is None


def test_4_ssl_failure_automatically_triggers_browser_fallback_and_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """SSL certificate failure during automated download transitions automatically to Interactive Browser fallback."""
    target_url = "https://cbhidghs.mohfw.gov.in/sites/default/files/NHP/NHP-2023-Last-Final.pdf"
    cert_err = "CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate"

    stage1_ssl_failure = UniversalDiscoveryResult(
        status="PARTIAL",
        url_type=UrlType.DIRECT_DOCUMENT,
        canonical_url=target_url,
        site_title="CBHI",
        organization="Ministry of Health and Family Welfare",
        website_accessible=True,
        publications_discovered=True,
        candidates=[
            DiscoveredCandidate(
                id="cand-nhp",
                title="National Health Profile 2023",
                document_url=target_url,
                source_page_url=target_url,
                format="PDF",
                validation_status="UNVALIDATED",
            )
        ],
        diagnostics=[],
    )

    mock_browser_mgr = MagicMock()
    mock_browser_mgr.auto_discover_and_acquire.return_value = {
        "success": True,
        "session_id": "sess_ssl_browser_ok",
        "session_status": "ACTIVE",
        "last_activity_at": datetime.now(timezone.utc).isoformat(),
        "candidates": [
            {
                "id": "cand-nhp",
                "title": "National Health Profile 2023",
                "document_url": target_url,
                "source_page_url": target_url,
                "format": "PDF",
                "file_size": len(SAMPLE_PDF_BYTES),
                "sha256": SAMPLE_PDF_SHA256,
                "validation_status": "VALID",
                "is_selected": True,
            }
        ],
        "selected_candidate": {
            "id": "cand-nhp",
            "title": "National Health Profile 2023",
            "document_url": target_url,
            "source_page_url": target_url,
            "format": "PDF",
            "file_size": len(SAMPLE_PDF_BYTES),
            "sha256": SAMPLE_PDF_SHA256,
            "validation_status": "VALID",
            "is_selected": True,
        },
        "sha256": SAMPLE_PDF_SHA256,
        "file_size": len(SAMPLE_PDF_BYTES),
        "artifact_type": "PDF",
        "reporting_period": "2023",
        "diagnostics": [
            {
                "stage": "INTERACTIVE_BROWSER_FALLBACK",
                "status": "SUCCESS",
                "duration_ms": 120,
                "category": "SUCCESS",
                "classification": "SUCCESS",
                "url": target_url,
                "remarks": "Visible browser downloaded and validated PDF.",
            }
        ],
    }

    with patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=stage1_ssl_failure), \
         patch(
             "services.onboarding_service.OnboardingService.validate_candidate_document",
             return_value={
                 "valid": False,
                 "error": cert_err,
                 "classification": "SSL_CERTIFICATE_FAILURE",
                 "acquisition_status": "SSL_CERTIFICATE_FAILURE",
                 "certificate_error": cert_err,
                 "attempted_methods": ["DEFAULT_CA_BUNDLE", "CERTIFI_CA_BUNDLE"],
                 "file_size": 0,
                 "sha256": None,
                 "artifact_type": "UNKNOWN",
             },
         ), \
         patch("services.interactive_browser_service.get_interactive_browser_manager", return_value=mock_browser_mgr):
        res = OnboardingService.inspect_url(
            url=target_url,
            target_publication="National Health Profile 2023",
            mode="monitor_specific",
            resolve_dns=False,
        )

    assert res.status == "SUCCESS"
    assert res.final_classification == "SUCCESS"
    assert res.acquisition_status == "BROWSER_FALLBACK_SUCCESS"
    assert res.successful_acquisition_method == "INTERACTIVE_BROWSER"
    assert res.certificate_error == cert_err
    assert res.selected_candidate is not None
    assert res.selected_candidate.sha256 == SAMPLE_PDF_SHA256
    assert mock_browser_mgr.auto_discover_and_acquire.call_count == 1


def test_5_all_methods_fail_reports_ssl_and_manual_required_preserving_baseline(isolated_db) -> None:
    """When SSL fails across HTTP + Browser, preserve existing baseline hash and report SSL_CERTIFICATE_FAILURE / MANUAL_DOWNLOAD_REQUIRED."""
    db, _ = isolated_db
    orig_hash = "a" * 64
    src = Source(
        source_name="CBHI MoHFW",
        source_url="https://cbhidghs.mohfw.gov.in/",
        organization="CBHI",
        publication_name="National Health Profile",
        frequency=UpdateFrequency.ANNUAL,
    )
    db.add(src)
    db.flush()

    tbl = HBSTable(
        table_number="CBHI-01",
        table_name="National Health Profile",
        source_id=src.id,
        monitoring_endpoint_url="https://cbhidghs.mohfw.gov.in/sites/default/files/NHP/NHP-2023-Last-Final.pdf",
        publication_target="National Health Profile 2023",
        publication_type=PublicationType.PDF,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.ANNUAL,
        current_hash=orig_hash,
        active=True,
    )
    db.add(tbl)
    db.flush()

    snap = PublicationSnapshot(
        hbs_table_id=tbl.id,
        publication_label="National Health Profile 2022",
        publication_period="2022",
        publication_year=2022,
        document_url=tbl.monitoring_endpoint_url,
        document_type="PDF",
        sha256=orig_hash,
        is_current=True,
    )
    db.add(snap)
    db.commit()

    # Orchestrator two-stage failure (Stage 1 SSL failure + Stage 2 browser failure)
    mock_sam = MagicMock()
    mock_sam.access_source.side_effect = SSLCertificateVerificationFailure(
        "SSL_CERTIFICATE_FAILURE: unable to get local issuer certificate",
        url=tbl.monitoring_endpoint_url,
        certificate_error="CERTIFICATE_VERIFY_FAILED: unable to get local issuer certificate",
    )
    mock_bm = MagicMock()
    mock_bm.auto_discover_and_acquire.return_value = {
        "success": False,
        "status": DiscoveryStageStatus.MONITORING_FAILED.value,
        "failure_reason": "SSL_CERTIFICATE_FAILURE",
        "error": "net::ERR_CERT_AUTHORITY_INVALID",
        "candidates": [],
        "diagnostics": [],
    }

    orch = TwoStageDiscoveryOrchestrator()
    with patch("services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance", return_value=mock_bm):
        two_res = orch.execute_two_stage_discovery(
            table=tbl,
            source=src,
            previous_metadata=None,
            source_access_manager=mock_sam,
        )

    assert two_res.final_classification == "SSL_CERTIFICATE_FAILURE"
    assert two_res.acquisition_status == "MANUAL_DOWNLOAD_REQUIRED"
    assert "unable to get local issuer certificate" in (two_res.certificate_error or "")
    assert two_res.sha256 is None

    # Verify DB baseline hash and snapshot are completely untouched
    refreshed_tbl = db.get(HBSTable, tbl.id)
    assert refreshed_tbl.current_hash == orig_hash
    refreshed_snap = db.query(PublicationSnapshot).filter(
        PublicationSnapshot.hbs_table_id == tbl.id,
        PublicationSnapshot.is_current == True,  # noqa: E712
    ).one()
    assert refreshed_snap.sha256 == orig_hash


def test_6_successful_recovery_generates_and_persists_exact_sha256_in_db(isolated_db) -> None:
    """Successful acquisition recovery persists exact 64-char PDF SHA-256 to DB across new sessions."""
    _, SessionLocal = isolated_db
    client = TestClient(app)
    doc_url = "https://cbhidghs.mohfw.gov.in/sites/default/files/NHP/NHP-2023-Last-Final.pdf"

    save_payload = {
        "table_number": "CBHI-NHP-2023",
        "table_name": "National Health Profile 2023",
        "organization": "CBHI, Ministry of Health & Family Welfare",
        "source_url": doc_url,
        "monitoring_endpoint_url": doc_url,
        "publication_target": "National Health Profile 2023",
        "publication_title": "National Health Profile 2023",
        "access_method": "AUTO",
        "publication_type": "PDF",
        "frequency": "ANNUAL",
        "active": True,
        "selected_candidate": {
            "id": "nhp-2023",
            "title": "National Health Profile 2023",
            "document_url": doc_url,
            "source_page_url": doc_url,
            "format": "PDF",
            "reporting_period": "2023",
            "publication_year": 2023,
            "file_size": len(SAMPLE_PDF_BYTES),
            "sha256": SAMPLE_PDF_SHA256,
            "validation_status": "VALID",
            "acquisition_method": "AUTO",
        },
    }

    resp = client.post("/api/onboarding/save", json=save_payload)
    assert resp.status_code in (200, 201), resp.text
    body = resp.json()
    assert body["success"] is True
    assert body["data"]["current_hash"] == SAMPLE_PDF_SHA256

    # Simulate fresh session / backend restart query against persisted DB file
    db2 = SessionLocal()
    try:
        saved_tbl = db2.query(HBSTable).filter(HBSTable.table_number == "CBHI-NHP-2023").one()
        assert saved_tbl.current_hash == SAMPLE_PDF_SHA256
        snap = db2.query(PublicationSnapshot).filter(
            PublicationSnapshot.hbs_table_id == saved_tbl.id,
            PublicationSnapshot.is_current == True,  # noqa: E712
        ).one()
        assert snap.sha256 == SAMPLE_PDF_SHA256
        assert snap.document_url == doc_url
    finally:
        db2.close()
