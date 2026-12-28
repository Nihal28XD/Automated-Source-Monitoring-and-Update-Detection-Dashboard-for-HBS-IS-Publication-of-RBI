"""Unit tests for DashboardService layer."""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timezone
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select

from database.database import get_session
from database.models import (
    AccessMethod,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    NotificationLog,
    PublicationType,
    Source,
    UpdateFrequency,
)
from services.dashboard_service import DashboardService


def test_get_overview_statistics_returns_valid_dict() -> None:
    """Verify get_overview_statistics returns correct keys and counts."""
    session = get_session()
    try:
        stats = DashboardService.get_overview_statistics(session)
        assert "total_tables" in stats
        assert "active_tables" in stats
        assert "inactive_tables" in stats
        assert "due_tables" in stats
        assert "updated_tables" in stats
        assert "no_new_data_tables" in stats
        assert "delayed_tables" in stats
        assert "unavailable_tables" in stats
        assert "emails_sent" in stats
        assert "emails_failed" in stats
        assert stats["total_tables"] >= 175
        assert stats["active_tables"] <= stats["total_tables"]
    finally:
        session.close()


def test_get_all_tables_returns_rich_metadata() -> None:
    """Verify get_all_tables returns list of 182 tables with expected keys."""
    session = get_session()
    try:
        tables = DashboardService.get_all_tables(session)
        assert len(tables) >= 175
        first = tables[0]
        assert "table_id" in first
        assert "table_number" in first
        assert "table_name" in first
        assert "organization" in first
        assert "source_url" in first
        assert "access_method" in first
        assert "frequency" in first
        assert "status" in first
        assert "next_check" in first
    finally:
        session.close()


def test_toggle_table_active() -> None:
    """Verify toggle_table_active toggles active status safely."""
    session = get_session()
    try:
        tbl = session.scalar(select(HBSTable).limit(1))
        assert tbl is not None
        orig_active = tbl.active
        
        # Toggle
        res = DashboardService.toggle_table_active(session, tbl.id, not orig_active)
        assert res is True
        assert tbl.active == (not orig_active)
        
        # Revert
        DashboardService.toggle_table_active(session, tbl.id, orig_active)
        assert tbl.active == orig_active
        session.commit()
    finally:
        session.close()


def test_update_table_configuration() -> None:
    """Verify update_table_configuration modifies fields and keeps next_check_at None in on-demand mode."""
    session = get_session()
    try:
        tbl = session.scalar(select(HBSTable).limit(1))
        assert tbl is not None

        ok = DashboardService.update_table_configuration(
            session=session,
            table_id=tbl.id,
            table_name=tbl.table_name,
            frequency="WEEKLY",
            access_method="HTML",
            api_url=None,
            expected_release_month=9,
            expected_release_day=15,
            active=True,
        )
        assert ok is True
        assert tbl.frequency == UpdateFrequency.WEEKLY
        assert tbl.next_check_at is None
        session.rollback()
    finally:
        session.close()


def test_add_new_table_duplicate_rejection() -> None:
    """Verify add_new_table rejects existing duplicate table numbers."""
    session = get_session()
    try:
        # Table 001 exists
        ok, msg = DashboardService.add_new_table(
            session=session,
            table_number="001",
            table_name="Duplicate Table",
            organization="RBI",
            source_url="https://rbi.org.in/test",
        )
        assert ok is False
        assert "already exists" in msg.lower()
    finally:
        session.close()


def test_table_publication_history_table_isolation(db_session: Session) -> None:
    """Scenario 1 & 2: Table publication history returns only records for the requested table, isolated from other tables sharing the same source."""
    src = Source(
        source_name="Census Dept",
        organization="Census Commissioner",
        source_url="https://census.gov.in",
        publication_name="Census Portal",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl1 = HBSTable(
        table_number="901",
        table_name="Birth Rates",
        source_id=src.id,
        publication_name="SRS Birth Bulletin",
        monitoring_endpoint_url="https://census.gov.in/birth",
        active=True,
    )
    tbl2 = HBSTable(
        table_number="902",
        table_name="Death Rates",
        source_id=src.id,
        publication_name="SRS Death Bulletin",
        monitoring_endpoint_url="https://census.gov.in/death",
        active=True,
    )
    db_session.add_all([tbl1, tbl2])
    db_session.flush()

    # Add history for Table 1
    h1 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl1.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="SRS Birth 2023",
        publication_period="2023",
        publication_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
        latest_publication_url="https://census.gov.in/birth/2023.pdf",
        hash_value="1111111111111111111111111111111111111111111111111111111111111111",
        detected_at=datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc),
    )
    # Add history for Table 2
    h2 = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl2.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="SRS Death 2023",
        publication_period="2023",
        publication_date=datetime(2026, 8, 1, tzinfo=timezone.utc),
        latest_publication_url="https://census.gov.in/death/2023.pdf",
        hash_value="2222222222222222222222222222222222222222222222222222222222222222",
        detected_at=datetime(2026, 8, 1, 10, 0, tzinfo=timezone.utc),
    )
    db_session.add_all([h1, h2])
    db_session.flush()

    res1 = DashboardService.get_table_publication_history(db_session, table_id=tbl1.id, date_filter="all")
    assert res1["table"]["table_number"] == "901"
    assert res1["total_checks_count"] == 1
    assert len(res1["publications"]) == 1
    assert res1["publications"][0]["title"] == "SRS Birth 2023"
    assert res1["publications"][0]["file_hash"] == "1111111111111111111111111111111111111111111111111111111111111111"

    # Table 2 must NOT appear in Table 1's history
    titles_in_1 = [p["title"] for p in res1["publications"]]
    assert "SRS Death 2023" not in titles_in_1


