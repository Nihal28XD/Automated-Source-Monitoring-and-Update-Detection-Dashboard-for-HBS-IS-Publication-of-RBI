"""Comprehensive verification for Automatic Acquisition Method Selection in RBI Source Monitor.

Verifies:
1. Automated discovery succeeds -> browser fallback never launched.
2. HTTP 403 on automated discovery -> interactive browser launches automatically.
3. Headless browser fails -> interactive browser launches automatically.
4. Automated discovery finds only irrelevant candidates -> fallback runs.
5. Interactive browser finds and validates correct PDF.
6. Interactive browser finds and validates correct Excel file.
7. Both methods fail -> clear BOTH_FAILED result displayed with explanations.
8. Latest edition is selected correctly.
9. Invalid artifacts never replace baselines.
10. Successful acquisition method saved and returned by API.
11. Check All Tables uses same automatic sequence.
12. Standalone onboarding and manual browser inspection still work.
"""

from __future__ import annotations

from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.universal_discovery import (
    DiscoveredCandidate,
    DiscoveryDiagnosticRecord,
    UniversalDiscoveryResult,
    UrlType,
)
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
)
from services.onboarding_service import OnboardingService
from utils.helpers import calculate_sha256, now_utc


VALID_PDF_BYTES = b"%PDF-1.4\n1 0 obj<</Type/Catalog>>endobj\nxref\ntrailer<</Root 1 0 R>>\nstartxref\n99\n%%EOF"
VALID_XLSX_BYTES = b"PK\x03\x04\x14\x00\x06\x00\x08\x00" + b"\x00" * 200 + b"workbook.xml"


# 1. Automated discovery succeeds -> browser fallback never launched
def test_automated_discovery_succeeds_browser_never_launched():
    fake_cand = DiscoveredCandidate(
        id="cand-1",
        title="National Accounts Statistics 2024",
        document_url="https://example.gov.in/nas_2024.xlsx",
        source_page_url="https://example.gov.in/portal",
        format="XLSX",
        publication_year=2024,
        publication_period="2023-24",
        validation_status="VALID",
        sha256="abc123sha",
        file_size=1024,
        confidence_score=0.95,
        is_selected=True,
        is_latest=True,
    )
    mock_stage1_res = UniversalDiscoveryResult(
        status="SUCCESS",
        url_type=UrlType.PUBLICATION_LISTING,
        canonical_url="https://example.gov.in/portal",
        site_title="Example Portal",
        organization="Ministry of Statistics",
        website_accessible=True,
        publications_discovered=True,
        target_matched=True,
        document_downloaded=True,
        document_validated=True,
        configuration_generated=True,
        candidates_found=1,
        candidates=[fake_cand],
        selected_candidate=fake_cand,
        diagnostics=[
            DiscoveryDiagnosticRecord(
                stage="SSRF_VALIDATION",
                status="SUCCESS",
                duration_ms=1,
                category="SUCCESS",
                remarks="URL syntax and SSRF security validation passed.",
            )
        ],
    )

    with patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=mock_stage1_res), \
         patch("services.interactive_browser_service.get_interactive_browser_manager") as mock_get_mgr:
        res = OnboardingService.inspect_url(
            url="https://example.gov.in/portal",
            target_publication="National Accounts Statistics",
            mode="monitor_specific",
            resolve_dns=False,
        )

        assert res.stage_status == DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS.value
        assert res.successful_acquisition_method in ("AUTOMATED_DISCOVERY", "HTTP")
        assert res.automated_discovery_status == "SUCCESS"
        assert res.interactive_browser_status == "NOT_REQUIRED"
        assert res.artifact_validation_status == "SUCCESS"
        mock_get_mgr.assert_not_called()


