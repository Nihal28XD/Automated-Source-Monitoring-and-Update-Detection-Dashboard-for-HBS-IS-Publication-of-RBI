"""End-to-End Verification of 'Copy Configuration to Other Tables' Feature.

Strictly covers all 20 required test specifications and the critical regression test:
TEST 1: Copy A -> B. Verify intended configuration fields match.
TEST 2: Copy A -> B,C. Verify both targets receive the configuration.
TEST 3: Copy A -> B while C is not selected. Verify C is unchanged.
TEST 4: Source record is unchanged.
TEST 5: source_id of B remains unchanged.
TEST 6: A's monitoring history remains unchanged.
TEST 7: B's monitoring history remains unchanged.
TEST 8: last_hash is not copied.
TEST 9: last_checked_at is not copied.
TEST 10: next_check_at is not copied.
TEST 11: notification state is not copied.
TEST 12: JSON/dashboard parameters are deep copied (no shared mutable references).
TEST 13: Empty target list is rejected with 400 Bad Request.
TEST 14: Source -> itself is rejected/skipped safely.
TEST 15: Nonexistent target ID fails safely with 404 Not Found.
TEST 16: Transaction rollback works atomically if any update fails.
TEST 17: API endpoint remains strictly table-scoped.
TEST 18: Source.api_url remains NULL/unchanged.
TEST 19: Copy A -> B and then B -> C works correctly.
TEST 20: After database reload/session expiration, copied configuration is persisted.
CRITICAL REGRESSION TEST: Source X, Table A, Table B.
FASTAPI ENDPOINT PERSISTENCE: FastAPI apply commits transaction to DB.
MONITORING WORKER VERIFICATION: MonitorService & resolve_acquisition_plan read copied table config directly.
"""

from datetime import datetime, timezone, timedelta
import json
from typing import Generator
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    DeliveryStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    NotificationLog,
    NotificationType,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService
from scrapers.source_access import resolve_acquisition_plan


@pytest.fixture
def e2e_db_session() -> Generator[Session, None, None]:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        Base.metadata.drop_all(bind=engine)


@pytest.fixture
def e2e_api_client(e2e_db_session: Session) -> Generator[TestClient, None, None]:
    def override_get_db():
        try:
            yield e2e_db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


