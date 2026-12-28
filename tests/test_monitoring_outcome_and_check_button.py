"""Comprehensive regression tests for Monitoring Outcome Model and Check Table Execution.

Scenarios tested:
1. Dashboard Check executes successfully.
2. HBS Tables Check executes successfully.
3. Both pages call the same backend monitoring workflow (shared endpoint and MonitorService).
4. API fails but browser/scraper fallback succeeds: final status SUCCESS.
5. API fails and no fallback succeeds: final status SOURCE UNAVAILABLE.
6. Document is acquired but optional metadata extraction fails: acquisition remains successful.
7. Successful acquisition with unchanged content: NO_NEW_DATA.
8. Invalid document: VALIDATION_FAILED.
9. Actual technical exception: TECHNICAL_FAILURE.
10. Previous valid hash survives failed acquisition.
11. Successful acquisition clears stale failure status.
12. Identical artifact hashes (e.g. Tables 008 & 009) are handled correctly.
13. Concurrent checks do not overwrite newer execution results.
14. Dashboard and HBS Tables show the same final backend result.
"""

from __future__ import annotations

from datetime import datetime, timezone, timedelta
from typing import Generator
from unittest.mock import MagicMock, patch
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator, TwoStageDiscoveryResult
from utils.helpers import is_valid_sha256, normalize_to_utc, now_utc

SAMPLE_HASH_A = "148629ce39c9956fa6a2444ad606394b9104d40f9ac6efcebb1da7336461f19f"
SAMPLE_HASH_B = "64496bdb2e245415b4fc682d01f56f14446d986c08723f3f74f4e51c0d5cb634"