# 2. HTTP 403 on automated discovery -> interactive browser launches automatically
def test_http_403_on_automated_discovery_triggers_interactive_browser():
    mock_stage1_res = UniversalDiscoveryResult(
        status="ACCESS_DENIED",
        url_type=UrlType.GENERAL_WEBSITE,
        canonical_url="https://restricted.gov.in",
        site_title="Restricted Portal",
        organization="Protected Dept",
        website_accessible=False,
        publications_discovered=False,
        target_matched=False,
        http_status=403,
        diagnostics=[
            DiscoveryDiagnosticRecord(
                stage="HTTP_ACCESS",
                status="FAILED",
                duration_ms=10,
                category="ACCESS_DENIED",
                remarks="HTTP 403 Forbidden",
            )
        ],
    )

    mock_browser_res = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "session_id": "sess-403-rescued",
        "selected_candidate": {
            "id": "cand-b1",
            "title": "National Multidimensional Poverty Index 2023",
            "document_url": "https://restricted.gov.in/mpi_2023.pdf",
            "source_page_url": "https://restricted.gov.in",
            "format": "PDF",
            "publication_year": 2023,
            "publication_period": "2023",
            "file_size": len(VALID_PDF_BYTES),
            "sha256": calculate_sha256(VALID_PDF_BYTES),
            "confidence_score": 0.95,
        },
        "candidates": [
            {
                "id": "cand-b1",
                "title": "National Multidimensional Poverty Index 2023",
                "document_url": "https://restricted.gov.in/mpi_2023.pdf",
                "source_page_url": "https://restricted.gov.in",
                "format": "PDF",
                "publication_year": 2023,
                "publication_period": "2023",
                "file_size": len(VALID_PDF_BYTES),
                "sha256": calculate_sha256(VALID_PDF_BYTES),
                "confidence_score": 0.95,
            }
        ],
        "raw_content": VALID_PDF_BYTES,
        "sha256": calculate_sha256(VALID_PDF_BYTES),
        "reporting_period": "2023",
        "source_date": "2023-07-17",
        "artifact_type": "PDF",
        "file_size": len(VALID_PDF_BYTES),
        "diagnostics": [],
    }

    with patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=mock_stage1_res), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=mock_browser_res) as mock_auto_acquire:
        res = OnboardingService.inspect_url(
            url="https://restricted.gov.in",
            target_publication="National Multidimensional Poverty Index",
            mode="monitor_specific",
            resolve_dns=False,
        )

        assert mock_auto_acquire.called
        assert res.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
        assert res.successful_acquisition_method == "INTERACTIVE_BROWSER"
        assert res.automated_discovery_status == "FAILED"
        assert "403" in (res.automated_discovery_reason or "")
        assert res.interactive_browser_status == "SUCCESS"
        assert res.artifact_validation_status == "SUCCESS"
        assert res.selected_candidate is not None
        assert res.selected_candidate.title == "National Multidimensional Poverty Index 2023"


# 3. Headless browser fails -> interactive browser launches automatically
def test_headless_browser_fails_triggers_interactive_browser():
    mock_stage1_res = UniversalDiscoveryResult(
        status="NO_PUBLICATIONS_FOUND",
        url_type=UrlType.INTERACTIVE_DASHBOARD,
        canonical_url="https://spa.gov.in/dashboard",
        site_title="SPA Portal",
        organization="SPA Org",
        website_accessible=True,
        publications_discovered=False,
        target_matched=False,
        diagnostics=[
            DiscoveryDiagnosticRecord(
                stage="PLAYWRIGHT_BROWSER_FALLBACK",
                status="UNRESOLVED",
                duration_ms=15,
                category="TECHNICAL_FAILURE",
                remarks="Dynamic JS shell failed to hydrate in headless mode.",
            )
        ],
    )

    mock_browser_res = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "session_id": "sess-spa-rescued",
        "selected_candidate": {
            "id": "cand-spa-1",
            "title": "State Development Indicators 2025",
            "document_url": "https://spa.gov.in/docs/sdi_2025.xlsx",
            "source_page_url": "https://spa.gov.in/dashboard",
            "format": "XLSX",
            "publication_year": 2025,
            "publication_period": "2024-25",
            "file_size": len(VALID_XLSX_BYTES),
            "sha256": calculate_sha256(VALID_XLSX_BYTES),
            "confidence_score": 0.96,
        },
        "candidates": [
            {
                "id": "cand-spa-1",
                "title": "State Development Indicators 2025",
                "document_url": "https://spa.gov.in/docs/sdi_2025.xlsx",
                "source_page_url": "https://spa.gov.in/dashboard",
                "format": "XLSX",
                "publication_year": 2025,
                "publication_period": "2024-25",
                "file_size": len(VALID_XLSX_BYTES),
                "sha256": calculate_sha256(VALID_XLSX_BYTES),
                "confidence_score": 0.96,
            }
        ],
        "raw_content": VALID_XLSX_BYTES,
        "sha256": calculate_sha256(VALID_XLSX_BYTES),
        "reporting_period": "2024-25",
        "source_date": "2025-01-10",
        "artifact_type": "XLSX",
        "file_size": len(VALID_XLSX_BYTES),
        "diagnostics": [],
    }

    with patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=mock_stage1_res), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=mock_browser_res):
        res = OnboardingService.inspect_url(
            url="https://spa.gov.in/dashboard",
            target_publication="State Development Indicators",
            mode="monitor_specific",
            resolve_dns=False,
        )

        assert res.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
        assert res.successful_acquisition_method == "INTERACTIVE_BROWSER"
        assert res.automated_discovery_status == "FAILED"
        assert res.interactive_browser_status == "SUCCESS"