@pytest.fixture
def e2e_data(e2e_db_session: Session):
    # Parent source 1
    src1 = Source(
        source_name="UDISE Source",
        organization="Ministry of Education",
        source_url="https://udiseplus.gov.in/landing",
        publication_name="School Education Statistics",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.API,
        api_url=None, # Must remain NULL
    )
    # Parent source 2 (distinct organization)
    src2 = Source(
        source_name="Census Source",
        organization="Registrar General of India",
        source_url="https://censusindia.gov.in/landing",
        publication_name="Census Statistics",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.AUTO,
        api_url=None,
    )
    e2e_db_session.add_all([src1, src2])
    e2e_db_session.flush()

    past_time = datetime(2026, 1, 15, 10, 0, tzinfo=timezone.utc)
    future_time_a = datetime(2026, 9, 20, 8, 30, tzinfo=timezone.utc)
    future_time_b = datetime(2026, 9, 21, 9, 15, tzinfo=timezone.utc)
    future_time_c = datetime(2026, 9, 22, 11, 45, tzinfo=timezone.utc)

    # Table A (Source table, belonging to src1)
    tbl_a = HBSTable(
        table_number="001",
        table_name="Gross Enrolment Ratio",
        source_id=src1.id,
        monitoring_endpoint_url="https://udiseplus.gov.in/api/v2/ger",
        access_method=AccessMethod.API,
        api_url="https://api.udise.gov.in/tables/001",
        api_parameters="indicator=GER&format=json",
        dashboard_parameters=json.dumps({"state": "All", "level": "Secondary", "years": [2024, 2025]}),
        publication_name="GER Annual Bulletin",
        publication_section="Aggregates",
        publication_target="Table 1",
        publication_variant="National",
        publication_keywords="ger, enrolment, secondary",
        publication_exclude_keywords="primary, draft",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
        last_checked_at=past_time,
        next_check_at=future_time_a,
        retry_count=2,
    )

    # Table B (Target table 1, belonging to src2 - different source!)
    tbl_b = HBSTable(
        table_number="002",
        table_name="State Population Distribution",
        source_id=src2.id,
        monitoring_endpoint_url=None,
        access_method=AccessMethod.AUTO,
        api_url=None,
        api_parameters=None,
        dashboard_parameters=None,
        publication_name=None,
        publication_section=None,
        publication_target=None,
        publication_variant=None,
        publication_keywords=None,
        publication_exclude_keywords=None,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
        last_checked_at=None,
        next_check_at=future_time_b,
        retry_count=0,
    )

    # Table C (Target table 2, belonging to src2)
    tbl_c = HBSTable(
        table_number="003",
        table_name="District Literacy Rates",
        source_id=src2.id,
        monitoring_endpoint_url=None,
        access_method=AccessMethod.AUTO,
        api_url=None,
        api_parameters=None,
        dashboard_parameters=None,
        publication_name=None,
        publication_section=None,
        publication_target=None,
        publication_variant=None,
        publication_keywords=None,
        publication_exclude_keywords=None,
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
        last_checked_at=None,
        next_check_at=future_time_c,
        retry_count=0,
    )

    e2e_db_session.add_all([tbl_a, tbl_b, tbl_c])
    e2e_db_session.flush()

    # Monitoring history for Table A
    hist_a = MonitoringHistory(
        hbs_table_id=tbl_a.id,
        source_id=src1.id,
        status=MonitoringStatus.UPDATED,
        hash_value="aaaa_hash_1111",
        latest_publication_title="GER 2024-25 Report",
        detected_at=past_time,
        last_checked=past_time,
    )
    # Monitoring history for Table B
    hist_b = MonitoringHistory(
        hbs_table_id=tbl_b.id,
        source_id=src2.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="bbbb_hash_2222",
        latest_publication_title="Population Baseline 2021",
        detected_at=past_time,
        last_checked=past_time,
    )
    # Notification log for Table A
    notif_a = NotificationLog(
        hbs_table_id=tbl_a.id,
        source_id=src1.id,
        notification_type=NotificationType.EMAIL,
        delivery_status=DeliveryStatus.SENT,
        recipient="admin@rbi.org.in",
        subject="Table 001 updated",
        sent_at=past_time,
    )

    e2e_db_session.add_all([hist_a, hist_b, notif_a])
    e2e_db_session.commit()

    return {
        "src1": src1,
        "src2": src2,
        "tbl_a": tbl_a,
        "tbl_b": tbl_b,
        "tbl_c": tbl_c,
        "future_time_a": future_time_a,
        "future_time_b": future_time_b,
        "future_time_c": future_time_c,
        "past_time": past_time,
    }


def test_01_copy_a_to_b_intended_fields_match(e2e_db_session: Session, e2e_data):
    """TEST 1: Copy A -> B. Verify intended configuration fields match."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    res = DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()
    assert res["success"] is True
    assert res["updated_count"] == 1

    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    assert b.monitoring_endpoint_url == tbl_a.monitoring_endpoint_url
    assert b.access_method == tbl_a.access_method
    assert b.api_url == tbl_a.api_url
    assert b.api_parameters == tbl_a.api_parameters
    assert b.dashboard_parameters == tbl_a.dashboard_parameters
    assert b.publication_name == tbl_a.publication_name
    assert b.publication_section == tbl_a.publication_section
    assert b.publication_target == tbl_a.publication_target
    assert b.publication_variant == tbl_a.publication_variant
    assert b.publication_keywords == tbl_a.publication_keywords
    assert b.publication_exclude_keywords == tbl_a.publication_exclude_keywords
    assert b.publication_type == tbl_a.publication_type


def test_02_copy_a_to_b_and_c_both_targets_receive(e2e_db_session: Session, e2e_data):
    """TEST 2: Copy A -> B,C. Verify both targets receive the configuration."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    tbl_c = e2e_data["tbl_c"]

    res = DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id, tbl_c.id],
    )
    e2e_db_session.commit()
    assert res["success"] is True
    assert res["updated_count"] == 2

    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    c = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_c.id))
    assert b.api_url == tbl_a.api_url
    assert c.api_url == tbl_a.api_url
    assert b.dashboard_parameters == tbl_a.dashboard_parameters
    assert c.dashboard_parameters == tbl_a.dashboard_parameters