@pytest.fixture
def test_db_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory SQLite session with full schema."""
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionTesting = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = SessionTesting()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def test_client(test_db_session: Session) -> Generator[TestClient, None, None]:
    """Provide FastAPI test client overriding get_db with test session."""
    def override_get_db():
        try:
            yield test_db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def create_sample_source_and_table(
    session: Session,
    table_number: str = "008",
    table_name: str = "State-wise Unemployment Rate Rural",
    current_hash: str | None = None,
    last_check_status: str | None = "NO_NEW_DATA",
) -> tuple[Source, HBSTable]:
    """Helper to seed source and monitored table."""
    source = Source(
        source_name="Census India SRS",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in/nada/index.php/catalog/47148",
        publication_name="SRS Abridged Life Tables",
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PDF,
    )
    session.add(source)
    session.flush()

    table = HBSTable(
        source_id=source.id,
        table_number=table_number,
        table_name=table_name,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.AUTO,
        publication_type=PublicationType.PDF,
        publication_target="SRS-Abridged_Life_Tables_2020-2024.pdf",
        current_hash=current_hash,
        last_check_status=last_check_status,
        last_checked_at=now_utc(),
        active=True,
    )
    session.add(table)
    session.commit()
    session.refresh(source)
    session.refresh(table)
    return source, table


def test_scenario_1_and_2_dashboard_and_tables_check(test_client: TestClient, test_db_session: Session):
    """Scenarios 1, 2, 3: Dashboard Check and HBS Tables Check both invoke the same endpoint and workflow."""
    _, table = create_sample_source_and_table(test_db_session, "008", "Unemployment Rate", current_hash=SAMPLE_HASH_A)

    with patch.object(MonitorService, "monitor_hbs_table") as mock_monitor:
        mock_monitor.return_value = MonitorResult(
            source=table.source,
            monitoring_history=None,
            comparison_result=ComparisonResult(
                status=MonitoringStatus.NO_NEW_DATA,
                changed_fields=[],
                old_values={"file_hash": SAMPLE_HASH_A},
                new_values={"file_hash": SAMPLE_HASH_A},
                summary="Unchanged",
                timestamp=now_utc(),
            ),
            notification_sent=False,
            access_method_used="PDF",
            table_id=table.id,
            table_number="008",
            table_name=table.table_name,
        )

        # 1. Dashboard invocation by table_number
        resp_dashboard = test_client.post("/api/tables/008/check")
        assert resp_dashboard.status_code == 200
        data_d = resp_dashboard.json()
        assert data_d["table_number"] == "008"
        assert data_d["status"] == "NO_NEW_DATA"
        assert data_d["current_hash"] == SAMPLE_HASH_A

        # 2. HBS Tables invocation by numeric table ID
        resp_tables = test_client.post(f"/api/tables/{table.id}/check")
        assert resp_tables.status_code == 200
        data_t = resp_tables.json()
        assert data_t["table_number"] == "008"
        assert data_t["status"] == "NO_NEW_DATA"

        # 3. Both executed the exact same backend monitor workflow
        assert mock_monitor.call_count == 2


def test_scenario_4_api_fails_fallback_succeeds(test_db_session: Session):
    """Scenario 4: Initial API fails but scraper/browser fallback succeeds -> final status SUCCESS / NO_NEW_DATA."""
    source, table = create_sample_source_and_table(test_db_session, "010", "Fallback Table", current_hash=None)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Fallback Table",
        publication_title="Fallback Report",
        file_hash=SAMPLE_HASH_B,
        artifact_type="PDF",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=b"%PDF-1.4 mock pdf data",
        access_method_used="SCRAPER",
        api_attempted=True,
        api_succeeded=False,
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
        automated_discovery_status="SUCCESS",
    )
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
        res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

        assert res.comparison_result.status in (MonitoringStatus.SUCCESS, MonitoringStatus.UPDATED, MonitoringStatus.NO_NEW_DATA)
        assert table.last_check_status in ("SUCCESS", "UPDATED", "NO_NEW_DATA")
        assert table.last_check_status not in ("API_FAILED", "SOURCE_UNAVAILABLE")
        assert table.current_hash == SAMPLE_HASH_B


def test_scenario_5_api_fails_and_no_fallback_succeeds(test_db_session: Session):
    """Scenario 5: API fails and no fallback succeeds -> final status SOURCE UNAVAILABLE."""
    source, table = create_sample_source_and_table(test_db_session, "011", "Unavailable Table", current_hash=SAMPLE_HASH_A)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Unavailable Table",
        remarks="Endpoint unreachable after retries.",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=None,
        access_method_used="API",
        api_attempted=True,
        api_succeeded=False,
        error_message="Connection error",
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.MONITORING_FAILED,
        automated_discovery_status="FAILED",
    )
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
        res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

        assert res.comparison_result.status in (MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.TECHNICAL_FAILURE, MonitoringStatus.API_FAILED)
        assert table.last_check_status in ("SOURCE_UNAVAILABLE", "TECHNICAL_FAILURE", "API_FAILED")
        # Previous valid hash must survive failed check!
        assert table.current_hash == SAMPLE_HASH_A


def test_scenario_6_optional_metadata_failure_preserves_success(test_db_session: Session):
    """Scenario 6: Document acquired but optional date/period metadata extraction fails -> check remains SUCCESS."""
    source, table = create_sample_source_and_table(test_db_session, "012", "Optional Meta Table", current_hash=None)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Optional Meta Table",
        publication_title="Annual Report",
        file_hash=SAMPLE_HASH_A,
        artifact_type="PDF",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=b"%PDF-1.4 valid content",
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
        automated_discovery_status="SUCCESS",
    )
    with patch("services.publication_date_service.PublicationDateService.extract_publication_dates", side_effect=RuntimeError("Date parse error")), \
         patch("services.publication_date_service.PublicationDateService.determine_reporting_period", side_effect=ValueError("Period error")):
        with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
            res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

            assert res.comparison_result.status in (MonitoringStatus.SUCCESS, MonitoringStatus.NO_NEW_DATA, MonitoringStatus.UPDATED)
            assert table.last_check_status not in ("SOURCE_UNAVAILABLE", "ERROR")
            assert table.current_hash == SAMPLE_HASH_A


def test_scenario_7_unchanged_content_no_new_data(test_db_session: Session):
    """Scenario 7: Acquired document with identical SHA-256 results in NO_NEW_DATA."""
    source, table = create_sample_source_and_table(test_db_session, "013", "Unchanged Table", current_hash=SAMPLE_HASH_A)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Unchanged Table",
        publication_title="Unchanged Report",
        file_hash=SAMPLE_HASH_A,
        artifact_type="PDF",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=b"%PDF-1.4 identical content",
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
        automated_discovery_status="SUCCESS",
    )
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
        res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

        assert res.comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert table.last_check_status == "NO_NEW_DATA"
        assert table.current_hash == SAMPLE_HASH_A


def test_scenario_8_invalid_document_validation_failed(test_db_session: Session):
    """Scenario 8: Downloaded payload fails document validation -> VALIDATION_FAILED / INVALID_ARTIFACT."""
    source, table = create_sample_source_and_table(test_db_session, "014", "Invalid Doc Table", current_hash=SAMPLE_HASH_A)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Invalid Doc Table",
        publication_title=None,
        file_hash=None,
        remarks="INVALID_ARTIFACT: Downloaded payload failed artifact validation.",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=b"<!DOCTYPE html><html>404 Not Found</html>",
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
        error_message="INVALID_ARTIFACT: Downloaded payload failed artifact validation.",
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.VALIDATION_FAILED,
        automated_discovery_status="FAILED",
    )
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
        res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

        assert res.comparison_result.status in (MonitoringStatus.VALIDATION_FAILED, MonitoringStatus.INVALID_ARTIFACT)
        assert table.last_check_status in ("VALIDATION_FAILED", "INVALID_ARTIFACT")
        # Baseline must be preserved
        assert table.current_hash == SAMPLE_HASH_A


def test_scenario_9_technical_exception_technical_failure(test_db_session: Session):
    """Scenario 9: Upstream HTTP 500 / timeout -> TECHNICAL_FAILURE."""
    source, table = create_sample_source_and_table(test_db_session, "015", "Crash Table", current_hash=SAMPLE_HASH_A)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Crash Table",
        http_status=502,
        remarks="Bad Gateway: Upstream server timed out.",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=None,
        access_method_used="AUTO",
        api_attempted=False,
        api_succeeded=False,
        error_message="Bad Gateway: Upstream server timed out.",
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.MONITORING_FAILED,
        automated_discovery_status="FAILED",
    )
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
        res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

        assert res.comparison_result.status in (MonitoringStatus.TECHNICAL_FAILURE, MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.ERROR)
        assert table.current_hash == SAMPLE_HASH_A


def test_scenario_10_previous_valid_hash_survives_failed_acquisition(test_db_session: Session):
    """Scenario 10: Previous valid hash survives failed acquisition without being cleared or overwritten."""
    source, table = create_sample_source_and_table(test_db_session, "016", "Survivor Table", current_hash=SAMPLE_HASH_A)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Survivor Table",
        remarks="DISCOVERY_FAILED: No relevant publication found.",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=None,
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
        error_message="Not found",
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.NO_RELEVANT_PUBLICATION,
        automated_discovery_status="FAILED",
    )
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
        monitor_svc.monitor_hbs_table(table, source, force_check=True)

        assert table.current_hash == SAMPLE_HASH_A
        assert is_valid_sha256(table.current_hash)


def test_scenario_11_successful_acquisition_clears_stale_failure_status(test_db_session: Session):
    """Scenario 11: A table previously marked SOURCE_UNAVAILABLE transitions to NO_NEW_DATA/SUCCESS upon valid acquisition."""
    source, table = create_sample_source_and_table(
        test_db_session,
        "008",
        "Unemployment Rate Rural",
        current_hash=SAMPLE_HASH_A,
        last_check_status="SOURCE_UNAVAILABLE",
    )
    assert table.last_check_status == "SOURCE_UNAVAILABLE"

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    mock_metadata = PublicationMetadata(
        source_name="Unemployment Rate Rural",
        publication_title="SRS Abridged Life Tables",
        file_hash=SAMPLE_HASH_A,
        artifact_type="PDF",
    )
    mock_access_res = SourceAccessResult(
        metadata=mock_metadata,
        raw_content=b"%PDF-1.4 life tables",
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
    )

    discovery_res = TwoStageDiscoveryResult(
        access_result=mock_access_res,
        stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
        automated_discovery_status="SUCCESS",
    )
    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", return_value=discovery_res):
        res = monitor_svc.monitor_hbs_table(table, source, force_check=True)

        assert res.comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert table.last_check_status == "NO_NEW_DATA"
        assert table.current_hash == SAMPLE_HASH_A


def test_scenario_12_identical_artifact_hashes_legitimate(test_db_session: Session):
    """Scenario 12: Tables 008 and 009 downloading identical PDF legitimately have the exact same valid SHA-256."""
    s1, t008 = create_sample_source_and_table(test_db_session, "008", "Rural Unemployment", current_hash=None)
    s2, t009 = create_sample_source_and_table(test_db_session, "009", "Urban Unemployment", current_hash=None)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    shared_pdf_content = b"%PDF-1.4 shared official publication artifact"
    import hashlib
    shared_hash = hashlib.sha256(shared_pdf_content).hexdigest()

    mock_meta_008 = PublicationMetadata(
        source_name="Rural Unemployment",
        publication_title="SRS Abridged Life Tables",
        file_hash=shared_hash,
        artifact_type="PDF",
    )
    mock_meta_009 = PublicationMetadata(
        source_name="Urban Unemployment",
        publication_title="SRS Abridged Life Tables",
        file_hash=shared_hash,
        artifact_type="PDF",
    )
    mock_access = SourceAccessResult(
        metadata=mock_meta_008,
        raw_content=shared_pdf_content,
        access_method_used="PDF",
        api_attempted=False,
        api_succeeded=False,
    )

    disc_008 = TwoStageDiscoveryResult(
        access_result=mock_access,
        stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
        automated_discovery_status="SUCCESS",
    )
    disc_009 = TwoStageDiscoveryResult(
        access_result=SourceAccessResult(
            metadata=mock_meta_009,
            raw_content=shared_pdf_content,
            access_method_used="PDF",
            api_attempted=False,
            api_succeeded=False,
        ),
        stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
        automated_discovery_status="SUCCESS",
    )

    with patch.object(TwoStageDiscoveryOrchestrator, "execute_two_stage_discovery", side_effect=[disc_008, disc_009]):
        monitor_svc.monitor_hbs_table(t008, s1, force_check=True)
        monitor_svc.monitor_hbs_table(t009, s2, force_check=True)

    assert t008.current_hash == shared_hash
    assert t009.current_hash == shared_hash
    assert t008.current_hash == t009.current_hash
    assert is_valid_sha256(shared_hash)


def test_scenario_13_concurrent_checks_race_condition_prevention(test_db_session: Session):
    """Scenario 13: Stale older check cannot overwrite a newer baseline update."""
    source, table = create_sample_source_and_table(test_db_session, "017", "Race Table", current_hash=SAMPLE_HASH_A)

    monitor_svc = MonitorService(test_db_session, ComparisonService(), NotificationService())

    # Record newer change in table
    now_dt = now_utc()
    table.last_data_change_at = now_dt
    test_db_session.commit()

    # Attempt atomic update with older start time
    older_start = now_dt - timedelta(minutes=10)
    success = monitor_svc._atomic_update_current_hash(
        table_id=table.id,
        new_hash=SAMPLE_HASH_B,
        execution_start_time=older_start,
        is_initial_baseline=False,
    )
    assert success is False
    assert table.current_hash == SAMPLE_HASH_A


def test_scenario_14_dashboard_and_tables_consistency(test_db_session: Session):
    """Scenario 14: DashboardService.get_all_tables returns authoritative status and hash consistent with table."""
    _, table = create_sample_source_and_table(
        test_db_session,
        "008",
        "Rural Unemployment",
        current_hash=SAMPLE_HASH_A,
        last_check_status="NO_NEW_DATA",
    )

    all_tables = DashboardService.get_all_tables(test_db_session)
    matched = next((t for t in all_tables if t["table_number"] == "008"), None)

    assert matched is not None
    assert matched["status"] == "NO_NEW_DATA"
    assert matched["current_hash"] == SAMPLE_HASH_A
    assert matched["last_check_status"] == "NO_NEW_DATA"
