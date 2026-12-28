"""Universal Acquisition Framework Regression Test Suite.

Validates the central AcquisitionOrchestrator, PublicationMatchingService,
ArtifactValidationService, SourceAccessManager universal fallback, and
end-to-end onboarding-to-baseline persistence without organization-specific code.
"""

from __future__ import annotations

import hashlib
import os
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from database.models import AccessMethod, Base, HBSTable, PublicationSnapshot, PublicationType, Source, UpdateFrequency
from scrapers.source_access import SourceAccessManager
from scrapers.universal_discovery import DiscoveredCandidate, UniversalDiscoveryEngine
from services.acquisition_orchestrator import AcquisitionOrchestrator, AcquisitionRequest
from services.artifact_validation_service import ArtifactValidationService
from services.publication_matching_service import PublicationMatchingService
from utils.exceptions import SSLCertificateVerificationFailure

VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\ntrailer\n<< /Root 1 0 R >>\n%%EOF\n"
VALID_XLSX_BYTES = b"PK\x03\x04" + b"\x00" * 64
INVALID_HTML_BYTES = b"<!DOCTYPE html><html><body>Error 500</body></html>"


def _mock_resp(status_code: int = 200, content: bytes = b"", headers: dict | None = None, url: str = "https://unknown-portal.org/"):
    r = MagicMock()
    r.status_code = status_code
    r.content = content
    r.text = content.decode("utf-8", errors="replace")
    r.headers = headers or {"Content-Type": "text/html; charset=utf-8"}
    r.url = url
    r.history = []
    return r


def test_artifact_validation_service_validates_and_cleans_temp_dir():
    res_pdf = ArtifactValidationService.validate_and_hash_bytes(
        VALID_PDF_BYTES, mime_type="application/pdf", filename="report.pdf"
    )
    assert res_pdf.valid is True
    assert res_pdf.artifact_type == "PDF"
    assert res_pdf.sha256 == hashlib.sha256(VALID_PDF_BYTES).hexdigest()
    assert len(res_pdf.sha256) == 64

    res_html = ArtifactValidationService.validate_and_hash_bytes(
        INVALID_HTML_BYTES, mime_type="text/html", filename="report.pdf"
    )
    assert res_html.valid is False
    assert res_html.sha256 is None

    res_empty = ArtifactValidationService.validate_and_hash_bytes(b"", filename="empty.pdf")
    assert res_empty.valid is False

    created_path = None
    with ArtifactValidationService.temporary_processing_dir() as tmp_dir:
        created_path = tmp_dir
        assert os.path.isdir(tmp_dir)
        tmp_file = os.path.join(tmp_dir, "temp.pdf")
        with open(tmp_file, "wb") as f:
            f.write(VALID_PDF_BYTES)
    assert created_path is not None and not os.path.exists(created_path)


def test_publication_matching_service_strict_matching_and_rejection():
    cands = [
        DiscoveredCandidate(
            id="1",
            title="Tender for Office Stationery 2025",
            document_url="https://example.org/tender.pdf",
            source_page_url="https://example.org/",
            format="PDF",
        ),
        DiscoveredCandidate(
            id="2",
            title="Annual Economic Survey 2023-24",
            document_url="https://example.org/aes_2023_24.pdf",
            source_page_url="https://example.org/",
            format="PDF",
        ),
        DiscoveredCandidate(
            id="3",
            title="Annual Economic Survey 2024-25",
            document_url="https://example.org/aes_2024_25.pdf",
            source_page_url="https://example.org/",
            format="PDF",
        ),
    ]
    summary = PublicationMatchingService.match_and_rank(
        candidates=cands,
        expected_publication_title="Annual Economic Survey",
        table_name="Economic Growth",
        organization="Example Ministry",
    )
    assert summary.selected_candidate is not None
    assert summary.selected_candidate.id == "3"
    assert len(summary.matched_candidates) == 2
    assert any("Tender" in r for r in summary.rejected_reasons)


def test_orchestrator_separates_configured_mode_from_actual_method():
    def fake_send(method, url, **kwargs):
        if url.endswith("direct.pdf"):
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client):
        orch = AcquisitionOrchestrator.get_instance()
        res = orch.acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://unknown-portal.org/direct.pdf",
                organization="Unknown Org",
                table_name="Test Table",
                expected_publication_title="Direct Report",
                configured_mode="AUTO",
                resolve_dns=False,
            )
        )

    assert res.success is True
    assert res.configured_mode == "AUTO"
    assert res.actual_acquisition_method == "DIRECT_DOWNLOAD"
    assert res.sha256 == hashlib.sha256(VALID_PDF_BYTES).hexdigest()


def test_orchestrator_tls_failure_triggers_browser_fallback_success():
    expected_sha = hashlib.sha256(VALID_PDF_BYTES).hexdigest()
    browser_ok = {
        "success": True,
        "status": "INTERACTIVE_BROWSER_SUCCESS",
        "selected_candidate": {
            "id": "b1",
            "title": "Unknown Portal Report 2025",
            "document_url": "https://unknown-portal.org/report_2025.pdf",
            "source_page_url": "https://unknown-portal.org/",
            "format": "PDF",
            "file_size": len(VALID_PDF_BYTES),
            "sha256": expected_sha,
            "validation_status": "VALID",
            "discovery_method": "INTERACTIVE_BROWSER",
            "acquisition_method": "INTERACTIVE_BROWSER",
        },
        "candidates": [],
        "raw_content": VALID_PDF_BYTES,
        "sha256": expected_sha,
        "reporting_period": "2025",
        "diagnostics": [],
    }
    with patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", side_effect=SSLCertificateVerificationFailure("unable to get local issuer certificate")), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=browser_ok), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)):
        res = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://unknown-portal.org/",
                organization="Unknown Org",
                table_name="Unknown Table",
                expected_publication_title="Unknown Portal Report",
                configured_mode="AUTO",
                resolve_dns=False,
            )
        )

    assert res.success is True
    assert res.configured_mode == "AUTO"
    assert res.actual_acquisition_method == "BROWSER"
    assert res.sha256 == expected_sha