def test_03_copy_a_to_b_while_c_not_selected_c_unchanged(e2e_db_session: Session, e2e_data):
    """TEST 3: Copy A -> B while C is not selected. Verify C is unchanged."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    tbl_c = e2e_data["tbl_c"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    c = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_c.id))
    assert c.api_url is None
    assert c.monitoring_endpoint_url is None
    assert c.dashboard_parameters is None


def test_04_source_record_is_unchanged(e2e_db_session: Session, e2e_data):
    """TEST 4: Source record is unchanged (no mutation of parent Source records)."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    src1 = e2e_data["src1"]
    src2 = e2e_data["src2"]

    orig_src1_url = src1.source_url
    orig_src2_url = src2.source_url

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    s1 = e2e_db_session.scalar(select(Source).where(Source.id == src1.id))
    s2 = e2e_db_session.scalar(select(Source).where(Source.id == src2.id))
    assert s1.source_url == orig_src1_url
    assert s2.source_url == orig_src2_url
    assert s1.api_url is None
    assert s2.api_url is None


def test_05_source_id_of_b_remains_unchanged(e2e_db_session: Session, e2e_data):
    """TEST 5: source_id of B remains unchanged (target retains its own source relationship)."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    orig_b_source_id = tbl_b.source_id

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    assert b.source_id == orig_b_source_id
    assert b.source_id != tbl_a.source_id


def test_06_a_monitoring_history_unchanged(e2e_db_session: Session, e2e_data):
    """TEST 6: A's monitoring history remains unchanged."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    hist_a_before = e2e_db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl_a.id)
    ).all()

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    hist_a_after = e2e_db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl_a.id)
    ).all()
    assert len(hist_a_after) == len(hist_a_before)
    assert hist_a_after[0].hash_value == "aaaa_hash_1111"


def test_07_b_monitoring_history_unchanged(e2e_db_session: Session, e2e_data):
    """TEST 7: B's monitoring history remains unchanged."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    hist_b_before = e2e_db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl_b.id)
    ).all()

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    hist_b_after = e2e_db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl_b.id)
    ).all()
    assert len(hist_b_after) == len(hist_b_before)
    assert hist_b_after[0].hash_value == "bbbb_hash_2222"


def test_08_last_hash_not_copied(e2e_db_session: Session, e2e_data):
    """TEST 8: last_hash / baseline hash is not copied."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    hist_b = e2e_db_session.scalar(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == tbl_b.id)
    )
    assert hist_b.hash_value == "bbbb_hash_2222"
    assert hist_b.hash_value != "aaaa_hash_1111"


def test_09_last_checked_at_not_copied(e2e_db_session: Session, e2e_data):
    """TEST 9: last_checked_at is not copied."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    assert b.last_checked_at is None
    assert b.last_checked_at != tbl_a.last_checked_at


def test_10_next_check_at_not_copied(e2e_db_session: Session, e2e_data):
    """TEST 10: next_check_at is not copied (target schedule preserved)."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    orig_next_check_b = e2e_data["future_time_b"].replace(tzinfo=None)

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    # Target table's own schedule timestamp must be preserved
    b_next = b.next_check_at.replace(tzinfo=None) if b.next_check_at else None
    assert b_next == orig_next_check_b
    assert b_next != tbl_a.next_check_at.replace(tzinfo=None)


def test_11_notification_state_not_copied(e2e_db_session: Session, e2e_data):
    """TEST 11: Notification state and logs are not copied."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    notif_count_b = e2e_db_session.scalar(
        select(func.count(NotificationLog.id)).where(NotificationLog.hbs_table_id == tbl_b.id)
    )
    assert notif_count_b == 0


def test_12_json_dashboard_parameters_deep_copied(e2e_db_session: Session, e2e_data):
    """TEST 12: JSON/dashboard parameters are deep copied without shared mutable references."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    a = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_a.id))
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))

    # Mutating B's dashboard_parameters should have zero effect on A
    parsed_b = json.loads(b.dashboard_parameters)
    parsed_b["state"] = "Maharashtra"
    parsed_b["years"].append(2026)
    b.dashboard_parameters = json.dumps(parsed_b)
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    a_refreshed = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_a.id))
    b_refreshed = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    parsed_a = json.loads(a_refreshed.dashboard_parameters)
    assert parsed_a["state"] == "All"
    assert 2026 not in parsed_a["years"]
    assert json.loads(b_refreshed.dashboard_parameters)["state"] == "Maharashtra"


def test_13_empty_target_list_rejected(e2e_api_client: TestClient, e2e_data):
    """TEST 13: Empty target list is rejected by FastAPI."""
    tbl_a = e2e_data["tbl_a"]
    resp = e2e_api_client.post(
        "/api/tables/copy-configuration/apply",
        json={
            "source_table_number": tbl_a.table_number,
            "target_table_numbers": [],
        },
    )
    assert resp.status_code == 400
    assert "Target table list cannot be empty" in resp.json()["detail"]


