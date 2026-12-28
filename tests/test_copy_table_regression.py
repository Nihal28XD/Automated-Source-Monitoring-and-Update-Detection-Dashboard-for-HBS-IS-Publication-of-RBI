"""Regression tests for Copy Configuration From Existing Table feature.

Verifies:
1. GET /api/tables/{table_number}/copy-configuration returns all 12 reusable fields.
2. Form save with copied fields persists to database, preserving table identity, hash, and history.
3. Blank-Value Rule: selected empty source values clear destination fields in database.
4. Partial copy: only selected fields are copied; unselected fields remain intact.
5. Zero side-effects: no scraping, hash computation, notifications, or scheduler runs occur during copy or save.
6. Service-level DashboardService.copy_table_configuration handles blank values and all 12 fields cleanly.
"""

from __future__ import annotations

from datetime import datetime, timezone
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


@pytest.fixture
def regression_db_session() -> Generator[Session, None, None]:
    """Provide an in-memory SQLite session with all tables created."""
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
def regression_api_client(regression_db_session: Session) -> Generator[TestClient, None, None]:
    """FastAPI TestClient with overridden get_db dependency."""
    def override_get_db() -> Generator[Session, None, None]:
        yield regression_db_session

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    try:
        yield client
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def regression_tables(regression_db_session: Session) -> dict:
    """Set up Table 015 (source) and Table 017 (destination) with distinct configurations."""
    session = regression_db_session

    # Source 15
    src_15 = Source(
        source_name="RBI Handbook of Statistics",
        organization="Reserve Bank of India",
        source_url="https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy",
        publication_name="Handbook of Statistics on Indian Economy",
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        access_method=AccessMethod.API,
        api_url="https://api.rbi.org.in/v1/tables/15",
        api_parameters="format=json&unit=crore",
    )
    session.add(src_15)
    session.flush()

    # Table 015
    tbl_015 = HBSTable(
        table_number="015",
        table_name="Key Indicators of Developing Asian and Pacific Countries",
        source_id=src_15.id,
        monitoring_endpoint_url="https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy",
        access_method=AccessMethod.API,
        api_url="https://api.rbi.org.in/v1/tables/15",
        api_parameters="format=json&unit=crore",
        publication_name="Handbook of Statistics on Indian Economy",
        publication_section="Macroeconomic Aggregates",
        publication_target="Table 15",
        publication_variant="Annual Real GDP",
        publication_keywords="gdp, real, growth",
        publication_exclude_keywords="advance estimate",
        publication_type=PublicationType.EXCEL,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    session.add(tbl_015)
    session.flush()

    m_state_15 = MonitoringState(
        table_id=tbl_015.id,
        table_number="015",
        current_sha256="hash_015_abcdef",
    )
    session.add(m_state_15)

    # Source 17
    src_17 = Source(
        source_name="RBI Policy Rates",
        organization="Reserve Bank of India",
        source_url="https://rbi.org.in/old_source17",
        publication_name="Old Policy Publication",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        access_method=AccessMethod.HTML,
        api_url="https://api.rbi.org.in/v1/old_rates",
        api_parameters="old_param=1",
    )
    session.add(src_17)
    session.flush()

    # Table 017 (Destination)
    tbl_017 = HBSTable(
        table_number="017",
        table_name="Components of Gross Domestic Product",
        source_id=src_17.id,
        monitoring_endpoint_url="https://rbi.org.in/old_endpoint17",
        access_method=AccessMethod.HTML,
        api_url="https://api.rbi.org.in/v1/old_rates",
        api_parameters="old_param=1",
        publication_name="Old Policy Publication",
        publication_section="Old Section 17",
        publication_target="Old Target 17",
        publication_variant="Old Variant 17",
        publication_keywords="old_key1, old_key2",
        publication_exclude_keywords="old_exclude",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
        active=True,
    )
    session.add(tbl_017)
    session.flush()

    m_state_17 = MonitoringState(
        table_id=tbl_017.id,
        table_number="017",
        current_sha256="hash_017_123456",
    )
    session.add(m_state_17)

    # Add existing history & notification for Table 017 to verify preservation
    hist = MonitoringHistory(
        source_id=src_17.id,
        hbs_table_id=tbl_017.id,
        status=MonitoringStatus.NO_NEW_DATA,
        hash_value="hash_017_123456",
        detected_at=datetime(2026, 9, 8, 10, 0, 0, tzinfo=timezone.utc),
        latest_publication_title="Old 017 History Record",
    )
    notif = NotificationLog(
        source_id=src_17.id,
        hbs_table_id=tbl_017.id,
        notification_type=NotificationType.EMAIL,
        recipient="alerts@rbi.org.in",
        subject="Table 017 Initial Alert",
        delivery_status=DeliveryStatus.SENT,
        sent_at=datetime(2026, 9, 8, 10, 5, 0, tzinfo=timezone.utc),
    )
    session.add_all([hist, notif])
    session.commit()

    return {"src_15": src_15, "tbl_015": tbl_015, "src_17": src_17, "tbl_017": tbl_017}


def test_01_get_copy_configuration_endpoint_table_015(regression_api_client: TestClient, regression_tables: dict):
    """Test 1: Verify GET /api/tables/015/copy-configuration returns all 12 reusable fields."""
    response = regression_api_client.get("/api/tables/015/copy-configuration")
    assert response.status_code == 200
    data = response.json()

    # Source identity
    assert data["source_table_number"] == "015"
    assert data["source_table_name"] == "Key Indicators of Developing Asian and Pacific Countries"
    assert data["organization"] == "Reserve Bank of India"

    # All 12 configuration fields present and accurate
    assert data["source_url"] == "https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy"
    assert data["monitoring_endpoint_url"] == "https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy"
    assert data["access_method"] == "API"
    assert data["api_url"] == "https://api.rbi.org.in/v1/tables/15"
    assert data["api_parameters"] == "format=json&unit=crore"
    assert data["publication_heading"] == "Handbook of Statistics on Indian Economy"
    assert data["publication_name"] == "Handbook of Statistics on Indian Economy"
    assert data["publication_section"] == "Macroeconomic Aggregates"
    assert data["publication_target"] == "Table 15"
    assert data["publication_variant"] == "Annual Real GDP"
    assert data["publication_keywords"] == "gdp, real, growth"
    assert data["publication_exclude_keywords"] == "advance estimate"
    assert data["publication_type"] in ("Excel", "EXCEL")


def test_02_persist_copied_fields_preserves_table_identity_and_hash(
    regression_api_client: TestClient, regression_db_session: Session, regression_tables: dict
):
    """Test 2: Simulate saving copied configuration from 015 into 017 via PUT /api/tables/017.
    
    Verifies that configuration updates properly in the database while Table 017 identity,
    hash, and monitoring history are preserved intact.
    """
    # Destination Table 017 initial state
    m_state = regression_db_session.scalar(select(MonitoringState).where(MonitoringState.table_number == "017"))
    assert m_state.current_sha256 == "hash_017_123456"

    # Update Table 017 with copied fields from Table 015
    payload = {
        "table_name": "Components of Gross Domestic Product",  # Target identity preserved
        "organization": "Reserve Bank of India",
        "source_url": "https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy",
        "monitoring_endpoint_url": "https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy",
        "access_method": "API",
        "api_url": "https://api.rbi.org.in/v1/tables/15",
        "api_parameters": "format=json&unit=crore",
        "publication_heading": "Handbook of Statistics on Indian Economy",
        "publication_name": "Handbook of Statistics on Indian Economy",
        "publication_section": "Macroeconomic Aggregates",
        "publication_target": "Table 15",
        "publication_variant": "Annual Real GDP",
        "publication_keywords": "gdp, real, growth",
        "publication_exclude_keywords": "advance estimate",
        "publication_type": "Excel",
        "frequency": "ANNUAL",
        "active": True,
    }

    put_resp = regression_api_client.put("/api/tables/017", json=payload)
    assert put_resp.status_code == 200
    assert put_resp.json()["success"] is True

    # Re-query Table 017 from DB to verify persistence
    regression_db_session.expire_all()
    updated_017 = regression_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "017"))
    assert updated_017 is not None

    # Table identity preserved
    assert updated_017.table_number == "017"
    assert updated_017.table_name == "Components of Gross Domestic Product"

    # Hash and history preserved
    m_state_after = regression_db_session.scalar(select(MonitoringState).where(MonitoringState.table_number == "017"))
    assert m_state_after.current_sha256 == "hash_017_123456"

    hist_count = regression_db_session.scalar(
        select(func.count(MonitoringHistory.id)).where(MonitoringHistory.hbs_table_id == updated_017.id)
    )
    assert hist_count == 1

    # Copied configuration fields successfully persisted
    assert updated_017.source.source_url == "https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy"
    assert updated_017.monitoring_endpoint_url == "https://rbi.org.in/Scripts/AnnualPublications.aspx?head=Handbook of Statistics on Indian Economy"
    assert updated_017.api_url == "https://api.rbi.org.in/v1/tables/15"
    assert updated_017.api_parameters == "format=json&unit=crore"
    assert updated_017.publication_heading == "Handbook of Statistics on Indian Economy"
    assert updated_017.publication_section == "Macroeconomic Aggregates"
    assert updated_017.publication_target == "Table 15"
    assert updated_017.publication_variant == "Annual Real GDP"
    assert updated_017.publication_keywords == "gdp, real, growth"
    assert updated_017.publication_exclude_keywords == "advance estimate"
    assert updated_017.publication_type == PublicationType.EXCEL


