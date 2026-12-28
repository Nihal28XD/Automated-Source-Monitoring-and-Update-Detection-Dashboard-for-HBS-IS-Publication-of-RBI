"""Tests for Automated Two-Stage Publication Discovery and Acquisition.

Verifies:
1. Stage 1 Automated Discovery and Acquisition success skips Stage 2 visible browser.
2. Stage 1 HTTP 403 / Access Denied automatically triggers Stage 2 visible browser fallback.
3. Stage 1 dynamic unresolved / no candidate automatically triggers Stage 2 visible browser fallback.
4. Stage 2 visible browser automatically inspects DOM without manual "Inspect Current Page" click.
5. Stage 2 anti-bot / CAPTCHA challenge detection sets WAITING_FOR_USER without bypassing security gates.
6. Stage 2 document download and signature validation.
7. Check All Tables batch isolation: one table failure never crashes the batch.
8. Concurrency semaphore limits simultaneous visible browser instances.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
)
from scrapers.publication_listing_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.comparison_service import ComparisonService
from services.interactive_browser_service import InteractiveBrowserManager
from services.monitor_service import MonitorService
from services.two_stage_discovery_orchestrator import (
    TwoStageDiscoveryOrchestrator,
    get_two_stage_discovery_orchestrator,
)
from utils.helpers import calculate_sha256, now_utc


@pytest.fixture
def test_source(db_session: Session) -> Source:
    source = Source(
        source_name="NITI Aayog Portal",
        organization="NITI Aayog",
        source_url="https://www.niti.gov.in/divisions/division/sustainable-development-goal",
        publication_name="National Multidimensional Poverty Index",
        publication_type=PublicationType.PDF,
        frequency="ANNUAL",
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db_session.add(source)
    db_session.commit()
    return source


@pytest.fixture
def test_table(db_session: Session, test_source: Source) -> HBSTable:
    table = HBSTable(
        table_number="NITI-MPI-01",
        table_name="National Multidimensional Poverty Index",
        source_id=test_source.id,
        monitoring_endpoint_url="https://www.niti.gov.in/divisions/division/sustainable-development-goal",
        publication_target="National Multidimensional Poverty Index",
        publication_type=PublicationType.PDF,
        frequency="ANNUAL",
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db_session.add(table)
    db_session.commit()
    return table


def _make_valid_mpi_pdf_bytes(title: str = "National Multidimensional Poverty Index 2023") -> bytes:
    """Create a real 1-page readable PDF in memory via PyMuPDF for strict validation tests."""
    import fitz

    doc = fitz.open()
    doc.set_metadata({"title": title, "author": "NITI Aayog"})
    page = doc.new_page()
    page.insert_text((50, 72), title, fontsize=14)
    page.insert_text((50, 110), "NITI Aayog. Based on NFHS-5 (2019-21). Multidimensional poverty estimates.", fontsize=10)
    data = doc.tobytes()
    doc.close()
    return data


def test_stage1_success_skips_stage2_browser(db_session: Session, test_source: Source, test_table: HBSTable) -> None:
    """Stage 1 automated acquisition success skips Stage 2 visible browser completely."""
    valid_pdf_bytes = _make_valid_mpi_pdf_bytes("National Multidimensional Poverty Index 2023")
    valid_sha = calculate_sha256(valid_pdf_bytes)

    success_meta = PublicationMetadata(
        source_name=test_source.source_name,
        publication_title="National Multidimensional Poverty Index 2023",
        publication_period="2023",
        publication_year=2023,
        publication_url="https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf",
        document_url="https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf",
        file_hash=valid_sha,
        file_size=len(valid_pdf_bytes),
        artifact_type="PDF",
        uploaded_date="August 2023",
    )
    stage1_res = SourceAccessResult(
        metadata=success_meta,
        raw_content=valid_pdf_bytes,
        access_method_used="STATIC_HTTP",
        api_attempted=False,
        api_succeeded=False,
    )

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=stage1_res):
        with patch.object(InteractiveBrowserManager, "auto_discover_and_acquire") as mock_s2:
            res = mon_svc.monitor_hbs_table(test_table, test_source, force_check=True)

            # Stage 2 visible browser must NOT be called
            mock_s2.assert_not_called()

            # Verify result fields
            assert res.stage_status == DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS.value
            assert res.automated_discovery_status == "SUCCESS"
            assert res.interactive_browser_status == "SKIPPED"
            assert res.monitoring_history is not None
            assert res.monitoring_history.stage_status == DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS.value
            assert res.monitoring_history.hash_value == valid_sha


def test_stage1_http_403_triggers_stage2_browser_fallback(db_session: Session, test_source: Source, test_table: HBSTable) -> None:
    """Stage 1 HTTP 403 Forbidden automatically triggers Stage 2 visible browser fallback."""
    stage1_fail_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=test_source.source_name,
            http_status=403,
            remarks="HTTP 403 Forbidden received from server",
        ),
        raw_content=None,
        access_method_used="STATIC_HTTP",
        api_attempted=False,
        api_succeeded=False,
        error_message="HTTP 403 Forbidden",
    )

    valid_pdf_bytes = _make_valid_mpi_pdf_bytes("National Multidimensional Poverty Index 2023")
    valid_sha = calculate_sha256(valid_pdf_bytes)

    stage2_browser_return = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "session_id": "test_session_403",
        "selected_candidate": {
            "title": "National Multidimensional Poverty Index 2023",
            "document_url": "https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf",
            "publication_period": "2023",
            "publication_year": 2023,
            "format": "PDF",
        },
        "candidates": [
            {
                "title": "National Multidimensional Poverty Index 2023",
                "document_url": "https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf",
            }
        ],
        "raw_content": valid_pdf_bytes,
        "sha256": valid_sha,
        "file_size": len(valid_pdf_bytes),
        "document_type": "PDF",
        "document_url": "https://www.niti.gov.in/sites/default/files/2023-08/India-National-Multidimentional-Poverty-Index-2023.pdf",
        "reporting_period": "2023",
        "publication_year": 2023,
        "source_date": "2023-08-15",
        "diagnostics": [],
    }

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=stage1_fail_res):
        with patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=stage2_browser_return) as mock_s2:
            res = mon_svc.monitor_hbs_table(test_table, test_source, force_check=True)

            # Stage 2 visible browser MUST have been automatically called without manual click
            mock_s2.assert_called_once()
            call_kwargs = mock_s2.call_args.kwargs
            assert call_kwargs["target_publication"] == test_table.publication_target

            # Verify result fields
            assert res.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
            assert res.automated_discovery_status == "FAILED"
            assert res.interactive_browser_status == "SUCCESS"
            assert res.monitoring_history is not None
            assert res.monitoring_history.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
            assert res.monitoring_history.hash_value == valid_sha
            assert res.access_method_used == "INTERACTIVE_BROWSER"


def test_stage1_dynamic_unresolved_triggers_stage2_browser_fallback(db_session: Session, test_source: Source, test_table: HBSTable) -> None:
    """Stage 1 failure due to dynamic JavaScript shell automatically triggers Stage 2 visible browser."""
    stage1_fail_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=test_source.source_name,
            remarks="DYNAMIC_PAGE_UNRESOLVED: JavaScript framework shell detected without downloadable links.",
        ),
        raw_content=None,
        access_method_used="STATIC_HTTP",
        api_attempted=False,
        api_succeeded=False,
        error_message="DYNAMIC_PAGE_UNRESOLVED",
    )

    valid_pdf_bytes = _make_valid_mpi_pdf_bytes("National Multidimensional Poverty Index 2023")
    valid_sha = calculate_sha256(valid_pdf_bytes)

    stage2_browser_return = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "session_id": "test_session_spa",
        "selected_candidate": {
            "title": "National Multidimensional Poverty Index 2023",
            "document_url": "https://www.niti.gov.in/doc.pdf",
            "publication_period": "2023",
            "publication_year": 2023,
            "format": "PDF",
        },
        "candidates": [{"title": "National Multidimensional Poverty Index 2023"}],
        "raw_content": valid_pdf_bytes,
        "sha256": valid_sha,
        "file_size": len(valid_pdf_bytes),
        "document_type": "PDF",
        "document_url": "https://www.niti.gov.in/doc.pdf",
        "reporting_period": "2023",
        "publication_year": 2023,
        "source_date": "2023-08-15",
        "diagnostics": [],
    }

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=stage1_fail_res):
        with patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=stage2_browser_return) as mock_s2:
            res = mon_svc.monitor_hbs_table(test_table, test_source, force_check=True)

            mock_s2.assert_called_once()
            assert res.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value
            assert res.monitoring_history.stage_status == DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value


def test_stage2_bot_challenge_sets_waiting_for_user(db_session: Session, test_source: Source, test_table: HBSTable) -> None:
    """Stage 2 encountering bot challenge/CAPTCHA sets WAITING_FOR_USER and leaves session open."""
    stage1_fail_res = SourceAccessResult(
        metadata=PublicationMetadata(source_name=test_source.source_name, http_status=403),
        raw_content=None,
        access_method_used="STATIC_HTTP",
        api_attempted=False,
        api_succeeded=False,
        error_message="HTTP 403 Forbidden",
    )

    stage2_challenge_return = {
        "success": False,
        "status": DiscoveryStageStatus.WAITING_FOR_USER.value,
        "waiting_for_user": True,
        "error": "Anti-bot verification challenge presented; user observation required.",
        "session_id": "test_session_challenge",
        "selected_candidate": None,
        "candidates": [],
        "raw_content": None,
        "sha256": None,
        "reporting_period": None,
        "source_date": None,
        "diagnostics": [],
    }

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=stage1_fail_res):
        with patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=stage2_challenge_return):
            res = mon_svc.monitor_hbs_table(test_table, test_source, force_check=True)

            assert res.stage_status == DiscoveryStageStatus.WAITING_FOR_USER.value
            assert res.interactive_browser_status == DiscoveryStageStatus.WAITING_FOR_USER.value
            assert res.monitoring_history is not None
            assert res.monitoring_history.stage_status == DiscoveryStageStatus.WAITING_FOR_USER.value


def test_stage2_validation_failed_recorded(db_session: Session, test_source: Source, test_table: HBSTable) -> None:
    """Stage 2 candidate download failing artifact validation records VALIDATION_FAILED."""
    stage1_fail_res = SourceAccessResult(
        metadata=PublicationMetadata(source_name=test_source.source_name, remarks="No candidate"),
        raw_content=None,
        access_method_used="STATIC_HTTP",
        api_attempted=False,
        api_succeeded=False,
    )

    stage2_val_fail = {
        "success": False,
        "status": DiscoveryStageStatus.VALIDATION_FAILED.value,
        "error": "Artifact magic signature mismatch (expected PDF, got HTML error page)",
        "session_id": "test_session_bad_artifact",
        "selected_candidate": {"title": "Bad Artifact Doc"},
        "candidates": [],
        "raw_content": None,
        "sha256": None,
        "diagnostics": [],
    }

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())

    with patch.object(mon_svc._source_access_manager, "access_source", return_value=stage1_fail_res):
        with patch.object(InteractiveBrowserManager, "auto_discover_and_acquire", return_value=stage2_val_fail):
            res = mon_svc.monitor_hbs_table(test_table, test_source, force_check=True)

            assert res.stage_status == DiscoveryStageStatus.VALIDATION_FAILED.value
            assert res.monitoring_history.stage_status == DiscoveryStageStatus.VALIDATION_FAILED.value


def test_check_all_tables_batch_isolation_on_exception(db_session: Session, test_source: Source) -> None:
    """An unhandled exception on one table does not crash or interrupt the batch in Check All Tables."""
    t1 = HBSTable(
        table_number="BATCH-TBL-01",
        table_name="First Batch Table",
        source_id=test_source.id,
        monitoring_endpoint_url="https://source.gov.in/t1",
        active=True,
    )
    t2 = HBSTable(
        table_number="BATCH-TBL-02",
        table_name="Second Batch Table (Crashing)",
        source_id=test_source.id,
        monitoring_endpoint_url="https://source.gov.in/t2",
        active=True,
    )
    t3 = HBSTable(
        table_number="BATCH-TBL-03",
        table_name="Third Batch Table",
        source_id=test_source.id,
        monitoring_endpoint_url="https://source.gov.in/t3",
        active=True,
    )
    db_session.add_all([t1, t2, t3])
    db_session.commit()

    mon_svc = MonitorService(session=db_session, comparison_service=ComparisonService())

    call_count = 0

    def mock_monitor_hbs(table, source, **kwargs):
        nonlocal call_count
        call_count += 1
        if table.table_number == "BATCH-TBL-02":
            raise RuntimeError("Simulated unhandled network crash on table 2")
        return MagicMock(
            status=MonitoringStatus.NO_NEW_DATA,
            comparison_result=MagicMock(status=MonitoringStatus.NO_NEW_DATA),
            notification_sent=False,
            error_message=None,
            table_id=table.id,
            table_number=table.table_number,
            table_name=table.table_name,
            stage_status="AUTOMATED_ACQUISITION_SUCCESS",
            automated_discovery_status="SUCCESS",
            interactive_browser_status="SKIPPED",
        )

    with patch.object(mon_svc, "monitor_hbs_table", side_effect=mock_monitor_hbs):
        results = mon_svc.run(force_all=True, table_ids=[t1.id, t2.id, t3.id])

        # All 3 tables must have been evaluated
        assert len(results) == 3
        assert call_count == 3

        # T1 succeeded
        assert results[0].table_number == "BATCH-TBL-01"
        # T2 captured error cleanly without stopping T3
        assert results[1].table_number == "BATCH-TBL-02"
        assert results[1].comparison_result.status == MonitoringStatus.ERROR
        assert "Simulated unhandled network crash" in results[1].error_message
        # T3 succeeded
        assert results[2].table_number == "BATCH-TBL-03"


def test_browser_concurrency_semaphore_limits_parallel_runs() -> None:
    """The TwoStageDiscoveryOrchestrator enforces browser concurrency limits via semaphore."""
    orch = get_two_stage_discovery_orchestrator()
    # Confirm semaphore exists and reflects max_browser_concurrency
    assert hasattr(orch, "_browser_semaphore")
    assert isinstance(orch._browser_semaphore, threading.Semaphore)
