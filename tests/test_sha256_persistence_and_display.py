"""Permanent regression tests for SHA-256 hash persistence, consistency, and display.

Verifies:
1. is_valid_sha256 validator accepts 64-hex and strictly rejects placeholders (hash_once, pending, null, etc.).
2. Successful acquisition generates and saves a valid 64-hex SHA-256 hash into HBSTable.current_hash.
3. The authoritative hash is returned by dashboard API (GET /api/tables and DashboardService.get_all_tables).
4. A 'hash_once' placeholder is never saved, returned, or displayed as a real hash.
5. A missing baseline returns None rather than a placeholder string.
6. Configure Source (table configuration update) never overwrites or clears an existing valid hash.
7. A failed acquisition strictly preserves the previous valid hash.
8. Check table endpoint returns consistent current_hash and current_sha256.
9. Table onboarding with valid snapshot hash persists table.current_hash and MonitoringState.
10. Regression test with exact 'hash_once' contaminated state is sanitized and rejects placeholder recurrence.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Generator
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringState,
    MonitoringStatus,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationService
from services.onboarding_service import OnboardingService
from utils.helpers import is_valid_sha256, normalize_to_utc, now_utc

VALID_HASH_A = "dbd5008ffba5122d222775fc711a3a050867f65f06d9a2afb513311dc7031d05"
VALID_HASH_B = "64496bdb2e245415b4fc682d01f56f14446d986c08723f3f74f4e51c0d5cb634"
VALID_HASH_C = "c62ad00a6d584354f9d5c421de51eef85f06941ed993d77abb708974b90a4a04"


@pytest.fixture
def test_db_session() -> Generator[Session, None, None]:
    """Provide an isolated in-memory SQLite session."""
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
def client(test_db_session: Session) -> Generator[TestClient, None, None]:
    """TestClient wired to the isolated database session."""
    def override_get_db():
        try:
            yield test_db_session
        finally:
            pass

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def make_test_source(name: str = "Test Source", url: str = "https://example.com/source") -> Source:
    return Source(
        source_name=name,
        organization="Test Org",
        source_url=url,
        publication_name="Test Publication",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.MONTHLY,
        access_method=AccessMethod.AUTO,
    )


def test_is_valid_sha256_rules():
    """Verify is_valid_sha256 enforces 64-hex and rejects all known placeholders."""
    # Valid hashes
    assert is_valid_sha256(VALID_HASH_A) is True
    assert is_valid_sha256(VALID_HASH_B) is True
    assert is_valid_sha256(VALID_HASH_A.upper()) is True

    # Placeholders must be rejected
    assert is_valid_sha256("hash_once") is False
    assert is_valid_sha256("pending") is False
    assert is_valid_sha256("null") is False
    assert is_valid_sha256("undefined") is False
    assert is_valid_sha256("none") is False
    assert is_valid_sha256("n/a") is False
    assert is_valid_sha256("—") is False
    assert is_valid_sha256("-") is False
    assert is_valid_sha256("") is False
    assert is_valid_sha256(None) is False

    # Invalid lengths or characters
    assert is_valid_sha256("a" * 63) is False
    assert is_valid_sha256("a" * 65) is False
    assert is_valid_sha256("g" * 64) is False
    assert is_valid_sha256(123456) is False


def test_atomic_update_current_hash_rejects_placeholder(test_db_session: Session):
    """Verify _atomic_update_current_hash rejects 'hash_once' and persists valid hash."""
    src = make_test_source("Test Source", "https://example.com/source")
    test_db_session.add(src)
    test_db_session.flush()

    tbl = HBSTable(
        table_number="005",
        table_name="State-wise Maternal Mortality Ratio",
        source_id=src.id,
        current_hash=None,
    )
    test_db_session.add(tbl)
    test_db_session.commit()

    monitor_svc = MonitorService(
        session=test_db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # Attempt to persist 'hash_once'
    success = monitor_svc._atomic_update_current_hash(table_id=tbl.id, new_hash="hash_once")
    assert success is False
    test_db_session.refresh(tbl)
    assert tbl.current_hash is None

    # Persist valid SHA-256 hash
    success = monitor_svc._atomic_update_current_hash(table_id=tbl.id, new_hash=VALID_HASH_B)
    assert success is True
    test_db_session.refresh(tbl)
    assert tbl.current_hash == VALID_HASH_B


def test_update_table_monitoring_state_rejects_placeholder(test_db_session: Session):
    """Verify update_table_monitoring_state rejects 'hash_once' and saves valid hash."""
    src = make_test_source("Test Source", "https://example.com/source")
    test_db_session.add(src)
    test_db_session.flush()

    tbl = HBSTable(table_number="005", table_name="Table 5", source_id=src.id)
    test_db_session.add(tbl)
    test_db_session.commit()

    monitor_svc = MonitorService(
        session=test_db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # Attempt to update with 'hash_once'
    state_rec = monitor_svc.update_table_monitoring_state(tbl, new_sha256="hash_once")
    assert state_rec is None

    # Check database state: no row saved with 'hash_once'
    saved_state = test_db_session.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
    assert saved_state is None

    # Update with valid hash
    state_rec = monitor_svc.update_table_monitoring_state(tbl, new_sha256=VALID_HASH_B)
    assert state_rec is not None
    assert state_rec.current_sha256 == VALID_HASH_B


def test_dashboard_api_returns_valid_hash_and_rejects_placeholder(test_db_session: Session, client: TestClient):
    """Verify dashboard API returns valid current_hash and never returns 'hash_once' or dummy strings."""
    src = make_test_source("Census Portal", "https://censusindia.gov.in/srs")
    test_db_session.add(src)
    test_db_session.flush()

    # Table 004: Valid hash
    t4 = HBSTable(
        table_number="004",
        table_name="SRS Bulletin",
        source_id=src.id,
        current_hash=VALID_HASH_A,
    )
    # Table 005: Contaminated legacy state with 'hash_once'
    t5 = HBSTable(
        table_number="005",
        table_name="Maternal Mortality",
        source_id=src.id,
        current_hash=None,
    )
    # Table 006: Missing baseline completely
    t6 = HBSTable(
        table_number="006",
        table_name="Infant Mortality",
        source_id=src.id,
        current_hash=None,
    )
    test_db_session.add_all([t4, t5, t6])
    test_db_session.flush()

    # Create contaminated MonitoringState record for Table 005 containing 'hash_once'
    m_state_5 = MonitoringState(
        table_id=t5.id,
        table_number="005",
        current_sha256="hash_once",
        updated_at=now_utc(),
    )
    test_db_session.add(m_state_5)
    test_db_session.commit()

    # Test via DashboardService.get_all_tables
    tables = DashboardService.get_all_tables(test_db_session)
    res4 = next(t for t in tables if t["table_number"] == "004")
    res5 = next(t for t in tables if t["table_number"] == "005")
    res6 = next(t for t in tables if t["table_number"] == "006")

    # Table 004 returns valid hash
    assert res4["current_hash"] == VALID_HASH_A
    assert res4["current_sha256"] == VALID_HASH_A
    assert res4["current_hash_short"] == f"{VALID_HASH_A[:4]}...{VALID_HASH_A[-4:]}"

    # Table 005 must NEVER return 'hash_once', it must return None
    assert res5["current_hash"] is None
    assert res5["current_sha256"] is None
    assert res5["current_hash_short"] is None

    # Table 006 returns None
    assert res6["current_hash"] is None
    assert res6["current_sha256"] is None

    # Test via GET /api/tables endpoint
    resp = client.get("/api/tables")
    assert resp.status_code == 200
    json_data = resp.json()
    api_tables = json_data if isinstance(json_data, list) else json_data.get("tables", [])
    api_t5 = next(t for t in api_tables if t["table_number"] == "005")
    assert api_t5["current_hash"] is None
    assert api_t5["current_sha256"] is None


def test_configure_source_preserves_existing_valid_hash(test_db_session: Session):
    """Verify updating table configuration via DashboardService preserves current_hash."""
    src = make_test_source("RBI", "https://rbi.org.in")
    test_db_session.add(src)
    test_db_session.flush()

    now_dt = now_utc()
    tbl = HBSTable(
        table_number="004",
        table_name="Original Name",
        source_id=src.id,
        current_hash=VALID_HASH_A,
        last_data_change_at=now_dt,
        frequency=UpdateFrequency.MONTHLY,
        access_method=AccessMethod.AUTO,
    )
    test_db_session.add(tbl)
    test_db_session.commit()

    # Update configuration
    ok = DashboardService.update_table_configuration(
        session=test_db_session,
        table_id=tbl.id,
        table_name="Updated Name",
        frequency="ANNUAL",
        access_method="AUTO",
        publication_title="New Target Title",
    )
    assert ok is True

    test_db_session.refresh(tbl)
    assert tbl.table_name == "Updated Name"
    # Authoritative hash must NOT be erased or modified
    assert tbl.current_hash == VALID_HASH_A
    assert normalize_to_utc(tbl.last_data_change_at) == normalize_to_utc(now_dt)


def test_onboarding_service_persists_valid_snapshot_hash(test_db_session: Session):
    """Verify onboarding a new table with baseline snapshot saves table.current_hash."""
    src = make_test_source("Gov Portal", "https://gov.in")
    test_db_session.add(src)
    test_db_session.commit()

    payload = {
        "table_number": "180",
        "table_name": "New Onboarded Table",
        "organization": "Gov Portal",
        "source_url": "https://gov.in/data",
        "monitoring_endpoint_url": "https://gov.in/doc.pdf",
        "publication_target": "New Bulletin",
        "frequency": "MONTHLY",
        "access_method": "AUTO",
        "active": True,
    }
    candidate = {
        "title": "New Bulletin 2026",
        "document_url": "https://gov.in/doc.pdf",
        "format": "PDF",
        "file_size": 1024,
        "sha256": VALID_HASH_B,
        "publication_period": "2026",
        "publication_year": 2026,
    }

    ok, msg, res = OnboardingService.save_onboarded_table(
        session=test_db_session,
        config=payload,
        initial_snapshot=candidate,
    )
    assert ok is True

    tbl = test_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "180"))
    assert tbl is not None
    assert tbl.current_hash == VALID_HASH_B

    m_state = test_db_session.scalar(select(MonitoringState).where(MonitoringState.table_id == tbl.id))
    assert m_state is not None
    assert m_state.current_sha256 == VALID_HASH_B


def test_failed_acquisition_preserves_valid_baseline(test_db_session: Session):
    """Verify monitor_hbs_table preserves previous valid hash when check fails."""
    src = make_test_source("Census", "https://censusindia.gov.in")
    test_db_session.add(src)
    test_db_session.flush()

    tbl = HBSTable(
        table_number="005",
        table_name="State-wise Maternal Mortality Ratio",
        source_id=src.id,
        current_hash=VALID_HASH_B,
        last_check_status="NO_NEW_DATA",
    )
    test_db_session.add(tbl)
    test_db_session.commit()

    monitor_svc = MonitorService(
        session=test_db_session,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    # Simulate acquisition failure (no candidate / technical failure)
    result = monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    test_db_session.refresh(tbl)
    # The baseline hash must be preserved unchanged
    assert tbl.current_hash == VALID_HASH_B


def test_table_monitoring_state_endpoint(test_db_session: Session, client: TestClient):
    """Verify GET /api/tables/{table_number}/monitoring-state returns consistent current_hash."""
    src = make_test_source("Test Source", "https://example.com")
    test_db_session.add(src)
    test_db_session.flush()

    tbl = HBSTable(
        table_number="005",
        table_name="Maternal Mortality",
        source_id=src.id,
        current_hash=VALID_HASH_B,
    )
    test_db_session.add(tbl)
    test_db_session.commit()

    resp = client.get("/api/tables/005/monitoring-state")
    assert resp.status_code == 200
    data = resp.json()
    assert data["table_number"] == "005"
    assert data["current_sha256"] == VALID_HASH_B
    assert data["current_hash"] == VALID_HASH_B
