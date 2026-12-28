"""Comprehensive test suite verifying that ALL configured tables use AUTO as default acquisition override.

Requirements tested:
1. All existing configured tables in the database use AUTO as their acquisition override.
2. Newly created tables default to AUTO without requiring manual source-type configuration.
3. Explicit manual overrides (e.g. INTERACTIVE_DASHBOARD, PDF, API) are preserved and not silently overwritten.
4. AUTO mode determines the runtime acquisition method (API, HTML, BROWSER) based on observed behavior
   and records the actual method in the check result while keeping configuration set to AUTO.
5. Failed source diagnostics and Playwright browser errors are reported clearly without hiding errors,
   while preserving the last known good publication baseline.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from typing import Any, Dict, Optional
from unittest.mock import MagicMock, Mock, patch

import pytest
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.orm import Session, sessionmaker

from backend.schemas import TableCreateRequest, TableUpdateRequest
from database.database import get_engine, session_scope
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
    normalize_publication_type,
)
from scrapers.auto_scraper import AutoScraper
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorResult, MonitorService
from utils.helpers import calculate_sha256


@pytest.fixture
def test_db_session() -> Session:
    """Create an isolated SQLite database session with migrated schema."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS schema_migration_markers (
                marker VARCHAR(100) PRIMARY KEY,
                applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """))
        conn.commit()
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()


def test_database_all_configured_tables_use_auto_override():
    """Verify that in the active database, all configured tables have AUTO override."""
    with session_scope() as session:
        tables = session.query(HBSTable).all()
        assert len(tables) > 0, "Database should contain configured tables."
        
        non_auto_pub = [t.table_number for t in tables if t.publication_type != PublicationType.AUTO]
        non_auto_acc = [t.table_number for t in tables if t.access_method != AccessMethod.AUTO]

        assert len(non_auto_pub) == 0, f"Tables with non-AUTO publication_type: {non_auto_pub}"
        assert len(non_auto_acc) == 0, f"Tables with non-AUTO access_method: {non_auto_acc}"

        # Verify sources as well
        sources = session.query(Source).all()
        assert len(sources) > 0, "Database should contain sources."
        non_auto_src_pub = [s.id for s in sources if s.publication_type != PublicationType.AUTO]
        non_auto_src_acc = [s.id for s in sources if s.access_method != AccessMethod.AUTO]

        assert len(non_auto_src_pub) == 0, f"Sources with non-AUTO publication_type: {non_auto_src_pub}"
        assert len(non_auto_src_acc) == 0, f"Sources with non-AUTO access_method: {non_auto_src_acc}"


def test_newly_created_tables_default_to_auto(test_db_session: Session):
    """Verify that new tables default to AUTO without user configuring a source type."""
    # 1. Test via ORM Model default
    src = Source(
        source_name="Test Source",
        organization="Test Org",
        source_url="https://example.gov.in/data",
        publication_name="Test Publication",
        frequency=UpdateFrequency.DAILY,
    )
    test_db_session.add(src)
    test_db_session.flush()

    assert src.publication_type == PublicationType.AUTO
    assert src.access_method == AccessMethod.AUTO

    tbl = HBSTable(
        table_number="NEW_TBL_001",
        table_name="New Automatic Table",
        source_id=src.id,
    )
    test_db_session.add(tbl)
    test_db_session.flush()

    assert tbl.publication_type == PublicationType.AUTO
    assert tbl.access_method == AccessMethod.AUTO
    assert tbl.target_type == "AUTO"

    # 2. Test via DashboardService.add_new_table without publication_type parameter
    ok, msg = DashboardService.add_new_table(
        session=test_db_session,
        table_number="NEW_TBL_002",
        table_name="Second Automatic Table",
        organization="Test Org",
        source_url="https://example.gov.in/data2",
        monitoring_endpoint_url="https://example.gov.in/data2",
    )
    assert ok is True
    created_tbl = test_db_session.scalar(select(HBSTable).where(HBSTable.table_number == "NEW_TBL_002"))
    assert created_tbl is not None
    assert created_tbl.publication_type == PublicationType.AUTO
    assert created_tbl.access_method == AccessMethod.AUTO
    assert created_tbl.target_type == "AUTO"

    # 3. Test via TableCreateRequest schema default
    req = TableCreateRequest(
        table_number="NEW_TBL_003",
        table_name="Third Automatic Table",
        organization="Test Org",
        source_url="https://example.gov.in/data3",
    )
    assert req.publication_type == "AUTO"
    assert req.access_method == "AUTO"
    assert req.target_type in (None, "AUTO")


def test_explicit_manual_overrides_preserved(test_db_session: Session):
    """Verify that manually selected overrides are preserved and not silently overwritten."""
    src = Source(
        source_name="Test Org Source",
        organization="Test Org",
        source_url="https://example.gov.in/portal",
        publication_name="Portal Publications",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.MONTHLY,
    )
    test_db_session.add(src)
    test_db_session.flush()

    # User explicitly configures table with INTERACTIVE_DASHBOARD override
    tbl_dash = HBSTable(
        table_number="DASH_TBL_001",
        table_name="Interactive Dashboard Table",
        source_id=src.id,
        publication_type=PublicationType.INTERACTIVE_DASHBOARD,
        access_method=AccessMethod.DASHBOARD,
    )
    test_db_session.add(tbl_dash)
    test_db_session.flush()

    assert tbl_dash.publication_type == PublicationType.INTERACTIVE_DASHBOARD
    assert tbl_dash.access_method == AccessMethod.DASHBOARD
    assert tbl_dash.target_type == "DASHBOARD"

    # User explicitly configures table with PDF override
    tbl_pdf = HBSTable(
        table_number="PDF_TBL_001",
        table_name="Direct PDF Table",
        source_id=src.id,
        publication_type=PublicationType.PDF,
        access_method=AccessMethod.HTML,
    )
    test_db_session.add(tbl_pdf)
    test_db_session.flush()

    assert tbl_pdf.publication_type == PublicationType.PDF
    assert tbl_pdf.access_method == AccessMethod.HTML
    assert tbl_pdf.target_type == "DOCUMENT"

    # Verify update_table_configuration respects manual override update
    DashboardService.update_table_configuration(
        session=test_db_session,
        table_id=tbl_pdf.id,
        table_name="Direct PDF Table Updated",
        frequency="MONTHLY",
        access_method="API",
        api_url="https://example.gov.in/api/v1/pdf",
        expected_release_month=0,
        expected_release_day=0,
        active=True,
        publication_type="API",
    )
    test_db_session.refresh(tbl_pdf)
    assert tbl_pdf.publication_type == PublicationType.API
    assert tbl_pdf.access_method == AccessMethod.API
    assert tbl_pdf.target_type == "API"


def test_auto_runtime_selection_and_result_recording(test_db_session: Session):
    """Verify that configuration remains AUTO, while check result records actual successful method."""
    src = Source(
        source_name="Gov Source",
        organization="Gov Org",
        source_url="https://example.gov.in/bulletin",
        publication_name="Sample Bulletin",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.MONTHLY,
    )
    test_db_session.add(src)
    test_db_session.flush()

    tbl = HBSTable(
        table_number="AUTO_001",
        table_name="Sample Bulletin Table",
        source_id=src.id,
        monitoring_endpoint_url="https://example.gov.in/bulletin",
        publication_target="Sample Bulletin",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
    )
    test_db_session.add(tbl)
    test_db_session.flush()

    # Configuration is AUTO
    assert tbl.publication_type == PublicationType.AUTO
    assert tbl.access_method == AccessMethod.AUTO

    # 1. Runtime Scenario: Playwright/Browser was required and succeeded
    mock_browser_metadata = PublicationMetadata(
        source_name="Gov Source",
        publication_title="Sample Bulletin 2024",
        publication_url="https://example.gov.in/bulletin",
        document_url="https://example.gov.in/bulletin/2024.pdf",
        file_hash="abc123hash",
        file_size=102400,
        artifact_type="PDF",
        http_status=200,
        discovery_method="BROWSER",
        acquisition_mode="BROWSER",
    )
    mock_auto_scraper = Mock(spec=AutoScraper)
    mock_auto_scraper.fetch.return_value = b"%PDF-1.7" + (b"X" * 1024)
    mock_auto_scraper.extract_metadata.return_value = mock_browser_metadata
    mock_auto_scraper.validate.return_value = True
    mock_auto_scraper.successful_acquisition_method = "BROWSER"
    mock_auto_scraper.diagnostic_reason = "Acquired via Playwright browser automation."

    manager = SourceAccessManager()
    with patch.object(manager.scraper_factory, "get_scraper", return_value=mock_auto_scraper):
        result: SourceAccessResult = manager.access_source(src, hbs_table=tbl)

        # The check result accurately records BROWSER (never misreported as HTML)
        assert result.access_method_used == "BROWSER"
        assert result.metadata.discovery_method == "BROWSER"
        assert "Playwright" in (result.metadata.remarks or "") or "Playwright" in (result.metadata.acquisition_mode or "") or result.metadata.discovery_method == "BROWSER"

        # But the table configuration in database is STILL AUTO!
        test_db_session.refresh(tbl)
        assert tbl.publication_type == PublicationType.AUTO
        assert tbl.access_method == AccessMethod.AUTO


def test_failed_source_diagnostics_and_baseline_preservation_under_auto(test_db_session: Session):
    """Verify that failure under AUTO reports error clearly and preserves last known good baseline."""
    initial_hash = "1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff"
    src = Source(
        source_name="Health Source",
        organization="MoHFW",
        source_url="https://example.gov.in/health",
        publication_name="Health Bulletin",
        publication_type=PublicationType.AUTO,
        frequency=UpdateFrequency.DAILY,
    )
    test_db_session.add(src)
    test_db_session.flush()

    tbl = HBSTable(
        table_number="FAIL_001",
        table_name="Health Statistics Table",
        source_id=src.id,
        monitoring_endpoint_url="https://example.gov.in/health",
        publication_type=PublicationType.AUTO,
        access_method=AccessMethod.AUTO,
    )
    test_db_session.add(tbl)
    test_db_session.flush()

    # Pre-existing valid baseline state
    init_state = MonitoringState(
        table_id=tbl.id,
        table_number="FAIL_001",
        current_sha256=initial_hash,
    )
    test_db_session.add(init_state)
    test_db_session.commit()

    # Simulate Playwright browser launch error / timeout
    mock_access_result = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="Health Source",
            http_status=500,
            remarks="Playwright browser launch failed: Target closed / timeout",
        ),
        raw_content=None,
        access_method_used="BROWSER",
        api_attempted=False,
        api_succeeded=False,
        error_message="Playwright browser launch failed: Target closed / timeout",
    )

    monitor_svc = MonitorService(db_session=test_db_session)
    with patch.object(monitor_svc.source_access_manager, "access_source", return_value=mock_access_result):
        run_res: MonitorResult = monitor_svc.check_single_hbs_table(tbl.id)

        # 1. Real failure reported clearly
        assert run_res.status in (MonitoringStatus.FAILED, MonitoringStatus.ERROR, MonitoringStatus.SOURCE_UNAVAILABLE, MonitoringStatus.DISCOVERY_FAILED)
        assert run_res.notification_sent is False
        assert "Playwright" in (run_res.error_message or "") or "Playwright" in (run_res.remarks or "")

        # 2. Never converted to NO_CHANGE
        assert run_res.status != MonitoringStatus.NO_CHANGE
        assert run_res.status != MonitoringStatus.NO_NEW_DATA

        # 3. Existing baseline hash is preserved
        state_after = test_db_session.scalar(
            select(MonitoringState).where(MonitoringState.table_number == "FAIL_001")
        )
        assert state_after is not None
        assert state_after.current_sha256 == initial_hash