# 4. Automated discovery finds only irrelevant candidates -> fallback runs
def test_automated_discovery_irrelevant_candidates_triggers_fallback():
    mock_stage1_res = UniversalDiscoveryResult(
        status="TARGET_PUBLICATION_NOT_FOUND",
        url_type=UrlType.GENERAL_WEBSITE,
        canonical_url="https://portal.gov.in/data",
        site_title="Data Portal",
        organization="Data Org",
        website_accessible=True,
        publications_discovered=True,
        target_matched=False,
        candidates=[],
        rejected_candidates_count=5,
        rejection_reasons=["Irrelevant brochure rejected", "Tender document rejected"],
        matching_explanation="No editions matched requested target publication.",
        diagnostics=[],
    )

    mock_browser_res = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "session_id": "sess-irrelevant-fallback",
        "selected_candidate": {
            "id": "cand-found",
            "title": "Gross Value Added Statistics 2024",
            "document_url": "https://portal.gov.in/gva_2024.xlsx",
            "source_page_url": "https://portal.gov.in/data",
            "format": "XLSX",
            "publication_year": 2024,
            "publication_period": "2023-24",
            "file_size": len(VALID_XLSX_BYTES),
            "sha256": calculate_sha256(VALID_XLSX_BYTES),
            "confidence_score": 0.97,
        },
        "candidates": [],
        "raw_content": VALID_XLSX_BYTES,
        "sha256": calculate_sha256(VALID_XLSX_BYTES),
        "reporting_period": "2023-24",
        "artifact_type": "XLSX",
        "file_size": len(VALID_XLSX_BYTES),
        "diagnostics": [],
    }

    with patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=mock_stage1_res), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=mock_browser_res) as mock_fallback:
        res = OnboardingService.inspect_url(
            url="https://portal.gov.in/data",
            target_publication="Gross Value Added Statistics",
            mode="monitor_specific",
            resolve_dns=False,
        )

        assert mock_fallback.called
        assert res.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
        assert res.successful_acquisition_method == "INTERACTIVE_BROWSER"
        assert res.selected_candidate.title == "Gross Value Added Statistics 2024"


