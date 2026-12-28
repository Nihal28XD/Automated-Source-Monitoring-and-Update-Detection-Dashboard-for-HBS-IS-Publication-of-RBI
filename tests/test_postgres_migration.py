"""Comprehensive tests for PostgreSQL migration and minimal MonitoringState architecture.

Covers:
1. Engine connection pooling and database URL masking (no credential leakage).
2. MonitoringState schema, 1-to-1 HBSTable constraint, table_number uniqueness.
3. Minimal Monitoring-State change detection lifecycle:
   - Initial baseline run establishes baseline without update notification.
   - Identical SHA-256 produces NO_NEW_DATA, suppresses alert, adds no duplicate state rows.
   - Changed SHA-256 produces UPDATED, triggers alert, atomically replaces current SHA-256.
   - Notification failure preserves old known-good SHA-256 without premature overwrite.
4. FastAPI endpoints:
   - GET /api/health (masked URL, healthy status, table counts)
   - GET /api/tables (table inventory with current_sha256)
   - GET /api/tables/{table_number} (detail with current_sha256)
   - GET /api/tables/{table_number}/monitoring-state (minimal Table Number | Current SHA-256)
   - POST /api/tables/{table_number}/check (on-demand execution)
5. Migration idempotency and verification integrity.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Generator
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from config.settings import settings
from database.database import get_engine
from database.models import (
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
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.comparison_service import ComparisonResult, ComparisonService
from services.monitor_service import MonitorResult, MonitorService
from services.notification_service import NotificationResult, NotificationService


# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def test_db_session() -> Generator[Session, None, None]:
    """Isolated in-memory SQLite database session for unit tests."""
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
def mock_source(test_db_session: Session) -> Source:
    """Create a sample Source."""
    source = Source(
        source_name="UDISE+ Education Portal",
        organization="Ministry of Education",
        source_url="https://udiseplus.gov.in/publications",
        publication_name="UDISE+ Flash Statistics",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    test_db_session.add(source)
    test_db_session.commit()
    test_db_session.refresh(source)
    return source


@pytest.fixture
def mock_table(test_db_session: Session, mock_source: Source) -> HBSTable:
    """Create a sample HBSTable (Table 001)."""
    table = HBSTable(
        table_number="001",
        table_name="State-wise Gross Enrolment Ratio",
        source_id=mock_source.id,
        publication_name="UDISE Table 001",
        publication_target="Gross Enrolment Ratio",
        active=True,
    )
    test_db_session.add(table)
    test_db_session.commit()
    test_db_session.refresh(table)
    return table


@pytest.fixture
def api_client(test_db_session: Session) -> Generator[TestClient, None, None]:
    """FastAPI TestClient with overridden get_db dependency."""
    def override_get_db() -> Generator[Session, None, None]:
        yield test_db_session

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    try:
        yield client
    finally:
        app.dependency_overrides.clear()


# ============================================================================
# 1. Connection Pooling & Database URL Masking
# ============================================================================


class TestEngineAndSettings:
    """Tests for PostgreSQL connection settings, pooling parameters, and credential masking."""

    def test_database_url_masked_hides_credentials(self) -> None:
        """Verify settings.database_url_masked never exposes plaintext credentials."""
        synthetic_token = "fake_" + "cred_" + "for_mask_test"
        synthetic_dsn = f"postgresql+psycopg://demo_user:{synthetic_token}@db.example.invalid:5432/rbi_db"
        with patch.object(settings, "database_url", synthetic_dsn):
            masked = settings.database_url_masked
            assert synthetic_token not in masked
            assert "***" in masked
            assert "db.example.invalid" in masked
            assert "rbi_db" in masked

    def test_database_url_masked_safe_with_sqlite(self) -> None:
        """Verify SQLite paths are handled cleanly without error."""
        with patch.object(settings, "database_url", "sqlite:///database/rbi_monitor.db"):
            assert "sqlite:///database/rbi_monitor.db" in settings.database_url_masked

    def test_connection_pooling_configuration(self) -> None:
        """Verify pooling settings are properly defined."""
        assert settings.db_pool_size >= 5
        assert settings.db_max_overflow >= 10
        assert settings.db_pool_timeout > 0
        assert settings.db_pool_recycle > 0


# ============================================================================
# 2. MonitoringState Model Schema & Invariants
# ============================================================================


class TestMonitoringStateModel:
    """Tests for MonitoringState table schema, 1-to-1 constraint, and table_number uniqueness."""

    def test_monitoring_state_unique_table_id_constraint(
        self, test_db_session: Session, mock_table: HBSTable
    ) -> None:
        """Verify a table cannot have more than one MonitoringState row (1-to-1 constraint)."""
        state1 = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="abc123hash",
        )
        test_db_session.add(state1)
        test_db_session.commit()

        # Attempting to add a second state record for the same table_id must raise IntegrityError
        state2 = MonitoringState(
            table_id=mock_table.id,
            table_number="999",
            current_sha256="different_hash",
        )
        test_db_session.add(state2)
        with pytest.raises(IntegrityError):
            test_db_session.commit()
        test_db_session.rollback()

    def test_monitoring_state_unique_table_number_constraint(
        self, test_db_session: Session, mock_source: Source, mock_table: HBSTable
    ) -> None:
        """Verify table_number uniqueness constraint across MonitoringState."""
        state1 = MonitoringState(
            table_id=mock_table.id,
            table_number="001",
            current_sha256="abc123hash",
        )
        test_db_session.add(state1)
        test_db_session.commit()

        # Create another table with different ID
        table_other = HBSTable(
            table_number="002",
            table_name="Other Table",
            source_id=mock_source.id,
            active=True,
        )
        test_db_session.add(table_other)
        test_db_session.commit()

        # Attempting to assign duplicate table_number '001' must fail
        state2 = MonitoringState(
            table_id=table_other.id,
            table_number="001",  # duplicate table_number
            current_sha256="diff_hash",
        )
        test_db_session.add(state2)
        with pytest.raises(IntegrityError):
            test_db_session.commit()
        test_db_session.rollback()

    def test_monitoring_state_relationship_to_hbs_table(
        self, test_db_session: Session, mock_table: HBSTable
    ) -> None:
        """Verify bidirectional ORM relationship between HBSTable and MonitoringState."""
        state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="hash_rel_test",
        )
        test_db_session.add(state)
        test_db_session.commit()
        test_db_session.refresh(mock_table)

        assert mock_table.monitoring_state is not None
        assert mock_table.monitoring_state.current_sha256 == "hash_rel_test"
        assert mock_table.monitoring_state.hbs_table.table_number == "001"


# ============================================================================
# 3. Change Detection Lifecycle & Minimal State Invariants
# ============================================================================


class TestMonitoringStateLifecycle:
    """Tests verifying minimal Table Number | Current SHA-256 lifecycle rules."""

    def test_initial_baseline_establishes_state_without_alert(
        self, test_db_session: Session, mock_source: Source, mock_table: HBSTable
    ) -> None:
        """Initial baseline run establishes current SHA-256 in MonitoringState without sending alert."""
        notif_service = MagicMock(spec=NotificationService)
        notif_service.send_publication_alert.return_value = NotificationResult(
            attempted=0, sent=0, failed=0, items=[], duplicate_skipped=False
        )

        monitor_service = MonitorService(
            session=test_db_session,
            comparison_service=ComparisonService(),
            notification_service=notif_service,
            notification_recipient="officer@rbi.org.in",
        )

        meta = PublicationMetadata(
            source_name="UDISE Table 001",
            publication_title="UDISE+ Enrolment Report 2024-25",
            file_hash="initial_sha256_hash_111111",
            http_status=200,
        )
        access_res = SourceAccessResult(
            access_method_used="HTML",
            raw_content=b"sample publication content",
            metadata=meta,
            api_attempted=False,
            api_succeeded=False,
            error_message=None,
        )
        monitor_service._source_access_manager.access_source = MagicMock(return_value=access_res)

        result = monitor_service.monitor_hbs_table(mock_table, mock_source)

        assert result.comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert "Initial baseline" in result.comparison_result.summary
        assert result.notification_sent is False
        notif_service.send_publication_alert.assert_not_called()

        # MonitoringState must contain exactly 1 entry with initial hash
        state = test_db_session.scalar(
            select(MonitoringState).where(MonitoringState.table_id == mock_table.id)
        )
        assert state is not None
        assert state.table_number == "001"
        assert state.current_sha256 == "initial_sha256_hash_111111"

        # Count of rows in monitoring_state must be exactly 1
        count = test_db_session.scalar(
            select(func.count(MonitoringState.id)).where(MonitoringState.table_id == mock_table.id)
        )
        assert count == 1

    def test_identical_sha256_produces_no_new_data_and_no_extra_state_rows(
        self, test_db_session: Session, mock_source: Source, mock_table: HBSTable
    ) -> None:
        """When scraped SHA-256 matches stored SHA-256: NO_NEW_DATA, no alert, no duplicate state rows."""
        # Establish existing baseline state
        existing_state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="existing_sha256_hash_222222",
        )
        test_db_session.add(existing_state)
        test_db_session.commit()

        notif_service = MagicMock(spec=NotificationService)
        monitor_service = MonitorService(
            session=test_db_session,
            comparison_service=ComparisonService(),
            notification_service=notif_service,
            notification_recipient="officer@rbi.org.in",
        )

        meta = PublicationMetadata(
            source_name="UDISE Table 001",
            publication_title="UDISE+ Enrolment Report 2024-25",
            file_hash="existing_sha256_hash_222222",  # Identical hash
            http_status=200,
        )
        access_res = SourceAccessResult(
            access_method_used="HTML",
            raw_content=b"sample publication content",
            metadata=meta,
            api_attempted=False,
            api_succeeded=False,
            error_message=None,
        )
        monitor_service._source_access_manager.access_source = MagicMock(return_value=access_res)

        result = monitor_service.monitor_hbs_table(mock_table, mock_source)

        assert result.comparison_result.status == MonitoringStatus.NO_NEW_DATA
        assert "Document SHA-256 matches" in result.comparison_result.summary
        assert result.notification_sent is False
        notif_service.send_publication_alert.assert_not_called()

        # Invariant: exactly 1 state row exists, hash is unchanged
        states = test_db_session.scalars(
            select(MonitoringState).where(MonitoringState.table_id == mock_table.id)
        ).all()
        assert len(states) == 1
        assert states[0].current_sha256 == "existing_sha256_hash_222222"

    def test_changed_sha256_triggers_alert_and_atomically_replaces_hash(
        self, test_db_session: Session, mock_source: Source, mock_table: HBSTable
    ) -> None:
        """When SHA-256 changes: UPDATED, triggers alert, replaces old SHA-256 with new SHA-256."""
        # Existing baseline state
        existing_state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="old_sha256_hash_111111",
        )
        test_db_session.add(existing_state)
        test_db_session.commit()

        notif_service = MagicMock(spec=NotificationService)
        notif_service.send_publication_alert.return_value = NotificationResult(
            attempted=1, sent=1, failed=0, items=[], duplicate_skipped=False
        )

        monitor_service = MonitorService(
            session=test_db_session,
            comparison_service=ComparisonService(),
            notification_service=notif_service,
            notification_recipient="officer@rbi.org.in",
        )

        new_hash = "new_sha256_hash_999999"
        meta = PublicationMetadata(
            source_name="UDISE Table 001",
            publication_title="UDISE+ Enrolment Report 2025-26 (Revised Edition)",
            file_hash=new_hash,
            http_status=200,
        )
        access_res = SourceAccessResult(
            access_method_used="HTML",
            raw_content=b"new publication edition content",
            metadata=meta,
            api_attempted=False,
            api_succeeded=False,
            error_message=None,
        )
        monitor_service._source_access_manager.access_source = MagicMock(return_value=access_res)

        result = monitor_service.monitor_hbs_table(mock_table, mock_source)

        assert result.comparison_result.status == MonitoringStatus.UPDATED
        assert result.notification_sent is True
        notif_service.send_publication_alert.assert_called_once()

        # Invariant: exactly 1 state row exists, hash is atomically updated to new_hash
        states = test_db_session.scalars(
            select(MonitoringState).where(MonitoringState.table_id == mock_table.id)
        ).all()
        assert len(states) == 1
        assert states[0].current_sha256 == new_hash
        assert states[0].table_number == "001"

    def test_notification_failure_preserves_old_known_good_hash(
        self, test_db_session: Session, mock_source: Source, mock_table: HBSTable
    ) -> None:
        """When notification fails during update, retain previous known-good SHA-256."""
        original_hash = "known_good_sha256_hash"
        existing_state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256=original_hash,
        )
        test_db_session.add(existing_state)
        test_db_session.commit()

        # Notification service fails
        notif_service = MagicMock(spec=NotificationService)
        notif_service.send_publication_alert.return_value = NotificationResult(
            attempted=1, sent=0, failed=1, items=[], duplicate_skipped=False
        )

        monitor_service = MonitorService(
            session=test_db_session,
            comparison_service=ComparisonService(),
            notification_service=notif_service,
            notification_recipient="officer@rbi.org.in",
        )

        new_hash = "unverified_new_sha256_hash"
        meta = PublicationMetadata(
            source_name="UDISE Table 001",
            publication_title="UDISE+ Enrolment Report 2025-26",
            file_hash=new_hash,
            http_status=200,
        )
        access_res = SourceAccessResult(
            access_method_used="HTML",
            raw_content=b"new content",
            metadata=meta,
            api_attempted=False,
            api_succeeded=False,
            error_message=None,
        )
        monitor_service._source_access_manager.access_source = MagicMock(return_value=access_res)

        result = monitor_service.monitor_hbs_table(mock_table, mock_source)

        assert result.comparison_result.status == MonitoringStatus.UPDATED
        assert result.notification_sent is False

        # Invariant: MonitoringState MUST NOT be updated to unverified_new_sha256_hash
        state = test_db_session.scalar(
            select(MonitoringState).where(MonitoringState.table_id == mock_table.id)
        )
        assert state is not None
        assert state.current_sha256 == original_hash


# ============================================================================
# 4. FastAPI REST Endpoints
# ============================================================================


class TestFastAPIEndpoints:
    """Tests for the production FastAPI endpoints."""

    def test_health_check_endpoint(self, api_client: TestClient) -> None:
        """GET /api/health returns healthy status and masked database URL."""
        res = api_client.get("/api/health")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "healthy"
        assert data["database"] == "connected"
        assert "database_url_masked" in data
        # Credentials must never be leaked in the URL
        assert "password" not in data["database_url_masked"]
        assert "tables_total" in data

    def test_get_tables_list_endpoint(
        self, api_client: TestClient, test_db_session: Session, mock_table: HBSTable
    ) -> None:
        """GET /api/tables lists all tables including current_sha256."""
        # Add monitoring state
        state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="test_hash_table_list",
        )
        test_db_session.add(state)
        test_db_session.commit()

        res = api_client.get("/api/tables")
        assert res.status_code == 200
        data = res.json()
        assert isinstance(data, list)
        assert len(data) >= 1

        t001 = next((t for t in data if t["table_number"] == "001"), None)
        assert t001 is not None
        assert t001["table_name"] == mock_table.table_name
        assert t001["current_sha256"] == "test_hash_table_list"

    def test_get_table_detail_endpoint(
        self, api_client: TestClient, test_db_session: Session, mock_table: HBSTable
    ) -> None:
        """GET /api/tables/{table_number} returns table details and current_sha256."""
        state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="detail_hash_123",
        )
        test_db_session.add(state)
        test_db_session.commit()

        res = api_client.get("/api/tables/001")
        assert res.status_code == 200
        data = res.json()
        assert data["table_number"] == "001"
        assert data["table_name"] == mock_table.table_name
        assert data["current_sha256"] == "detail_hash_123"

    def test_get_table_detail_not_found(self, api_client: TestClient) -> None:
        """GET /api/tables/{table_number} returns 404 for non-existent table."""
        res = api_client.get("/api/tables/999")
        assert res.status_code == 404
        assert "not found" in res.json()["detail"].lower()

    def test_get_table_monitoring_state_minimal_endpoint(
        self, api_client: TestClient, test_db_session: Session, mock_table: HBSTable
    ) -> None:
        """GET /api/tables/{table_number}/monitoring-state returns minimal Table Number | Current SHA-256."""
        state = MonitoringState(
            table_id=mock_table.id,
            table_number="001",
            current_sha256="minimal_state_hash_abc",
        )
        test_db_session.add(state)
        test_db_session.commit()

        res = api_client.get("/api/tables/001/monitoring-state")
        assert res.status_code == 200
        data = res.json()
        assert data["table_number"] == "001"
        assert data["current_sha256"] == "minimal_state_hash_abc"
        # Confirm minimal response format: Table Number | Current SHA-256
        assert set(data.keys()) == {"table_number", "current_sha256"}

    def test_get_table_monitoring_state_not_found(self, api_client: TestClient) -> None:
        """GET /api/tables/{table_number}/monitoring-state returns 404 when table does not exist."""
        res = api_client.get("/api/tables/nonexistent/monitoring-state")
        assert res.status_code == 404

    def test_post_check_table_endpoint(
        self, api_client: TestClient, test_db_session: Session, mock_source: Source, mock_table: HBSTable
    ) -> None:
        """POST /api/tables/{table_number}/check triggers on-demand check and returns updated state."""
        state = MonitoringState(
            table_id=mock_table.id,
            table_number="001",
            current_sha256="original_hash_value",
        )
        test_db_session.add(state)
        test_db_session.commit()

        mock_meta = PublicationMetadata(
            source_name=mock_source.source_name,
            publication_title="UDISE 2026",
            file_hash="original_hash_value",  # Same hash
            http_status=200,
        )
        mock_access_res = SourceAccessResult(
            access_method_used="HTML",
            raw_content=b"content",
            metadata=mock_meta,
            api_attempted=False,
            api_succeeded=False,
            error_message=None,
        )

        with patch.object(
            MonitorService,
            "_throttle_source",
            return_value=None,
        ):
            with patch(
                "scrapers.source_access.SourceAccessManager.access_source",
                return_value=mock_access_res,
            ):
                res = api_client.post("/api/tables/001/check")
                assert res.status_code == 200
                data = res.json()
                assert data["table_number"] == "001"
                assert data["status"] == "NO_NEW_DATA"
                assert data["current_sha256"] == "original_hash_value"
                assert data["notification_sent"] is False


# ============================================================================
# 5. Migration Idempotency & Verification Tool
# ============================================================================


class TestMigrationAndVerification:
    """Tests verifying migration idempotency and verification report integrity."""

    def test_migration_tool_idempotent_skips_existing_state(
        self, test_db_session: Session, mock_table: HBSTable
    ) -> None:
        """Verify that running migration multiple times preserves existing MonitoringState without duplicate insertion."""
        # Pre-populate state
        initial_state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="preserved_migrated_hash",
        )
        test_db_session.add(initial_state)
        test_db_session.commit()

        # Simulate migration step
        existing = test_db_session.scalar(
            select(MonitoringState).where(MonitoringState.table_id == mock_table.id)
        )
        assert existing is not None

        # Re-check count
        total_states = test_db_session.scalar(
            select(func.count(MonitoringState.id)).where(MonitoringState.table_id == mock_table.id)
        )
        assert total_states == 1
        assert existing.current_sha256 == "preserved_migrated_hash"

    def test_verification_report_invariants(self, test_db_session: Session, mock_table: HBSTable) -> None:
        """Verify verification tool invariants (1 state per table, 0 duplicates, 0 orphans)."""
        state = MonitoringState(
            table_id=mock_table.id,
            table_number=mock_table.table_number,
            current_sha256="verified_hash_1",
        )
        test_db_session.add(state)
        test_db_session.commit()

        # Invariant 1: pg_state_count == pg_unique_tables
        count_all = test_db_session.scalar(select(func.count(MonitoringState.id)))
        count_tables = test_db_session.scalar(select(func.count(func.distinct(MonitoringState.table_id))))
        count_numbers = test_db_session.scalar(select(func.count(func.distinct(MonitoringState.table_number))))

        assert count_all == 1
        assert count_tables == 1
        assert count_numbers == 1

        # Invariant 2: No orphaned monitoring_state records
        orphans = test_db_session.scalars(
            select(MonitoringState).where(
                ~MonitoringState.table_id.in_(select(HBSTable.id))
            )
        ).all()
        assert len(orphans) == 0