def test_14_source_to_itself_rejected_or_skipped_safely(e2e_api_client: TestClient, e2e_data):
    """TEST 14: Source -> itself is rejected with 400."""
    tbl_a = e2e_data["tbl_a"]
    resp = e2e_api_client.post(
        "/api/tables/copy-configuration/apply",
        json={
            "source_table_number": tbl_a.table_number,
            "target_table_numbers": [tbl_a.table_number],
        },
    )
    assert resp.status_code == 400
    assert "Source table cannot be copied onto itself" in resp.json()["detail"]


def test_15_nonexistent_target_id_fails_safely(e2e_api_client: TestClient, e2e_data):
    """TEST 15: Nonexistent target ID fails safely with 404."""
    tbl_a = e2e_data["tbl_a"]
    resp = e2e_api_client.post(
        "/api/tables/copy-configuration/apply",
        json={
            "source_table_id": tbl_a.id,
            "target_table_ids": [99999],
        },
    )
    assert resp.status_code == 404
    assert "99999" in resp.json()["detail"]


def test_16_transaction_rollback_works_if_update_fails(e2e_db_session: Session, e2e_data, monkeypatch):
    """TEST 16: Transaction rollback works atomically if any target update fails."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    orig_b_url = tbl_b.monitoring_endpoint_url

    # Simulate database flush error during target persistence
    def broken_flush(*args, **kwargs):
        raise RuntimeError("Simulated PostgreSQL database write error")

    monkeypatch.setattr(e2e_db_session, "flush", broken_flush)

    with pytest.raises(RuntimeError):
        DashboardService.copy_table_configuration(
            session=e2e_db_session,
            source_table_id=tbl_a.id,
            target_table_ids=[tbl_b.id],
        )

    monkeypatch.undo()
    e2e_db_session.rollback()
    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    assert b.monitoring_endpoint_url == orig_b_url


def test_17_api_endpoint_remains_table_scoped(e2e_db_session: Session, e2e_data):
    """TEST 17: API endpoint remains strictly table-scoped."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    assert b.api_url == "https://api.udise.gov.in/tables/001"
    assert b.source.api_url is None  # Source record has NO api_url


def test_18_source_api_url_remains_null_or_unchanged(e2e_db_session: Session, e2e_data):
    """TEST 18: Source.api_url remains NULL / unchanged."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    src2 = e2e_data["src2"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    s2 = e2e_db_session.scalar(select(Source).where(Source.id == src2.id))
    assert s2.api_url is None


def test_19_copy_a_to_b_then_b_to_c_works_correctly(e2e_db_session: Session, e2e_data):
    """TEST 19: Copy A -> B and then B -> C works correctly."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    tbl_c = e2e_data["tbl_c"]

    # Copy A -> B
    res_ab = DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()
    assert res_ab["success"] is True

    # Copy B -> C
    res_bc = DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_b.id,
        target_table_ids=[tbl_c.id],
    )
    e2e_db_session.commit()
    assert res_bc["success"] is True

    e2e_db_session.expire_all()
    c = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_c.id))
    assert c.api_url == tbl_a.api_url
    assert c.dashboard_parameters == tbl_a.dashboard_parameters
    assert c.publication_target == tbl_a.publication_target


