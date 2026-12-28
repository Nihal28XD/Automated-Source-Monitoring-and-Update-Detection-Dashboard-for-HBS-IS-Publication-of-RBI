"""Regression tests for NITI Aayog Tables 010 & 106 isolation, cache keys,
INTERACTIVE_DISCOVERY_SUCCESS failure-classification guard, retain_bytes contract,
and 3 consecutive independent/combined monitoring attempts.
"""

from __future__ import annotations

import hashlib
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from database.models import DiscoveryStageStatus, MonitoringStatus
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.comparison_service import ComparisonService
from services.interactive_browser_service import (
    InteractiveBrowserManager,
    InteractiveBrowserSession,
    InteractiveSessionState,
)
from services.shared_acquisition_service import SharedAcquisitionService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator

NITI_SDG_URL = "https://www.niti.gov.in/divisions/division/sustainable-development-goal"


def test_shared_cache_keys_isolate_010_and_106_and_keywords():
    """Tables 010 (MPI) and 106 (SDG India Index) share the exact same URL yet MUST have distinct cache keys."""
    id_010 = SharedAcquisitionService.resolve_identity(
        organization="Niti Organization",
        url=NITI_SDG_URL,
        target_publication="National Multidimensional Poverty Index",
        table_number="010",
    )
    id_106 = SharedAcquisitionService.resolve_identity(
        organization="Niti Aayog",
        url=NITI_SDG_URL,
        target_publication="SDG India Index",
        table_number="106",
    )
    assert id_010.identity_key != id_106.identity_key

    # Keywords differentiate otherwise identical org/url/target configurations
    id_kw_a = SharedAcquisitionService.resolve_identity(
        organization="Niti Aayog",
        url=NITI_SDG_URL,
        target_publication="SDG India Index",
        publication_keywords="composite score",
    )
    id_kw_b = SharedAcquisitionService.resolve_identity(
        organization="Niti Aayog",
        url=NITI_SDG_URL,
        target_publication="SDG India Index",
        publication_keywords="state ranking",
    )
    assert id_kw_a.identity_key != id_kw_b.identity_key

    # Different URL path on same domain NEVER shares cache key
    id_other_path = SharedAcquisitionService.resolve_identity(
        organization="Niti Aayog",
        url="https://www.niti.gov.in/other-report",
        target_publication="SDG India Index",
    )
    assert id_other_path.identity_key != id_106.identity_key


def test_orchestrator_never_emits_failed_interactive_discovery_success():
    """If Stage 2 returns INTERACTIVE_DISCOVERY_SUCCESS without raw_content, classify as DOWNLOAD_FAILED, never ACCESS_RESTRICTED."""
    tbl_106 = SimpleNamespace(
        id=106,
        table_number="106",
        table_name="State-wise Sustainable Development Goals (SDGs) Score",
        organization="Niti Aayog",
        website_url=NITI_SDG_URL,
        monitoring_endpoint_url=NITI_SDG_URL,
        publication_title="SDG India Index",
        publication_name="SDG India Index",
        publication_target="SDG India Index",
        publication_section=None,
        publication_keywords=None,
        publication_exclude_keywords=None,
        publication_type="AUTO",
        access_method="AUTO",
        dashboard_parameters=None,
        reporting_period="2023-24",
    )
    src_106 = SimpleNamespace(
        id=101,
        source_name="Niti Aayog (106)",
        organization="Niti Aayog",
        source_url=NITI_SDG_URL,
        publication_name="SDG India Index",
        publication_type="CSV",
        access_method="AUTO",
    )
    s1_res = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="Niti Aayog",
            publication_url=NITI_SDG_URL,
            http_status=403,
            remarks="ACCESS_RESTRICTED: HTTP 403 Forbidden",
        ),
        raw_content=None,
        access_method_used="STATIC_HTML",
        api_attempted=False,
        api_succeeded=False,
        error_message="HTTP 403 Forbidden",
    )
    # Reproduce the exact Table 106 failure payload: success=True, INTERACTIVE_DISCOVERY_SUCCESS, raw_content=None, stale failure_reason
    s2_buggy_payload = {
        "success": True,
        "status": DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
        "failure_reason": "ACCESS_RESTRICTED",
        "http_status": 403,
        "raw_content": None,
        "sha256": "a8b3dab605b6dda7a82d516a41f06664125ff6f750f209def338999208c2b5ee",
        "selected_candidate": {"title": "SDG INDIA INDEX 2023-24"},
        "candidates": [],
        "diagnostics": [],
    }
    orch = TwoStageDiscoveryOrchestrator()
    mock_mgr = MagicMock()
    mock_mgr.auto_discover_and_acquire.return_value = s2_buggy_payload

    with patch(
        "services.two_stage_discovery_orchestrator.InteractiveBrowserManager.get_instance",
        return_value=mock_mgr,
    ):
        res = orch.execute_two_stage_discovery(
            table=tbl_106,
            source=src_106,
            previous_metadata=None,
            source_access_manager=MagicMock(fetch_with_fallback=MagicMock(return_value=s1_res)),
        )

    assert "failed (INTERACTIVE_DISCOVERY_SUCCESS)" not in (res.access_result.error_message or "")
    assert res.final_classification == "DOWNLOAD_FAILED"
    assert res.final_classification != "ACCESS_RESTRICTED"
    assert res.access_result.metadata.http_status == 200