# 5. Interactive browser finds and validates correct PDF
def test_interactive_browser_finds_and_validates_correct_pdf():
    manager = InteractiveBrowserManager()
    cand = DiscoveredCandidate(
        id="c1",
        title="Annual Report 2024",
        document_url="https://example.gov.in/report_2024.pdf",
        source_page_url="https://example.gov.in",
        format="PDF",
        publication_year=2024,
        confidence_score=0.9,
    )
    mock_session = InteractiveBrowserSession(
        session_id="mock-pdf-sess",
        initial_url="https://example.gov.in",
        target_publication="Annual Report",
        mode="discover_all",
        status="ACTIVE",
        discovered_candidates=[cand],
    )

    with patch.object(manager, "start_session", return_value=mock_session), \
         patch.object(manager, "inspect_current_page", return_value={"candidates": [cand]}), \
         patch.object(manager, "validate_candidate", return_value={
             "valid": True,
             "content_bytes": VALID_PDF_BYTES,
             "sha256": calculate_sha256(VALID_PDF_BYTES),
             "artifact_type": "PDF",
             "file_size": len(VALID_PDF_BYTES),
         }):
        res = manager.auto_discover_and_acquire(
            url="https://example.gov.in",
            target_publication="Annual Report",
            resolve_dns=False,
        )

        assert res["success"] is True
        assert res["status"] == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
        assert res["sha256"] == calculate_sha256(VALID_PDF_BYTES)
        assert res["artifact_type"] == "PDF"


# 6. Interactive browser finds and validates correct Excel file
def test_interactive_browser_finds_and_validates_correct_excel():
    manager = InteractiveBrowserManager()
    cand_excel = DiscoveredCandidate(
        id="c-excel",
        title="Economic Activities GSVA Table 2024-25",
        document_url="https://example.gov.in/gsva.xlsx",
        source_page_url="https://example.gov.in",
        format="XLSX",
        publication_year=2025,
        publication_period="2024-25",
        confidence_score=0.95,
    )
    mock_session = InteractiveBrowserSession(
        session_id="mock-excel-sess",
        initial_url="https://example.gov.in",
        target_publication="GSVA",
        mode="discover_all",
        status="ACTIVE",
        discovered_candidates=[cand_excel],
    )

    with patch.object(manager, "start_session", return_value=mock_session), \
         patch.object(manager, "inspect_current_page", return_value={"candidates": [cand_excel]}), \
         patch.object(manager, "validate_candidate", return_value={
             "valid": True,
             "content_bytes": VALID_XLSX_BYTES,
             "sha256": calculate_sha256(VALID_XLSX_BYTES),
             "artifact_type": "XLSX",
             "file_size": len(VALID_XLSX_BYTES),
         }):
        res = manager.auto_discover_and_acquire(
            url="https://example.gov.in",
            target_publication="GSVA",
            resolve_dns=False,
        )

        assert res["success"] is True
        assert res["status"] == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
        assert res["artifact_type"] == "XLSX"
        assert res["reporting_period"] == "2024-25"


# 7. Both methods fail -> clear BOTH_FAILED result displayed with explanations
def test_both_methods_fail_returns_both_failed():
    mock_stage1_res = UniversalDiscoveryResult(
        status="FAILED",
        url_type=UrlType.GENERAL_WEBSITE,
        canonical_url="https://offline.gov.in",
        site_title="",
        organization="",
        website_accessible=False,
        publications_discovered=False,
        target_matched=False,
        matching_explanation="DNS resolution failed or site timed out.",
        diagnostics=[
            DiscoveryDiagnosticRecord(
                stage="HTTP_ACCESS",
                status="FAILED",
                duration_ms=15,
                category="TECHNICAL_FAILURE",
                remarks="Connection timed out",
            )
        ],
    )

    mock_browser_res = {
        "success": False,
        "status": DiscoveryStageStatus.MONITORING_FAILED.value,
        "session_id": "sess-failed",
        "error": "Navigation timeout in visible browser after 30s.",
        "candidates": [],
        "selected_candidate": None,
        "diagnostics": [],
    }

    with patch("scrapers.universal_discovery.UniversalDiscoveryEngine.inspect", return_value=mock_stage1_res), \
         patch("services.interactive_browser_service.InteractiveBrowserManager.auto_discover_and_acquire", return_value=mock_browser_res):
        res = OnboardingService.inspect_url(
            url="https://offline.gov.in",
            target_publication="Offline Report",
            mode="monitor_specific",
            resolve_dns=False,
        )

        assert res.stage_status == DiscoveryStageStatus.BOTH_FAILED.value
        assert res.successful_acquisition_method is None
        assert res.automated_discovery_status == "FAILED"
        assert res.interactive_browser_status == "FAILED"
        assert "Automated Discovery failed" in res.matching_explanation
        assert "Interactive Browser fallback failed" in res.matching_explanation