def test_03_blank_value_rule_clears_destination_field(
    regression_api_client: TestClient, regression_db_session: Session, regression_tables: dict
):
    """Test 3: Blank-Value Rule.
    
    If a selected field is empty/blank in the source (e.g. publication_keywords="", api_parameters=""),
    the destination table's corresponding fields must be cleared to empty/null in the database,
    NOT retaining the previous old value.
    """
    updated_017 = regression_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "017"))
    assert updated_017.publication_keywords == "old_key1, old_key2"
    assert updated_017.api_parameters == "old_param=1"

    # Update with empty keywords, exclude keywords, variant, and api_parameters
    payload = {
        "table_name": updated_017.table_name,
        "organization": updated_017.source.organization,
        "source_url": updated_017.source.source_url,
        "monitoring_endpoint_url": updated_017.monitoring_endpoint_url,
        "access_method": "API",
        "api_url": updated_017.api_url,
        "api_parameters": "",  # Blank
        "publication_heading": updated_017.publication_heading,
        "publication_section": updated_017.publication_section,
        "publication_target": updated_017.publication_target,
        "publication_variant": "",  # Blank
        "publication_keywords": "",  # Blank
        "publication_exclude_keywords": "",  # Blank
        "publication_type": "Excel",
        "frequency": "ANNUAL",
        "active": True,
    }

    put_resp = regression_api_client.put("/api/tables/017", json=payload)
    assert put_resp.status_code == 200

    regression_db_session.expire_all()
    cleared_017 = regression_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "017"))

    # Destination fields must be cleared/empty
    assert cleared_017.publication_keywords in (None, "")
    assert cleared_017.publication_exclude_keywords in (None, "")
    assert cleared_017.publication_variant in (None, "")
    assert cleared_017.api_parameters in (None, "")

    # Non-cleared fields must remain populated
    assert cleared_017.publication_section == "Old Section 17"
    assert cleared_017.api_url == "https://api.rbi.org.in/v1/old_rates"


