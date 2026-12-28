"""Comprehensive tests for individual RBI table deletion and production safety.

Verifies:
1. Delete existing table by primary key ID or table_number string -> success (200).
2. Delete nonexistent table -> HTTP 404.
3. Delete table with dependent records -> cleanly removes all table-owned records:
   - MonitoringState
   - PublicationSnapshot
   - DailyTableExecution
   - DailyTableSchedule
   - HBSISDatasetDefinition
   - MonitoringHistory
   - NotificationLog
4. Shared source records remain untouched when a table is deleted.
5. Other tables sharing the same source remain completely unaffected.
6. Transaction rollback works if any dependent deletion fails (atomic).
7. Deleted table is no longer returned in active table listing (GET /api/tables).
8. Deleted table is never picked up by scheduler / monitoring worker.
9. Production safety scenario:
   Table 001 -> Source A
   Table 002 -> Source A
   Table 003 -> Source B
   Delete Table 001 -> Table 002 & Table 003 continue to monitor cleanly.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Generator
import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    DailyExecutionStatus,
    DailyTableExecution,
    DailyTableSchedule,
    DeliveryStatus,
    HBSISDatasetDefinition,
    HBSTable,
    MappingStatus,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    NotificationLog,
    NotificationType,
    PublicationSnapshot,
    PublicationType,
    SchedulerState,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService


@pytest.fixture
def test_client(db_session: Session) -> Generator[TestClient, None, None]:
    """Provide FastAPI test client with overridden database session."""
    def _override_get_db():
        try:
            yield db_session
        finally:
            pass

    app.dependency_overrides[get_db] = _override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def shared_sources_and_tables(db_session: Session):
    """Set up the production safety scenario:

    Table 001 -> Source A
    Table 002 -> Source A
    Table 003 -> Source B
    """
    source_a = Source(
        source_name="Reserve Bank of India (Shared)",
        organization="RBI",
        source_url="https://rbi.org.in/source_a",
        publication_name="RBI Shared Data",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    source_b = Source(
        source_name="Ministry of Statistics (Independent)",
        organization="MOSPI",
        source_url="https://mospi.gov.in/source_b",
        publication_name="MOSPI Independent Data",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db_session.add_all([source_a, source_b])
    db_session.commit()

    tbl_001 = HBSTable(
        table_number="001",
        table_name="Table 001 - Money Market Operations",
        source_id=source_a.id,
        monitoring_endpoint_url="https://rbi.org.in/table001",
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    tbl_002 = HBSTable(
        table_number="002",
        table_name="Table 002 - Foreign Exchange Reserves",
        source_id=source_a.id,
        monitoring_endpoint_url="https://rbi.org.in/table002",
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    tbl_003 = HBSTable(
        table_number="003",
        table_name="Table 003 - Consumer Price Index",
        source_id=source_b.id,
        monitoring_endpoint_url="https://mospi.gov.in/table003",
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db_session.add_all([tbl_001, tbl_002, tbl_003])
    db_session.commit()

    return {
        "source_a": source_a,
        "source_b": source_b,
        "tbl_001": tbl_001,
        "tbl_002": tbl_002,
        "tbl_003": tbl_003,
    }


# ─── 1. Delete Existing Table (by PK ID and by table_number) ─────────────────

def test_delete_existing_table_by_id(test_client: TestClient, db_session: Session, shared_sources_and_tables):
    """1. Delete existing table by primary key ID succeeds with proper response schema."""
    tbl_001 = shared_sources_and_tables["tbl_001"]
    table_id = tbl_001.id

    resp = test_client.delete(f"/api/tables/{table_id}")
    assert resp.status_code == status.HTTP_200_OK

    data = resp.json()
    assert data["success"] is True
    assert "deleted successfully" in data["message"]
    assert data["table_number"] == "001"
    assert data["table_id"] == table_id

    # Verify table is deleted from database
    check = db_session.scalar(select(HBSTable).where(HBSTable.id == table_id))
    assert check is None


def test_delete_existing_table_by_table_number(test_client: TestClient, db_session: Session, shared_sources_and_tables):
    """1b. Delete existing table by table_number string succeeds."""
    tbl_002 = shared_sources_and_tables["tbl_002"]

    resp = test_client.delete(f"/api/tables/{tbl_002.table_number}")
    assert resp.status_code == status.HTTP_200_OK

    data = resp.json()
    assert data["success"] is True
    assert "002" in data["message"]

    check = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
    assert check is None


# ─── 2. Delete Nonexistent Table (404) ───────────────────────────────────────

def test_delete_nonexistent_table_returns_404(test_client: TestClient):
    """2. Deleting a nonexistent table returns HTTP 404 with clean message."""
    resp = test_client.delete("/api/tables/99999")
    assert resp.status_code == status.HTTP_404_NOT_FOUND
    assert "not found" in resp.json()["detail"].lower()


# ─── 3. Full Dependent Records Cleanup ───────────────────────────────────────

def test_delete_table_cleans_up_all_dependent_records(test_client: TestClient, db_session: Session, sample_source: Source):
    """3. Verify all 7 table-level child models are deleted in a single transaction:
    - MonitoringState
    - PublicationSnapshot
    - DailyTableExecution
    - DailyTableSchedule
    - HBSISDatasetDefinition
    - MonitoringHistory
    - NotificationLog
    """
    tbl = HBSTable(
        table_number="088",
        table_name="Table 088 - Full Dependency Test",
        source_id=sample_source.id,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()
    t_id = tbl.id

    now = datetime.now(timezone.utc)
    today = date(2026, 9, 24)

    # 1. MonitoringState
    m_state = MonitoringState(
        table_id=t_id,
        table_number="088",
        current_sha256="abc123hash",
    )
    # 2. PublicationSnapshot
    p_snap = PublicationSnapshot(
        hbs_table_id=t_id,
        publication_label="Test Snapshot 088",
        sha256="abc123hash",
        publication_period="August 2026",
        is_current=True,
    )
    # 3. DailyTableExecution
    d_exec = DailyTableExecution(
        table_id=t_id,
        monitoring_date=today,
        execution_key=f"exec_088_{today.isoformat()}",
        status=DailyExecutionStatus.COMPLETED.value,
    )
    # 4. DailyTableSchedule
    d_sched = DailyTableSchedule(
        table_id=t_id,
        table_number="088",
        monitoring_date=today,
        scheduled_time=now,
    )
    # 5. HBSISDatasetDefinition
    d_def = HBSISDatasetDefinition(
        hbs_is_table_id=t_id,
        mapping_status=MappingStatus.VERIFIED,
    )
    # 6. MonitoringHistory
    m_hist = MonitoringHistory(
        hbs_table_id=t_id,
        source_id=sample_source.id,
        status=MonitoringStatus.NO_NEW_DATA,
        detected_at=now,
        last_checked=now,
    )
    # 7. NotificationLog
    n_log = NotificationLog(
        hbs_table_id=t_id,
        source_id=sample_source.id,
        notification_type=NotificationType.EMAIL,
        recipient="alerts@example.com",
        subject="Table 088 Alert",
        delivery_status=DeliveryStatus.SENT,
    )
    db_session.add_all([m_state, p_snap, d_exec, d_sched, d_def, m_hist, n_log])
    db_session.commit()

    # Pre-condition: records exist
    assert db_session.scalar(select(func.count(MonitoringState.id)).where(MonitoringState.table_id == t_id)) == 1
    assert db_session.scalar(select(func.count(PublicationSnapshot.id)).where(PublicationSnapshot.hbs_table_id == t_id)) == 1
    assert db_session.scalar(select(func.count(DailyTableExecution.id)).where(DailyTableExecution.table_id == t_id)) == 1
    assert db_session.scalar(select(func.count(DailyTableSchedule.id)).where(DailyTableSchedule.table_id == t_id)) == 1
    assert db_session.scalar(select(func.count(HBSISDatasetDefinition.id)).where(HBSISDatasetDefinition.hbs_is_table_id == t_id)) == 1
    assert db_session.scalar(select(func.count(MonitoringHistory.id)).where(MonitoringHistory.hbs_table_id == t_id)) == 1
    assert db_session.scalar(select(func.count(NotificationLog.id)).where(NotificationLog.hbs_table_id == t_id)) == 1

    # Execute deletion
    resp = test_client.delete(f"/api/tables/{t_id}")
    assert resp.status_code == status.HTTP_200_OK

    # Verify all 7 dependent records are completely cleaned up
    assert db_session.scalar(select(func.count(MonitoringState.id)).where(MonitoringState.table_id == t_id)) == 0
    assert db_session.scalar(select(func.count(PublicationSnapshot.id)).where(PublicationSnapshot.hbs_table_id == t_id)) == 0
    assert db_session.scalar(select(func.count(DailyTableExecution.id)).where(DailyTableExecution.table_id == t_id)) == 0
    assert db_session.scalar(select(func.count(DailyTableSchedule.id)).where(DailyTableSchedule.table_id == t_id)) == 0
    assert db_session.scalar(select(func.count(HBSISDatasetDefinition.id)).where(HBSISDatasetDefinition.hbs_is_table_id == t_id)) == 0
    assert db_session.scalar(select(func.count(MonitoringHistory.id)).where(MonitoringHistory.hbs_table_id == t_id)) == 0
    assert db_session.scalar(select(func.count(NotificationLog.id)).where(NotificationLog.hbs_table_id == t_id)) == 0
    assert db_session.scalar(select(HBSTable).where(HBSTable.id == t_id)) is None

    # Verify parent source was NOT deleted
    assert db_session.scalar(select(Source).where(Source.id == sample_source.id)) is not None


# ─── 4. Shared Source Preservation & Table Isolation ─────────────────────────

def test_shared_source_remains_after_deleting_one_table(test_client: TestClient, db_session: Session, shared_sources_and_tables):
    """4. If Table 001 and Table 002 share Source A:
    Deleting Table 001 leaves Table 002 intact and Source A intact.
    """
    src_a = shared_sources_and_tables["source_a"]
    src_b = shared_sources_and_tables["source_b"]
    t1 = shared_sources_and_tables["tbl_001"]
    t2 = shared_sources_and_tables["tbl_002"]
    t3 = shared_sources_and_tables["tbl_003"]

    resp = test_client.delete(f"/api/tables/{t1.id}")
    assert resp.status_code == status.HTTP_200_OK

    # Table 001 is deleted
    assert db_session.scalar(select(HBSTable).where(HBSTable.id == t1.id)) is None

    # Table 002 and Table 003 still exist
    assert db_session.scalar(select(HBSTable).where(HBSTable.id == t2.id)) is not None
    assert db_session.scalar(select(HBSTable).where(HBSTable.id == t3.id)) is not None

    # Source A and Source B still exist
    assert db_session.scalar(select(Source).where(Source.id == src_a.id)) is not None
    assert db_session.scalar(select(Source).where(Source.id == src_b.id)) is not None


# ─── 5. Transaction Rollback on Failure ──────────────────────────────────────

def test_transaction_rollback_when_deletion_fails(monkeypatch: pytest.MonkeyPatch, db_session: Session, sample_source: Source):
    """5. If an unexpected error occurs during dependent deletion, rollback prevents partial deletion."""
    tbl = HBSTable(
        table_number="099",
        table_name="Table 099 - Rollback Test",
        source_id=sample_source.id,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()
    t_id = tbl.id

    # Create dependent record
    m_state = MonitoringState(
        table_id=t_id,
        table_number="099",
        current_sha256="should_not_be_partially_deleted",
    )
    db_session.add(m_state)
    db_session.commit()

    # Simulate an error during execution by patching session.execute to raise on step 3
    original_execute = db_session.execute
    call_count = 0

    def mock_execute(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 3:
            raise RuntimeError("Simulated database failure during dependent deletion")
        return original_execute(*args, **kwargs)

    monkeypatch.setattr(db_session, "execute", mock_execute)

    with pytest.raises(RuntimeError):
        DashboardService.delete_table_permanently(db_session, t_id)

    # Rollback should ensure both table and dependent record remain
    monkeypatch.undo()
    assert db_session.scalar(select(HBSTable).where(HBSTable.id == t_id)) is not None
    assert db_session.scalar(select(MonitoringState).where(MonitoringState.table_id == t_id)) is not None


# ─── 6. Listing Excludes Deleted Table ───────────────────────────────────────

def test_deleted_table_excluded_from_api_tables_listing(test_client: TestClient, db_session: Session, shared_sources_and_tables):
    """6. Deleted table is immediately excluded from GET /api/tables."""
    t1 = shared_sources_and_tables["tbl_001"]

    # Verify it exists initially
    list_resp_before = test_client.get("/api/tables?all=true")
    assert list_resp_before.status_code == status.HTTP_200_OK
    nums_before = [item["table_number"] for item in list_resp_before.json()["items"]]
    assert "001" in nums_before

    # Delete
    del_resp = test_client.delete(f"/api/tables/{t1.id}")
    assert del_resp.status_code == status.HTTP_200_OK

    # Verify it no longer appears in listing
    list_resp_after = test_client.get("/api/tables?all=true")
    assert list_resp_after.status_code == status.HTTP_200_OK
    nums_after = [item["table_number"] for item in list_resp_after.json()["items"]]
    assert "001" not in nums_after
    assert "002" in nums_after
    assert "003" in nums_after


# ─── 7. Monitoring Worker Safety ──────────────────────────────────────────────

def test_deleted_table_not_dispatched_by_monitor(db_session: Session, shared_sources_and_tables):
    """7. Deleted table is never picked up by MonitorService.run(force_all=True)."""
    from unittest.mock import patch
    from services.monitor_service import MonitorResult

    t1 = shared_sources_and_tables["tbl_001"]
    t2 = shared_sources_and_tables["tbl_002"]

    def fake_monitor(hbs_table, source, **kwargs):
        return MonitorResult(
            source=source,
            monitoring_history=None,
            comparison_result=None,
            notification_sent=False,
            status=MonitoringStatus.NO_NEW_DATA,
            table_id=hbs_table.id,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
        )

    svc = MonitorService(db_session)
    with patch.object(svc, "monitor_hbs_table", side_effect=fake_monitor):
        before = svc.run(force_all=True, bypass_lock=True)
    assert any(r.table_id == t1.id for r in before)

    # Delete Table 001
    DashboardService.delete_table_permanently(db_session, t1.id)

    with patch.object(svc, "monitor_hbs_table", side_effect=fake_monitor):
        after = svc.run(force_all=True, bypass_lock=True)
    after_ids = [r.table_id for r in after]
    assert t1.id not in after_ids
    assert t2.id in after_ids


# ─── 8. Important Production Safety Scenario ─────────────────────────────────

def test_production_safety_scenario_monitoring_continuity(test_client: TestClient, db_session: Session, shared_sources_and_tables, monkeypatch):
    """8. Section 15 Production Safety Scenario:

    Database:
    Table 001 -> Source A
    Table 002 -> Source A
    Table 003 -> Source B

    Action: Delete Table 001.

    Verify:
    - Table 001 -> deleted
    - Table 002 -> still exists
    - Table 003 -> still exists
    - Source A -> still exists
    - Source B -> still exists
    - Table 002 monitoring -> still works cleanly
    - Table 003 monitoring -> still works cleanly
    """
    from unittest.mock import MagicMock
    from services.comparison_service import ComparisonService

    t1 = shared_sources_and_tables["tbl_001"]
    t2 = shared_sources_and_tables["tbl_002"]
    t3 = shared_sources_and_tables["tbl_003"]
    src_a = shared_sources_and_tables["source_a"]
    src_b = shared_sources_and_tables["source_b"]

    # Delete Table 001
    del_resp = test_client.delete(f"/api/tables/{t1.id}")
    assert del_resp.status_code == status.HTTP_200_OK

    # 1. Table 001 deleted
    assert db_session.scalar(select(HBSTable).where(HBSTable.id == t1.id)) is None

    # 2. Table 002 exists
    t2_fresh = db_session.scalar(select(HBSTable).where(HBSTable.id == t2.id))
    assert t2_fresh is not None
    assert t2_fresh.table_number == "002"

    # 3. Table 003 exists
    t3_fresh = db_session.scalar(select(HBSTable).where(HBSTable.id == t3.id))
    assert t3_fresh is not None
    assert t3_fresh.table_number == "003"

    # 4. Source A exists and is still valid
    src_a_fresh = db_session.scalar(select(Source).where(Source.id == src_a.id))
    assert src_a_fresh is not None
    assert src_a_fresh.organization == "RBI"

    # 5. Source B exists and is still valid
    src_b_fresh = db_session.scalar(select(Source).where(Source.id == src_b.id))
    assert src_b_fresh is not None
    assert src_b_fresh.organization == "MOSPI"

    # 6. Table 002 and Table 003 monitoring still works cleanly
    from scrapers.base_scraper import PublicationMetadata
    from scrapers.source_access import SourceAccessResult
    from unittest.mock import patch

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    def mock_access(source, *args, **kwargs):
        hbs_table = kwargs.get("hbs_table")
        tbl_name = hbs_table.table_name if hbs_table else "Test"
        meta = PublicationMetadata(
            source_name=source.source_name,
            publication_title=f"{tbl_name} Data",
            publication_period="2026",
            publication_url="https://example.gov.in/doc.pdf",
            file_hash="111122223333444455556666777788889999aaaabbbbccccddddeeeeffff0000",
        )
        return SourceAccessResult(
            metadata=meta,
            raw_content=b"sample content",
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
        )

    with patch.object(monitor_svc._source_access_manager, "access_source", side_effect=mock_access):
        res_t2 = monitor_svc.monitor_hbs_table(t2_fresh, src_a_fresh, force_check=True)
        assert res_t2 is not None
        assert res_t2.comparison_result is not None
        assert res_t2.comparison_result.status == MonitoringStatus.BASELINE_ESTABLISHED

        res_t3 = monitor_svc.monitor_hbs_table(t3_fresh, src_b_fresh, force_check=True)
        assert res_t3 is not None
        assert res_t3.comparison_result is not None
        assert res_t3.comparison_result.status == MonitoringStatus.BASELINE_ESTABLISHED
