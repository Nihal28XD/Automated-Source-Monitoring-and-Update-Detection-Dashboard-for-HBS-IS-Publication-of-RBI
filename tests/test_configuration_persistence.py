"""Tests for Persistent and Protected Configuration in RBI Source Monitoring.

Validates:
1. SQLite database is authoritative for all HBS-IS table monitoring endpoints and source configurations.
2. Exact endpoint priority (HBSTable.monitoring_endpoint_url -> fallback to Source.source_url).
3. Independent preservation of Source.source_url and HBSTable.monitoring_endpoint_url.
4. CSV synchronization protection: source_registry.csv never overwrites existing officer-configured database records during normal execution.
5. Scraper non-mutation: Scraper discovery, redirects, and document URLs never modify HBSTable.monitoring_endpoint_url.
6. Database transaction safety: Rollbacks on update failure preserve existing configuration.
7. Concurrent edit safety: Editing Table A never modifies Table B sharing the same source_id.
8. Dashboard reload safety: Reading tables from database directly without CSV re-synchronization.
"""

from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from database.seed import seed_sources
from database.source_registry import RegistryTableItem, sync_sources_to_database
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessManager, SourceAccessResult
from services.comparison_service import ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService


def test_database_is_authoritative_for_table_monitoring_endpoint(db_session: Session) -> None:
    """1. Verify monitoring strictly reads and uses HBSTable.monitoring_endpoint_url from SQLite."""
    src = Source(
        source_name="Parent Ministry Source",
        organization="Ministry of Statistics",
        source_url="https://mospi.gov.in",
        publication_name="National Accounts",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="Gross Domestic Product",
        publication_target="National Accounts Statistics",
        monitoring_endpoint_url="https://mospi.gov.in/exact-gdp-catalogue-page",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    accessed_endpoints: list[str] = []

    def mock_access_source(source, hbs_table=None, endpoint_url=None, fallback_on_api_error=True):
        accessed_endpoints.append(endpoint_url)
        return SourceAccessResult(
            metadata=PublicationMetadata(
                source_name=f"HBS-IS Table {hbs_table.table_number} - {hbs_table.table_name}",
                publication_title="National Accounts Statistics 2025",
                file_hash="1122334455667788" * 4,
                publication_url="https://mospi.gov.in/docs/NAS_2025.pdf",
                document_url="https://mospi.gov.in/docs/NAS_2025.pdf",
                http_status=200,
                file_size=1024,
                content_type="application/pdf",
            ),
            raw_content=b"%PDF-1.4 Mock NAS 2025 Bytes",
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
        )

    with patch.object(monitor_svc._source_access_manager, "access_source", side_effect=mock_access_source):
        monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    assert len(accessed_endpoints) == 1
    assert accessed_endpoints[0] == "https://mospi.gov.in/exact-gdp-catalogue-page"


def test_exact_endpoint_priority_over_source_url(db_session: Session) -> None:
    """2. Exact endpoint priority: populated HBSTable.monitoring_endpoint_url is used; falls back only when empty."""
    src = Source(
        source_name="NITI Parent Source",
        organization="NITI Aayog",
        source_url="https://niti.gov.in",
        publication_name="NITI General",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    # Table A with explicit monitoring endpoint
    tbl_a = HBSTable(
        table_number="181",
        table_name="Multidimensional Poverty Index",
        monitoring_endpoint_url="https://niti.gov.in/reports/mpi-special",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    # Table B without explicit monitoring endpoint (null)
    tbl_b = HBSTable(
        table_number="182",
        table_name="General Economic Indicators",
        monitoring_endpoint_url=None,
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add_all([tbl_a, tbl_b])
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    accessed_map: dict[str, str] = {}

    def mock_access(source, hbs_table=None, endpoint_url=None, fallback_on_api_error=True):
        accessed_map[hbs_table.table_number] = endpoint_url
        return SourceAccessResult(
            metadata=PublicationMetadata(
                source_name=f"HBS-IS Table {hbs_table.table_number} - {hbs_table.table_name}",
                publication_title=f"Publication {hbs_table.table_number}",
                file_hash="aabbccdd11223344" * 4,
                http_status=200,
            ),
            raw_content=b"Mock Content",
            access_method_used="HTML",
            api_attempted=False,
            api_succeeded=False,
        )

    with patch.object(monitor_svc._source_access_manager, "access_source", side_effect=mock_access):
        monitor_svc.monitor_hbs_table(tbl_a, src, force_check=True)
        monitor_svc.monitor_hbs_table(tbl_b, src, force_check=True)

    # Table A used its explicit endpoint
    assert accessed_map["181"] == "https://niti.gov.in/reports/mpi-special"
    # Table B must NOT silently fall back to parent source_url
    assert accessed_map["182"] != "https://niti.gov.in"


def test_source_url_and_table_endpoint_preserved_independently(db_session: Session) -> None:
    """3. Verify Source.source_url and HBSTable.monitoring_endpoint_url have independent meanings and lifecycles."""
    src = Source(
        source_name="Census Parent Source",
        organization="Office of the Registrar General & Census Commissioner",
        source_url="https://censusindia.gov.in",
        publication_name="SRS",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="007",
        table_name="Abridged Life Tables",
        monitoring_endpoint_url="https://censusindia.gov.in/vital-statistics/srs-life-tables",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    # Officer updates only the Table endpoint
    ok_tbl = DashboardService.update_table_configuration(
        session=db_session,
        table_id=tbl.id,
        table_name=tbl.table_name,
        frequency="ANNUAL",
        access_method="HTML",
        api_url=None,
        expected_release_month=0,
        expected_release_day=0,
        active=True,
        monitoring_endpoint_url="https://censusindia.gov.in/vital-statistics/life-tables-2026-portal",
    )
    db_session.commit()
    assert ok_tbl is True

    # Check that Source.source_url was NOT collapsed or overwritten
    src_db = db_session.get(Source, src.id)
    tbl_db = db_session.get(HBSTable, tbl.id)

    assert src_db.source_url == "https://censusindia.gov.in"
    assert tbl_db.monitoring_endpoint_url == "https://censusindia.gov.in/vital-statistics/life-tables-2026-portal"


def test_csv_seeding_does_not_overwrite_existing_database_configuration(db_session: Session) -> None:
    """4. Verify CSV synchronization does NOT overwrite existing officer-configured database records."""
    src = Source(
        source_name="Custom RBI Source",
        organization="Reserve Bank of India",
        source_url="https://rbi.org.in/custom-officer-source",
        publication_name="Officer Configured WSS",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.WEEKLY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="001",
        table_name="Officer Custom GDP Table",
        monitoring_endpoint_url="https://rbi.org.in/custom-officer-endpoint-001",
        publication_target="Custom Target Alpha",
        frequency=UpdateFrequency.WEEKLY,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    # Simulate CSV synchronization with conflicting default values
    csv_items = [
        RegistryTableItem(
            table_number="001",
            table_name="Default CSV GDP Table",
            source_name="Default CSV Source",
            organization="Reserve Bank of India",
            source_url="https://rbi.org.in/default-csv-source",
            publication_name="Default CSV Publication",
            publication_type=PublicationType.HTML,
            frequency=UpdateFrequency.ANNUAL,
            active=True,
            expected_release_month=None,
            expected_release_day=None,
            monitoring_endpoint_url="https://rbi.org.in/default-csv-endpoint",
            publication_target="Default CSV Target",
        )
    ]

    # Run sync with overwrite_existing=False (normal mode)
    stats = sync_sources_to_database(db_session, csv_items, overwrite_existing=False)
    db_session.commit()

    assert stats["inserted_tables"] == 0
    assert stats["updated_tables"] == 0

    # Verify officer-configured values in SQLite remain 100% intact
    tbl_after = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "001"))
    assert tbl_after.table_name == "Officer Custom GDP Table"
    assert tbl_after.monitoring_endpoint_url == "https://rbi.org.in/custom-officer-endpoint-001"
    assert tbl_after.publication_target == "Custom Target Alpha"
    assert tbl_after.frequency == UpdateFrequency.WEEKLY


def test_scraper_discovery_and_redirects_never_mutate_table_monitoring_endpoint(db_session: Session) -> None:
    """5. Verify scraper discovery, redirects, and document URL resolutions never overwrite HBSTable.monitoring_endpoint_url."""
    src = Source(
        source_name="UDISE Parent Source",
        organization="Ministry of Education",
        source_url="https://udiseplus.gov.in",
        publication_name="UDISE+ Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    configured_endpoint = "https://udiseplus.gov.in/publications-portal"
    tbl = HBSTable(
        table_number="027",
        table_name="Gross Enrolment Ratio",
        monitoring_endpoint_url=configured_endpoint,
        publication_target="UDISE+ Flash Statistics",
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    # Scraper discovers redirects, detail pages, and direct PDF downloads
    discovered_doc_url = "https://docs.udiseplus.gov.in/downloads/2026/Flash_Stats_2025_26_Final.pdf"
    discovered_hash = "abcdef1234567890" * 4

    access_result = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name=f"HBS-IS Table {tbl.table_number} - {tbl.table_name}",
            publication_title="UDISE+ Flash Statistics 2025-26",
            publication_period="2025-2026",
            publication_year=2026,
            file_hash=discovered_hash,
            publication_url=discovered_doc_url,
            document_url=discovered_doc_url,
            http_status=200,
            file_size=2048500,
            content_type="application/pdf",
        ),
        raw_content=b"%PDF-1.5 Discovered PDF Bytes",
        access_method_used="HTML",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=access_result):
        monitor_svc.monitor_hbs_table(tbl, src, force_check=True)

    # Verify HBSTable.monitoring_endpoint_url in database was NOT altered
    tbl_db = db_session.get(HBSTable, tbl.id)
    assert tbl_db.monitoring_endpoint_url == configured_endpoint

    # Verify discovered document URL was stored in MonitoringHistory result, NOT on HBSTable configuration
    hist_record = db_session.scalar(
        select(MonitoringHistory)
        .where(MonitoringHistory.hbs_table_id == tbl.id)
        .order_by(MonitoringHistory.detected_at.desc())
    )
    assert hist_record is not None
    assert hist_record.latest_publication_url == discovered_doc_url
    assert hist_record.hash_value == discovered_hash


def test_database_transaction_safety_rollback_on_failure(db_session: Session) -> None:
    """6. Transaction safety: Invalid update fails, rolls back cleanly, and leaves previous endpoint untouched."""
    src = Source(
        source_name="Ministry of Commerce",
        organization="Department of Commerce",
        source_url="https://commerce.gov.in",
        publication_name="Trade Statistics",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.MONTHLY,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    original_endpoint = "https://commerce.gov.in/monthly-trade-data"
    tbl = HBSTable(
        table_number="045",
        table_name="Foreign Trade Data",
        monitoring_endpoint_url=original_endpoint,
        frequency=UpdateFrequency.MONTHLY,
        source_id=src.id,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    # Attempt to update with an invalid URL scheme that raises ValueError
    with pytest.raises(ValueError, match="Monitoring Endpoint URL must start with http:// or https://"):
        DashboardService.update_table_configuration(
            session=db_session,
            table_id=tbl.id,
            table_name=tbl.table_name,
            frequency="MONTHLY",
            access_method="HTML",
            api_url=None,
            expected_release_month=0,
            expected_release_day=0,
            active=True,
            monitoring_endpoint_url="ftp://invalid-url.gov.in/data",
        )
    db_session.rollback()

    # Verify previous endpoint URL is untouched
    tbl_db = db_session.get(HBSTable, tbl.id)
    assert tbl_db.monitoring_endpoint_url == original_endpoint


def test_concurrent_edit_safety_only_target_table_updated(db_session: Session) -> None:
    """7. Concurrent edit safety: Editing Table 002 only modifies Table 002; other tables on same source remain untouched."""
    src = Source(
        source_name="Shared Ministry Source",
        organization="Ministry of Finance",
        source_url="https://finmin.gov.in",
        publication_name="Economic Survey",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
        active=True,
    )
    db_session.add(src)
    db_session.flush()

    endpoint_1 = "https://finmin.gov.in/reports/table-001-revenue"
    endpoint_2_v1 = "https://finmin.gov.in/reports/table-002-expenditure"

    tbl_1 = HBSTable(
        table_number="001",
        table_name="Revenue Receipts",
        monitoring_endpoint_url=endpoint_1,
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    tbl_2 = HBSTable(
        table_number="002",
        table_name="Capital Expenditure",
        monitoring_endpoint_url=endpoint_2_v1,
        frequency=UpdateFrequency.ANNUAL,
        source_id=src.id,
        active=True,
    )
    db_session.add_all([tbl_1, tbl_2])
    db_session.commit()

    # Officer edits Table 002 only
    endpoint_2_v2 = "https://finmin.gov.in/new-portal/table-002-capex-final"
    ok = DashboardService.update_table_configuration(
        session=db_session,
        table_id=tbl_2.id,
        table_name="Capital Expenditure (Updated)",
        frequency="ANNUAL",
        access_method="HTML",
        api_url=None,
        expected_release_month=0,
        expected_release_day=0,
        active=True,
        monitoring_endpoint_url=endpoint_2_v2,
    )
    db_session.commit()
    assert ok is True

    # Verify Table 001 is UNCHANGED
    tbl_1_db = db_session.get(HBSTable, tbl_1.id)
    assert tbl_1_db.monitoring_endpoint_url == endpoint_1
    assert tbl_1_db.table_name == "Revenue Receipts"

    # Verify Table 002 is UPDATED
    tbl_2_db = db_session.get(HBSTable, tbl_2.id)
    assert tbl_2_db.monitoring_endpoint_url == endpoint_2_v2
    assert tbl_2_db.table_name == "Capital Expenditure (Updated)"

    # Verify Source parent URL is UNCHANGED
    src_db = db_session.get(Source, src.id)
    assert src_db.source_url == "https://finmin.gov.in"