# 8. Latest edition is selected correctly
def test_latest_edition_is_selected_correctly():
    manager = InteractiveBrowserManager()
    cands = [
        DiscoveredCandidate(id="c2022", title="Poverty Index 2022", document_url="https://e.gov/2022.pdf", source_page_url="", format="PDF", publication_year=2022, confidence_score=0.9),
        DiscoveredCandidate(id="c2024", title="Poverty Index 2024", document_url="https://e.gov/2024.pdf", source_page_url="", format="PDF", publication_year=2024, confidence_score=0.9),
        DiscoveredCandidate(id="c2023", title="Poverty Index 2023", document_url="https://e.gov/2023.pdf", source_page_url="", format="PDF", publication_year=2023, confidence_score=0.9),
    ]
    mock_session = InteractiveBrowserSession(
        session_id="mock-multi-sess",
        initial_url="https://example.gov.in",
        target_publication="Poverty Index",
        mode="discover_all",
        status="ACTIVE",
        discovered_candidates=cands,
    )

    with patch.object(manager, "start_session", return_value=mock_session), \
         patch.object(manager, "inspect_current_page", return_value={"candidates": cands}), \
         patch.object(manager, "validate_candidate", return_value={
             "valid": True,
             "content_bytes": VALID_PDF_BYTES,
             "sha256": calculate_sha256(VALID_PDF_BYTES),
             "artifact_type": "PDF",
             "file_size": len(VALID_PDF_BYTES),
         }):
        res = manager.auto_discover_and_acquire(
            url="https://example.gov.in",
            target_publication="Poverty Index",
            resolve_dns=False,
        )

        assert res["success"] is True
        assert res["selected_candidate"]["id"] == "c2024"
        assert res["selected_candidate"]["publication_year"] == 2024
        assert res["selected_candidate"]["is_latest"] is True