def test_distinct_publication_count_vs_checks_count(db_session: Session) -> None:
    """Scenario 3 & 4: 10 check events for the same edition yield 1 distinct publication and 10 check events."""
    src = Source(
        source_name="WSS Source",
        organization="RBI",
        source_url="https://rbi.org.in/wss",
        publication_name="WSS",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="903",
        table_name="Money Market",
        source_id=src.id,
        publication_name="WSS Table",
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    # Add 10 check events for the same publication edition
    for i in range(10):
        h = MonitoringHistory(
            source_id=src.id,
            hbs_table_id=tbl.id,
            status=MonitoringStatus.NO_NEW_DATA if i > 0 else MonitoringStatus.UPDATED,
            latest_publication_title="WSS August 2026",
            publication_period="August 2026",
            publication_date=datetime(2026, 8, 7, tzinfo=timezone.utc),
            latest_publication_url="https://rbi.org.in/wss/aug2026.pdf",
            hash_value="abcabcabcabcabcabcabcabcabcabcabcabcabcabcabcabcabcabcabcabcabca",
            detected_at=datetime(2026, 8, 7 + i, 12, 0, tzinfo=timezone.utc),
        )
        db_session.add(h)
    db_session.flush()

    res = DashboardService.get_table_publication_history(db_session, table_id=tbl.id, date_filter="all")
    assert res["total_checks_count"] == 10
    assert res["total_publications_count"] == 1
    assert res["latest_publication"] == "WSS August 2026"
    assert res["latest_publication_date"] == "2026-08-07"


def test_date_filtering_and_fallback(db_session: Session) -> None:
    """Scenario 5: Date filtering filters on publication_date and falls back to detected_at when publication_date is missing."""
    src = Source(
        source_name="Filter Source",
        organization="RBI",
        source_url="https://rbi.org.in/filter",
        publication_name="Filter Pub",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="904",
        table_name="Filter Table",
        source_id=src.id,
        publication_name="Filter Pub",
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    # Old record: 4 years ago
    h_old = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="Pub 2022",
        publication_date=datetime(2022, 1, 15, tzinfo=timezone.utc),
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    # Recent record: 1 month ago
    h_recent = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="Pub 2026",
        publication_date=datetime(2026, 7, 15, tzinfo=timezone.utc),
        detected_at=datetime(2026, 8, 1, tzinfo=timezone.utc),
    )
    # Record with missing publication_date but recent detected_at
    h_fallback = MonitoringHistory(
        source_id=src.id,
        hbs_table_id=tbl.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="Pub Undated",
        publication_date=None,
        detected_at=datetime(2026, 8, 2, tzinfo=timezone.utc),
    )
    db_session.add_all([h_old, h_recent, h_fallback])
    db_session.flush()

    # 1 Year filter: should include h_recent and h_fallback (since detected_at fallback is within 1y), exclude h_old
    res_1y = DashboardService.get_table_publication_history(db_session, table_id=tbl.id, date_filter="1y")
    titles_1y = [p["title"] for p in res_1y["publications"]]
    assert "Pub 2026" in titles_1y
    assert "Pub Undated" in titles_1y
    assert "Pub 2022" not in titles_1y

    # All records
    res_all = DashboardService.get_table_publication_history(db_session, table_id=tbl.id, date_filter="all")
    assert res_all["total_checks_count"] == 3


def test_dialog_read_only_no_db_modifications(db_session: Session) -> None:
    """Scenario 9: Opening and querying publication history does not perform any database writes."""
    src = Source(
        source_name="Read Only Source",
        organization="RBI",
        source_url="https://rbi.org.in/ro",
        publication_name="RO Pub",
        publication_type=PublicationType.PDF,
        frequency=UpdateFrequency.DAILY,
    )
    db_session.add(src)
    db_session.flush()

    tbl = HBSTable(
        table_number="905",
        table_name="RO Table",
        source_id=src.id,
        publication_name="RO Pub",
        active=True,
    )
    db_session.add(tbl)
    db_session.flush()

    history_count_before = db_session.scalar(select(func.count(MonitoringHistory.id)))
    notif_count_before = db_session.scalar(select(func.count(NotificationLog.id)))

    # Call method
    res = DashboardService.get_table_publication_history(db_session, table_id=tbl.id, date_filter="all")
    assert res["table"]["table_number"] == "905"

    history_count_after = db_session.scalar(select(func.count(MonitoringHistory.id)))
    notif_count_after = db_session.scalar(select(func.count(NotificationLog.id)))

    assert history_count_before == history_count_after
    assert notif_count_before == notif_count_after