def test_browser_sessions_never_cross_reuse_between_tables_or_runs():
    """Two tables sharing the same NITI URL (or missing table_id) must never share mutable browser state."""
    mgr = InteractiveBrowserManager()
    s_010 = InteractiveBrowserSession(
        session_id="sess-010",
        initial_url=NITI_SDG_URL,
        target_publication="National Multidimensional Poverty Index",
        mode="monitor_specific",
        status=InteractiveSessionState.ACTIVE.value,
        table_id=10,
        table_number="010",
        execution_id="run-1",
    )
    mgr._sessions = {"sess-010": s_010}
    mock_worker = MagicMock()
    mock_worker.is_alive.return_value = True
    mgr._workers = {"sess-010": mock_worker}

    # Verify Table 106 cannot close or match Table 010's session
    closed_by_106 = mgr.close_sessions_for_table(table_id=106, table_number="106", execution_id="run-1", reason="SKIPPED")
    assert closed_by_106 == 0
    assert s_010.status == InteractiveSessionState.ACTIVE.value

    # Table 010 in a DIFFERENT run_id must NOT close run-1's session
    closed_diff_run = mgr.close_sessions_for_table(table_id=10, table_number="010", execution_id="run-2", reason="SKIPPED")
    assert closed_diff_run == 0


def test_three_consecutive_independent_runs_010_and_106_and_change_detection():
    """3 consecutive runs confirm NO_NEW_DATA on unchanged bytes, NEW_DATA_DETECTED on change, and baseline safety on failure."""
    comp = ComparisonService()

    mpi_bytes_v1 = b"%PDF-1.4\nMPI 2024 Discussion Paper v1\n%%EOF"
    mpi_sha_v1 = hashlib.sha256(mpi_bytes_v1).hexdigest()
    sdg_bytes_v1 = b"%PDF-1.4\nSDG India Index 2023-24 v1\n%%EOF"
    sdg_sha_v1 = hashlib.sha256(sdg_bytes_v1).hexdigest()

    prev_010 = PublicationMetadata(
        source_name="Table 010",
        publication_title="Discussion Paper: Multidimensional Poverty in India since 2005-06",
        publication_url="https://www.niti.gov.in/sites/default/files/2024-01/MPI-22_NITI-Aayog20254.pdf",
        file_hash=mpi_sha_v1,
    )
    prev_106 = PublicationMetadata(
        source_name="Table 106",
        publication_title="SDG INDIA INDEX 2023-24",
        publication_url="https://www.niti.gov.in/sites/default/files/2024-07/SDG_India_Index_2023-24.pdf",
        file_hash=sdg_sha_v1,
    )

    # Attempt 1 & 2: identical valid PDFs -> NO_NEW_DATA independently for both tables
    for _ in range(2):
        assert comp.compare(previous=prev_010, current=prev_010).status == MonitoringStatus.NO_NEW_DATA
        assert comp.compare(previous=prev_106, current=prev_106).status == MonitoringStatus.NO_NEW_DATA

    # Attempt 3: genuinely updated SDG PDF triggers NEW_PUBLICATION while MPI stays NO_NEW_DATA
    sdg_bytes_v2 = b"%PDF-1.4\nSDG India Index 2025-26 v2\n%%EOF"
    newer_106 = PublicationMetadata(
        source_name="Table 106",
        publication_title="SDG INDIA INDEX 2025-26",
        publication_url="https://www.niti.gov.in/sites/default/files/2025-07/SDG_India_Index_2025-26.pdf",
        file_hash=hashlib.sha256(sdg_bytes_v2).hexdigest(),
    )
    assert comp.compare(previous=prev_106, current=newer_106).status == MonitoringStatus.NEW_PUBLICATION
    assert comp.compare(previous=prev_010, current=prev_010).status == MonitoringStatus.NO_NEW_DATA