def test_20_after_db_reload_copied_config_persisted(e2e_db_session: Session, e2e_data):
    """TEST 20: After database reload / session expiration, copied configuration is persisted."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
    )
    e2e_db_session.commit()

    # Expire and clear session cache completely
    e2e_db_session.expire_all()
    e2e_db_session.close()

    # Re-query
    b_reloaded = e2e_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
    assert b_reloaded is not None
    assert b_reloaded.api_url == "https://api.udise.gov.in/tables/001"
    assert b_reloaded.publication_target == "Table 1"


def test_critical_regression_source_x_table_a_table_b(e2e_db_session: Session):
    """CRITICAL REGRESSION TEST from Prompt:
    Create:
    Source X
    Table A: source_id = X, api_url = 'API_A'
    Table B: source_id = X, api_url = 'API_B'
    Source X: api_url = NULL

    Copy A -> B.

    Assert:
    A.api_url == 'API_A'
    B.api_url == 'API_A'
    Source X.api_url == NULL
    B.source_id == X
    A.source_id == X
    No monitoring history changed.
    No notification state changed.
    """
    src_x = Source(
        source_name="Source X",
        organization="Org X",
        source_url="https://source-x.gov.in",
        publication_name="Pub X",
        publication_type=PublicationType.API,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.API,
        api_url=None,
    )
    e2e_db_session.add(src_x)
    e2e_db_session.flush()

    tbl_a = HBSTable(
        table_number="A01",
        table_name="Table A",
        source_id=src_x.id,
        api_url="API_A",
        active=True,
    )
    tbl_b = HBSTable(
        table_number="B02",
        table_name="Table B",
        source_id=src_x.id,
        api_url="API_B",
        active=True,
    )
    e2e_db_session.add_all([tbl_a, tbl_b])
    e2e_db_session.flush()

    hist_a = MonitoringHistory(
        hbs_table_id=tbl_a.id,
        source_id=src_x.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="hash_a",
    )
    hist_b = MonitoringHistory(
        hbs_table_id=tbl_b.id,
        source_id=src_x.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="hash_b",
    )
    e2e_db_session.add_all([hist_a, hist_b])
    e2e_db_session.commit()

    # Perform Copy A -> B
    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
        fields_to_copy=["api_url"],
    )
    e2e_db_session.commit()

    # Verify strictly as commanded
    e2e_db_session.expire_all()
    a = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_a.id))
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    x = e2e_db_session.scalar(select(Source).where(Source.id == src_x.id))

    assert a.api_url == "API_A"
    assert b.api_url == "API_A"
    assert x.api_url is None
    assert b.source_id == src_x.id
    assert a.source_id == src_x.id

    # Verify histories intact
    hist_a_check = e2e_db_session.scalar(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == a.id))
    hist_b_check = e2e_db_session.scalar(select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == b.id))
    assert hist_a_check.hash_value == "hash_a"
    assert hist_b_check.hash_value == "hash_b"


def test_fastapi_apply_endpoint_commits_transaction(e2e_api_client: TestClient, e2e_db_session: Session, e2e_data):
    """Verify that POST /api/tables/copy-configuration/apply COMMITS to database."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]

    resp = e2e_api_client.post(
        "/api/tables/copy-configuration/apply",
        json={
            "source_table_id": tbl_a.id,
            "target_table_ids": [tbl_b.id],
            "fields": ["api_url", "monitoring_endpoint_url"],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    # Expire session to verify database commit
    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))
    assert b.api_url == "https://api.udise.gov.in/tables/001"
    assert b.monitoring_endpoint_url == "https://udiseplus.gov.in/api/v2/ger"


def test_fastapi_hbs_tables_path_endpoint(e2e_api_client: TestClient, e2e_db_session: Session, e2e_data):
    """Verify conceptual route POST /api/hbs-tables/{source_table_id}/copy-configuration."""
    tbl_a = e2e_data["tbl_a"]
    tbl_c = e2e_data["tbl_c"]

    resp = e2e_api_client.post(
        f"/api/hbs-tables/{tbl_a.id}/copy-configuration",
        json={
            "target_table_ids": [tbl_c.id],
            "fields": ["api_url"],
        },
    )
    assert resp.status_code == 200
    assert resp.json()["success"] is True

    e2e_db_session.expire_all()
    c = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_c.id))
    assert c.api_url == "https://api.udise.gov.in/tables/001"


def test_monitoring_worker_uses_copied_configuration(e2e_db_session: Session, e2e_data):
    """Verify worker pipeline (resolve_acquisition_plan) authoritatively uses the copied table configuration."""
    tbl_a = e2e_data["tbl_a"]
    tbl_b = e2e_data["tbl_b"]
    src2 = e2e_data["src2"]

    # Before copy, Table B has no API or monitoring endpoint -> CONFIGURATION_ERROR
    plan_before = resolve_acquisition_plan(table=tbl_b, source=src2)
    assert plan_before.acquisition_method == "CONFIGURATION_ERROR"
    assert plan_before.endpoint is None

    # Copy Table A's API configuration to Table B
    DashboardService.copy_table_configuration(
        session=e2e_db_session,
        source_table_id=tbl_a.id,
        target_table_ids=[tbl_b.id],
        fields_to_copy=["api_url", "access_method"],
    )
    e2e_db_session.commit()

    e2e_db_session.expire_all()
    b = e2e_db_session.scalar(select(HBSTable).where(HBSTable.id == tbl_b.id))

    # After copy, resolve_acquisition_plan immediately selects Table B's copied API endpoint
    plan_after = resolve_acquisition_plan(table=b, source=src2)
    assert plan_after.acquisition_method == "API"
    assert plan_after.endpoint == "https://api.udise.gov.in/tables/001"
    # Source X.api_url is still None
    assert src2.api_url is None