def test_source_access_manager_universal_fallback_for_non_auto_tables():
    """Tables configured as HTML/PDF/EXCEL/CSV must automatically fall back to AutoScraper when primary scraper fails."""
    src = Source(id=1, source_name="Legacy Org", source_url="https://legacy.gov.in/", publication_type=PublicationType.HTML)
    tbl = HBSTable(
        id=999,
        table_number="999",
        table_name="Legacy Table",
        organization="Legacy Org",
        website_url="https://legacy.gov.in/",
        publication_target="Legacy Report",
        publication_type=PublicationType.HTML,
        access_method=AccessMethod.HTML,
        source_id=1,
    )

    mock_html_scraper = MagicMock()
    mock_html_scraper.fetch.return_value = b""
    mock_html_scraper.extract_metadata.return_value = MagicMock(remarks="HTML parsing failed")
    mock_html_scraper.validate.return_value = False

    mock_auto_scraper = MagicMock()
    mock_auto_scraper.fetch.return_value = VALID_PDF_BYTES
    mock_auto_meta = MagicMock(
        file_hash=hashlib.sha256(VALID_PDF_BYTES).hexdigest(),
        publication_title="Legacy Report 2025",
        remarks=None,
    )
    mock_auto_scraper.extract_metadata.return_value = mock_auto_meta
    mock_auto_scraper.validate.return_value = True
    mock_auto_scraper.successful_acquisition_method = "UNIVERSAL_DISCOVERY"

    mock_factory = MagicMock()
    mock_factory.get_scraper.side_effect = [mock_html_scraper, mock_auto_scraper]

    mgr = SourceAccessManager(scraper_factory=mock_factory)
    access_res = mgr.access_source(src, hbs_table=tbl, endpoint_url="https://legacy.gov.in/")

    assert access_res.raw_content == VALID_PDF_BYTES
    assert access_res.metadata.file_hash == hashlib.sha256(VALID_PDF_BYTES).hexdigest()
    assert mock_factory.get_scraper.call_count == 2


def test_end_to_end_new_table_onboarding_to_persisted_baseline():
    """Complete E2E: unknown URL -> discovery -> validation -> SHA-256 -> persisted DB baseline -> fresh session."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)

    html = b"<html><body><a href='https://new-agency.org/stats_2025.pdf'>National Energy Stats 2025</a></body></html>"

    def fake_send(method, url, **kwargs):
        if url == "https://new-agency.org/publications":
            return _mock_resp(200, html, url=url)
        if url == "https://new-agency.org/stats_2025.pdf":
            return _mock_resp(200, VALID_PDF_BYTES, headers={"Content-Type": "application/pdf"}, url=url)
        return _mock_resp(404, b"", url=url)

    mock_client = MagicMock()
    mock_client.send_request.side_effect = fake_send

    with patch("scrapers.universal_discovery.validate_safe_url", return_value=(True, None)), \
         patch("services.onboarding_service.validate_safe_url", return_value=(True, None)), \
         patch("scrapers.universal_discovery.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.http_client.ProductionHTTPClient", return_value=mock_client), \
         patch("scrapers.adapters.get_discovery_adapter", return_value=None):
        acq = AcquisitionOrchestrator.get_instance().acquire_for_onboarding(
            AcquisitionRequest(
                source_url="https://new-agency.org/publications",
                organization="New Energy Agency",
                table_number="901",
                table_name="Renewable Capacity",
                expected_publication_title="National Energy Stats",
                configured_mode="AUTO",
                resolve_dns=False,
            )
        )

    assert acq.success is True
    assert acq.sha256 == hashlib.sha256(VALID_PDF_BYTES).hexdigest()

    # Persist baseline in session 1
    with SessionLocal() as s1:
        src = Source(
            source_name="New Energy Agency",
            source_url="https://new-agency.org/publications",
            organization="New Energy Agency",
            publication_name="National Energy Stats",
            frequency=UpdateFrequency.ANNUAL,
        )
        s1.add(src)
        s1.flush()
        tbl = HBSTable(
            table_number="901",
            table_name="Renewable Capacity",
            organization="New Energy Agency",
            website_url="https://new-agency.org/publications",
            monitoring_endpoint_url=acq.document_url,
            publication_target="National Energy Stats",
            publication_title=acq.matched_publication,
            current_hash=acq.sha256,
            publication_type=PublicationType.AUTO,
            access_method=AccessMethod.AUTO,
            source_id=src.id,
        )
        s1.add(tbl)
        s1.flush()
        snap = PublicationSnapshot(
            hbs_table_id=tbl.id,
            sha256=acq.sha256,
            document_url=acq.document_url,
            document_type="PDF",
            publication_label=acq.matched_publication,
            publication_period=acq.reporting_period or "2025",
            acquisition_method=acq.actual_acquisition_method,
            is_current=True,
        )
        s1.add(snap)
        s1.commit()

    # Verify in fresh session 2
    with SessionLocal() as s2:
        persisted = s2.query(HBSTable).filter(HBSTable.table_number == "901").first()
        assert persisted is not None
        assert persisted.current_hash == hashlib.sha256(VALID_PDF_BYTES).hexdigest()
        persisted_snap = s2.query(PublicationSnapshot).filter(PublicationSnapshot.hbs_table_id == persisted.id).first()
        assert persisted_snap is not None
        assert persisted_snap.sha256 == persisted.current_hash