def test_04_partial_copy_unselected_fields_intact(
    regression_api_client: TestClient, regression_db_session: Session, regression_tables: dict
):
    """Test 4: Partial copy.
    
    When only a subset of fields is selected/modified, unselected fields retain their existing values.
    """
    tbl_017 = regression_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "017"))
    original_section = tbl_017.publication_section
    assert original_section == "Old Section 17"

    # Only modify api_url
    payload = {
        "table_name": tbl_017.table_name,
        "organization": tbl_017.source.organization,
        "source_url": tbl_017.source.source_url,
        "monitoring_endpoint_url": tbl_017.monitoring_endpoint_url,
        "access_method": "API",
        "api_url": "https://api.rbi.org.in/v2/new_custom_api",
        "publication_section": tbl_017.publication_section,  # Kept unchanged
        "publication_target": tbl_017.publication_target,
        "publication_type": "Excel",
        "frequency": "ANNUAL",
        "active": True,
    }

    put_resp = regression_api_client.put("/api/tables/017", json=payload)
    assert put_resp.status_code == 200

    regression_db_session.expire_all()
    re_queried = regression_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "017"))
    assert re_queried.api_url == "https://api.rbi.org.in/v2/new_custom_api"
    assert re_queried.publication_section == original_section


def test_05_no_side_effects_during_copy_and_update(
    regression_api_client: TestClient, regression_db_session: Session, regression_tables: dict
):
    """Test 5: Zero side-effects rule.
    
    No scraping, monitoring run, SHA-256 computation, email notifications,
    or scheduler triggers should be executed as a side-effect of copying or saving configuration.
    """
    # Count records prior to operations
    hist_count_before = regression_db_session.scalar(select(func.count(MonitoringHistory.id)))
    notif_count_before = regression_db_session.scalar(select(func.count(NotificationLog.id)))
    source_count_before = regression_db_session.scalar(select(func.count(Source.id)))
    tables_count_before = regression_db_session.scalar(select(func.count(HBSTable.id)))

    # Perform copy config fetch
    resp = regression_api_client.get("/api/tables/015/copy-configuration")
    assert resp.status_code == 200

    # Perform table update
    tbl_017 = regression_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "017"))
    payload = {
        "table_name": tbl_017.table_name,
        "organization": tbl_017.source.organization,
        "source_url": tbl_017.source.source_url,
        "monitoring_endpoint_url": tbl_017.monitoring_endpoint_url,
        "access_method": "API",
        "api_url": "https://api.rbi.org.in/v1/tables/15",
        "publication_type": "Excel",
        "frequency": "ANNUAL",
        "active": True,
    }
    put_resp = regression_api_client.put("/api/tables/017", json=payload)
    assert put_resp.status_code == 200

    # Counts must remain strictly identical
    hist_count_after = regression_db_session.scalar(select(func.count(MonitoringHistory.id)))
    notif_count_after = regression_db_session.scalar(select(func.count(NotificationLog.id)))
    source_count_after = regression_db_session.scalar(select(func.count(Source.id)))
    tables_count_after = regression_db_session.scalar(select(func.count(HBSTable.id)))

    assert hist_count_after == hist_count_before
    assert notif_count_after == notif_count_before
    assert source_count_after == source_count_before
    assert tables_count_after == tables_count_before


