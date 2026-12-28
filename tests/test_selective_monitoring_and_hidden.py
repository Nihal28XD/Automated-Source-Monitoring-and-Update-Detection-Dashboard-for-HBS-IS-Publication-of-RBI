"""Comprehensive automated tests for Hide Table and Selective Manual Monitoring.

Verifies:
1. `is_hidden` column defaults to False on HBSTable.
2. `PATCH /api/tables/{table_identifier}/toggle-hidden` toggles hidden status by table number or integer ID.
3. Hiding a table does NOT delete the table record, its configuration, history, or source.
4. `GET /api/tables` filters correctly:
   - default or `hidden=visible` returns only visible tables.
   - `hidden=hidden` returns only hidden tables.
   - `hidden=all` returns all tables.
5. `POST /api/monitoring/run` validation:
   - `force_all=False` with empty `table_ids` returns HTTP 400 error.
   - `force_all=False` with specific `table_ids` executes only the requested tables.
6. Hidden tables are NOT disabled: explicit selective run monitors hidden tables without error.
7. `ProductionHTTPClient` is properly imported in `scrapers.source_access` with zero NameError.
"""

from __future__ import annotations

from typing import Generator
from unittest.mock import MagicMock, patch
import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringState,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.monitor_service import MonitorResult, MonitorService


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
def sample_tables(db_session: Session):
    """Seed test database with 3 tables (tables 001, 002, 003)."""
    source = Source(
        source_name="RBI Reserve Bank of India",
        organization="RBI",
        source_url="https://rbi.org.in/source_test",
        publication_name="Test Publication",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        active=True,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    t1 = HBSTable(
        table_number="001",
        table_name="Table 001 Population",
        source_id=source.id,
        active=True,
        frequency=UpdateFrequency.DAILY,
        is_hidden=False,
    )
    t2 = HBSTable(
        table_number="002",
        table_name="Table 002 National Income",
        source_id=source.id,
        active=True,
        frequency=UpdateFrequency.DAILY,
        is_hidden=False,
    )
    t3 = HBSTable(
        table_number="003",
        table_name="Table 003 Inflation Indices",
        source_id=source.id,
        active=True,
        frequency=UpdateFrequency.DAILY,
        is_hidden=False,
    )
    db_session.add_all([t1, t2, t3])
    db_session.commit()
    db_session.refresh(t1)
    db_session.refresh(t2)
    db_session.refresh(t3)

    # Add a monitoring state record for t1
    m_state = MonitoringState(
        table_id=t1.id,
        table_number=t1.table_number,
        current_sha256="abc123hash",
    )
    db_session.add(m_state)
    db_session.commit()

    return {"source": source, "t1": t1, "t2": t2, "t3": t3, "m_state": m_state}


def test_is_hidden_model_default(db_session: Session, sample_tables):
    """Verify that HBSTable is_hidden defaults to False."""
    t = db_session.query(HBSTable).filter_by(table_number="001").first()
    assert t is not None
    assert t.is_hidden is False


def test_toggle_hidden_endpoint_and_record_preservation(test_client: TestClient, db_session: Session, sample_tables):
    """Verify toggling hidden status and ensuring no records are deleted."""
    t1 = sample_tables["t1"]
    m_state = sample_tables["m_state"]
    source = sample_tables["source"]

    # 1. Hide Table 001 by table number
    res = test_client.patch("/api/tables/001/toggle-hidden", json={"is_hidden": True})
    assert res.status_code == status.HTTP_200_OK
    data = res.json()
    assert data["table_number"] == "001"
    assert data["is_hidden"] is True

    # 2. Verify Table 001 still exists in DB and is NOT deleted
    db_session.expire_all()
    t1_db = db_session.query(HBSTable).filter_by(table_number="001").first()
    assert t1_db is not None
    assert t1_db.is_hidden is True
    assert t1_db.table_name == "Table 001 Population"

    # 3. Verify state and source records are completely intact
    m_state_db = db_session.query(MonitoringState).filter_by(table_id=t1.id).first()
    assert m_state_db is not None
    assert m_state_db.id == m_state.id

    source_db = db_session.query(Source).filter_by(id=source.id).first()
    assert source_db is not None

    # 4. Unhide Table 001 using primary key ID
    res2 = test_client.patch(f"/api/tables/{t1.id}/toggle-hidden", json={"is_hidden": False})
    assert res2.status_code == status.HTTP_200_OK
    assert res2.json()["is_hidden"] is False

    db_session.expire_all()
    t1_db = db_session.query(HBSTable).filter_by(table_number="001").first()
    assert t1_db.is_hidden is False


def test_table_001_hide_and_recover_lifecycle_7_steps(test_client: TestClient, db_session: Session, sample_tables):
    """Execute the exact 7-step lifecycle requested by user:
    1. Hide Table 001.
    2. Confirm it disappears from Visible Tables.
    3. Select Hidden Tables.
    4. Confirm Table 001 appears.
    5. Click Show.
    6. Confirm it returns to Visible Tables.
    7. Confirm no database records/history/configuration were deleted.
    """
    t1 = sample_tables["t1"]
    m_state = sample_tables["m_state"]
    source = sample_tables["source"]

    # Initial check: Table 001 is visible
    res_init = test_client.get("/api/tables?hidden=visible&page=1&page_size=25")
    assert res_init.status_code == status.HTTP_200_OK
    nums_init = [item["table_number"] for item in _extract_items(res_init)]
    assert "001" in nums_init

    # 1. Hide Table 001
    hide_res = test_client.patch("/api/tables/001/toggle-hidden", json={"is_hidden": True})
    assert hide_res.status_code == status.HTTP_200_OK
    assert hide_res.json()["is_hidden"] is True
    assert hide_res.json()["table_number"] == "001"

    # 2. Confirm it disappears from Visible Tables
    res_visible = test_client.get("/api/tables?hidden=visible&page=1&page_size=25")
    assert res_visible.status_code == status.HTTP_200_OK
    nums_visible = [item["table_number"] for item in _extract_items(res_visible)]
    assert "001" not in nums_visible

    # 3. Select Hidden Tables
    res_hidden = test_client.get("/api/tables?hidden=hidden&page=1&page_size=25")
    assert res_hidden.status_code == status.HTTP_200_OK

    # 4. Confirm Table 001 appears
    nums_hidden = [item["table_number"] for item in _extract_items(res_hidden)]
    assert "001" in nums_hidden

    # 5. Click Show (unhide)
    show_res = test_client.patch("/api/tables/001/toggle-hidden", json={"is_hidden": False})
    assert show_res.status_code == status.HTTP_200_OK
    assert show_res.json()["is_hidden"] is False

    # 6. Confirm it returns to Visible Tables
    res_visible_again = test_client.get("/api/tables?hidden=visible&page=1&page_size=25")
    assert res_visible_again.status_code == status.HTTP_200_OK
    nums_visible_again = [item["table_number"] for item in _extract_items(res_visible_again)]
    assert "001" in nums_visible_again

    # 7. Confirm no database records/history/configuration were deleted
    db_session.expire_all()
    t1_final = db_session.query(HBSTable).filter_by(table_number="001").first()
    assert t1_final is not None
    assert t1_final.id == t1.id
    assert t1_final.table_name == "Table 001 Population"
    assert t1_final.source_id == source.id
    assert t1_final.active is True
    assert t1_final.is_hidden is False

    # Confirm monitoring history / state preserved
    m_state_final = db_session.query(MonitoringState).filter_by(table_id=t1.id).first()
    assert m_state_final is not None
    assert m_state_final.id == m_state.id
    assert m_state_final.current_sha256 == "abc123hash"

    # Confirm source preserved
    source_final = db_session.query(Source).filter_by(id=source.id).first()
    assert source_final is not None
    assert source_final.id == source.id

    # Confirm total table count intact (all 3 seed tables exist)
    total_count = db_session.query(HBSTable).count()
    assert total_count == 3


def _extract_items(res):
    data = res.json()
    return data["items"] if isinstance(data, dict) and "items" in data else data


def test_list_tables_hidden_filtering(test_client: TestClient, db_session: Session, sample_tables):
    """Verify GET /api/tables respects the hidden parameter."""
    t2 = sample_tables["t2"]
    t2.is_hidden = True
    db_session.commit()

    # Default listing (visible tables only) -> should return t1 and t3, but NOT t2
    res_default = test_client.get("/api/tables?page=1&page_size=25")
    assert res_default.status_code == status.HTTP_200_OK
    items_default = _extract_items(res_default)
    nums_default = [item["table_number"] for item in items_default]
    assert "001" in nums_default
    assert "003" in nums_default
    assert "002" not in nums_default

    # hidden=visible -> should return t1 and t3
    res_visible = test_client.get("/api/tables?hidden=visible&page=1&page_size=25")
    assert res_visible.status_code == status.HTTP_200_OK
    nums_visible = [item["table_number"] for item in _extract_items(res_visible)]
    assert "002" not in nums_visible
    assert "001" in nums_visible

    # hidden=hidden -> should return ONLY t2
    res_hidden = test_client.get("/api/tables?hidden=hidden&page=1&page_size=25")
    assert res_hidden.status_code == status.HTTP_200_OK
    nums_hidden = [item["table_number"] for item in _extract_items(res_hidden)]
    assert nums_hidden == ["002"]

    # hidden=all -> should return all 3 tables
    res_all = test_client.get("/api/tables?hidden=all&page=1&page_size=25")
    assert res_all.status_code == status.HTTP_200_OK
    nums_all = [item["table_number"] for item in _extract_items(res_all)]
    assert set(nums_all) == {"001", "002", "003"}


def test_monitoring_run_validation_empty_table_ids(test_client: TestClient):
    """Verify POST /api/monitoring/run rejects empty table_ids when force_all=False."""
    # Empty list
    res = test_client.post("/api/monitoring/run", json={"force_all": False, "table_ids": []})
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert "table_ids must be provided" in res.json()["detail"]

    # Null list
    res_null = test_client.post("/api/monitoring/run", json={"force_all": False, "table_ids": None})
    assert res_null.status_code == status.HTTP_400_BAD_REQUEST
    assert "table_ids must be provided" in res_null.json()["detail"]


def test_selective_monitoring_service_executes_only_selected_tables(db_session: Session, sample_tables):
    """Verify MonitorService.run filters at query boundary to only selected tables."""
    from application import initialize_services
    t1 = sample_tables["t1"]
    t2 = sample_tables["t2"]
    t3 = sample_tables["t3"]

    svc = initialize_services(db_session)

    # Mock monitor_hbs_table to return success without network calls
    def mock_monitor(hbs_table, source, source_cache=None, **kwargs):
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

    with patch.object(svc, "monitor_hbs_table", side_effect=mock_monitor) as mock_exec:
        # Run only tables 1 and 3
        results = svc.run(force_all=False, table_ids=[t1.id, t3.id], bypass_lock=True)

        assert len(results) == 2
        executed_table_ids = [r.table_id for r in results]
        assert t1.id in executed_table_ids
        assert t3.id in executed_table_ids
        assert t2.id not in executed_table_ids
        assert mock_exec.call_count == 2


def test_hidden_table_can_be_manually_monitored(db_session: Session, sample_tables):
    """Verify that a hidden table is still monitorable when selectively chosen (hidden != disabled)."""
    from application import initialize_services
    t1 = sample_tables["t1"]
    t1.is_hidden = True
    db_session.commit()

    svc = initialize_services(db_session)

    def mock_monitor(hbs_table, source, source_cache=None, **kwargs):
        return MonitorResult(
            source=source,
            monitoring_history=None,
            comparison_result=None,
            notification_sent=False,
            status=MonitoringStatus.UPDATED,
            table_id=hbs_table.id,
            table_number=hbs_table.table_number,
            table_name=hbs_table.table_name,
        )

    with patch.object(svc, "monitor_hbs_table", side_effect=mock_monitor):
        results = svc.run(force_all=False, table_ids=[t1.id], bypass_lock=True)
        assert len(results) == 1
        assert results[0].table_number == "001"
        assert results[0].status == MonitoringStatus.UPDATED


def test_monitoring_run_selective_api_endpoint(test_client: TestClient, sample_tables):
    """Verify POST /api/monitoring/run endpoint with selective tables returns structured summary."""
    t1 = sample_tables["t1"]
    t3 = sample_tables["t3"]

    def mock_monitor(self, hbs_table, source, source_cache=None, **kwargs):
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

    with patch.object(MonitorService, "monitor_hbs_table", mock_monitor):
        res = test_client.post(
            "/api/monitoring/run",
            json={"force_all": False, "table_ids": [t1.id, t3.id], "background": False},
        )
        assert res.status_code == status.HTTP_200_OK
        data = res.json()
        assert data["evaluated_count"] == 2
        assert data["selected_count"] == 2
        assert data["successful_count"] == 2
        assert len(data["results"]) == 2
        returned_nums = [r["table_number"] for r in data["results"]]
        assert set(returned_nums) == {"001", "003"}


def test_production_http_client_import_resolution():
    """Verify ProductionHTTPClient is successfully imported in scrapers.source_access without NameError."""
    import scrapers.source_access as sa
    assert hasattr(sa, "ProductionHTTPClient")
    assert sa.ProductionHTTPClient is not None