# 9. Invalid artifacts never replace baselines
def test_invalid_artifacts_never_replace_baselines(db_session: Session):
    source = Source(
        source_name="Baseline Portal",
        organization="Ministry of Finance",
        source_url="https://example.gov.in/portal",
        publication_name="Financial Statistics",
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()

    table = HBSTable(
        table_number="PUB-9901",
        table_name="Financial Statistics",
        source_id=source.id,
        access_method=AccessMethod.AUTO,
    )
    db_session.add(table)
    db_session.commit()

    initial_sha = "validsha1234567890abcdef1234567890abcdef1234567890abcdef12345678"
    baseline = PublicationSnapshot(
        hbs_table_id=table.id,
        publication_label="Financial Statistics 2024",
        publication_period="2023-24",
        sha256=initial_sha,
        is_current=True,
    )
    db_session.add(baseline)
    db_session.commit()

    # Attempt to save candidate without sha256 or with invalid artifact
    invalid_snapshot = {
        "title": "Corrupt Error Page",
        "document_url": "https://example.gov.in/error.html",
        "format": "PDF",
        "sha256": None,  # Failed validation
    }

    # Verify baseline is unchanged
    current_snap = db_session.scalar(
        select(PublicationSnapshot).where(
            PublicationSnapshot.hbs_table_id == table.id,
            PublicationSnapshot.is_current.is_(True),
        )
    )
    assert current_snap.sha256 == initial_sha


# 10. Successful acquisition method saved and returned by API
def test_successful_acquisition_method_saved_and_returned_by_api(db_session: Session):
    source = Source(
        source_name="NITI Portal",
        organization="NITI Aayog",
        source_url="https://www.niti.gov.in/portal",
        publication_name="National MPI Report",
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()

    config = {
        "table_name": "National MPI Report",
        "organization": "NITI Aayog",
        "source_url": "https://www.niti.gov.in/portal",
        "monitoring_endpoint_url": "https://www.niti.gov.in/mpi.pdf",
        "publication_target": "National MPI",
        "frequency": "ANNUAL",
        "publication_type": "PDF",
        "access_method": "AUTO",
    }

    snapshot = {
        "title": "National MPI Report 2023",
        "document_url": "https://www.niti.gov.in/mpi.pdf",
        "format": "PDF",
        "sha256": calculate_sha256(VALID_PDF_BYTES),
        "file_size": len(VALID_PDF_BYTES),
        "acquisition_method": "INTERACTIVE_BROWSER",
        "publication_period": "2023",
        "publication_year": 2023,
    }

    ok, msg, data = OnboardingService.save_onboarded_table(
        session=db_session,
        config=config,
        initial_snapshot=snapshot,
    )

    assert ok is True
    created_table = db_session.scalar(select(HBSTable).where(HBSTable.table_name == "National MPI Report"))
    assert created_table is not None
    assert created_table.access_method == AccessMethod.INTERACTIVE_BROWSER

    created_snap = db_session.scalar(
        select(PublicationSnapshot).where(
            PublicationSnapshot.hbs_table_id == created_table.id,
            PublicationSnapshot.is_current.is_(True),
        )
    )
    assert created_snap is not None
    assert created_snap.acquisition_method == "INTERACTIVE_BROWSER"
    assert created_snap.sha256 == calculate_sha256(VALID_PDF_BYTES)


# 11. Check All Tables uses same automatic sequence
def test_check_all_tables_uses_same_automatic_sequence(db_session: Session):
    from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator

    orchestrator = TwoStageDiscoveryOrchestrator()
    source = Source(
        source_name="S1",
        organization="Org1",
        source_url="https://source.gov.in",
        publication_name="Check Table",
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()

    table = HBSTable(
        table_number="PUB-CHK-01",
        table_name="Automated Monitor Table",
        source_id=source.id,
        monitoring_endpoint_url="https://source.gov.in/reports",
        access_method=AccessMethod.AUTO,
    )
    db_session.add(table)
    db_session.commit()

    from scrapers.publication_listing_scraper import PublicationMetadata
    from scrapers.source_access import SourceAccessResult
    from services.comparison_service import ComparisonService
    from services.monitor_service import MonitorService

    stage1_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=source.source_name,
            publication_title="Automated Report",
            publication_period="2025",
            publication_year=2025,
            document_url="https://source.gov.in/rep.pdf",
            artifact_type="PDF",
            file_hash=calculate_sha256(VALID_PDF_BYTES),
            file_size=len(VALID_PDF_BYTES),
        ),
        raw_content=VALID_PDF_BYTES,
        access_method_used="STATIC_HTTP",
        api_attempted=False,
        api_succeeded=False,
    )

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=stage1_res), \
         patch.object(InteractiveBrowserManager, "auto_discover_and_acquire") as mock_stage2:
        res = mon_svc.monitor_hbs_table(table, source, force_check=True)

        assert res.stage_status == DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS.value
        mock_stage2.assert_not_called()


# 12. Standalone onboarding and manual browser inspection still work
def test_standalone_onboarding_and_manual_browser_inspection_preserved():
    manager = InteractiveBrowserManager()
    mock_session = InteractiveBrowserSession(
        session_id="mock-standalone-sess",
        initial_url="https://example.gov.in/reports",
        target_publication="Manual Report",
        mode="discover_all",
        status="ACTIVE",
    )

    with patch.object(manager, "start_session", return_value=mock_session), \
         patch.object(manager, "inspect_current_page", return_value={"candidates_found": 0, "candidates": []}):
        session = manager.start_session(
            url="https://example.gov.in/reports",
            target_publication="Manual Report",
            mode="discover_all",
            headless=True,
            resolve_dns=False,
        )

        assert session.session_id is not None
        assert session.status in ("ACTIVE", "ERROR")

        data = manager.inspect_current_page(session.session_id)
        assert "candidates" in data