def test_06_dashboard_service_copy_table_configuration_blank_value_and_all_fields(
    regression_db_session: Session, regression_tables: dict
):
    """Test 6: Service-layer DashboardService.copy_table_configuration.
    
    Verifies that DashboardService.copy_table_configuration copies all 12 safe fields
    and properly clears target values when source has blank values for selected fields.
    """
    session = regression_db_session
    tbl_015 = regression_tables["tbl_015"]
    tbl_017 = regression_tables["tbl_017"]

    # Table 017 has existing publication_variant
    tbl_017.publication_variant = "Existing Target Variant"
    tbl_015.publication_variant = ""  # Source has blank variant
    session.commit()

    all_fields = list(DashboardService.SAFE_COPY_FIELD_KEYS)
    assert "source_url" not in all_fields
    assert "source_id" not in all_fields
    assert "dashboard_parameters" in all_fields
    assert "publication_heading" in all_fields
    assert "publication_variant" in all_fields

    result = DashboardService.copy_table_configuration(
        session=session,
        source_table_id=tbl_015.id,
        target_table_ids=[tbl_017.id],
        fields_to_copy=all_fields,
        overwrite_existing=True,
    )

    assert result["success"] is True
    assert result["updated_count"] == 1

    session.expire_all()
    tgt = session.scalar(select(HBSTable).where(HBSTable.id == tbl_017.id))

    # Table-scoped fields copied; Source record and target source_id preserved
    assert tgt.source_id == tbl_017.source_id
    assert tgt.monitoring_endpoint_url == tbl_015.monitoring_endpoint_url
    assert tgt.api_url == tbl_015.api_url
    assert tgt.api_parameters == tbl_015.api_parameters
    assert tgt.publication_heading == tbl_015.publication_heading
    assert tgt.publication_section == tbl_015.publication_section
    assert tgt.publication_target == tbl_015.publication_target

    # Blank-value rule cleared the target variant
    assert tgt.publication_variant in (None, "")

    # Table identity never copied
    assert tgt.table_number == "017"
    assert tgt.table_name == "Components of Gross Domestic Product"
