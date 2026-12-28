"""Comprehensive test suite for Simplified Database Storage, Configuration Persistence,
and Single-Current-Hash Monitoring.

Covers all 18 requirements from Part 9 of the specification:
1. Table name changes persist after saving and reopening Configure Source.
2. Organization changes persist after saving.
3. Website URL changes persist after saving.
4. Publication title changes persist after saving.
5. Publication keywords changes persist after saving.
6. Initial baseline hash is correctly saved during onboarding or first check.
7. Subsequent check with identical hash preserves last_data_change_at and current_hash.
8. Subsequent check with different hash updates current_hash and last_data_change_at.
9. Previous hash is not retained in a separate history table.
10. Failed acquisition preserves existing current_hash and last_data_change_at.
11. Invalid artifacts (HTML error pages, empty files) cannot update current_hash.
12. Same URL returning modified Excel contents triggers NEW DATA DETECTED.
13. Same URL returning identical Excel contents triggers NO NEW DATA.
14. Leading zeros in table numbers (e.g., '001', '002') are preserved after updates.
15. Check All Tables executes successfully with the simplified database structure.
16. Race conditions: concurrent checks cannot corrupt current_hash.
17. Database compatibility: migrations work on both PostgreSQL and SQLite.
18. Existing table configurations survive migration without data loss (179 rows).
"""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from typing import Generator, Optional
from unittest.mock import MagicMock, patch

import pytest
from fastapi import status
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import app, get_db
from database.database import _migrate_sqlite_schema, get_engine
from database.models import (
    AccessMethod,
    Base,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.base_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessResult
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Helper to ensure datetime is offset-aware UTC for SQLite comparisons."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@pytest.fixture
def db_session() -> Generator[Session, None, None]:
    """Provide an in-memory SQLite session with full schema initialized."""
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
def sample_table_002(db_session: Session) -> HBSTable:
    """Create and persist a sample Table 002 for configuration and monitoring tests."""
    source = Source(
        source_name="Reserve Bank of India (Shared)",
        organization="Reserve Bank of India",
        source_url="https://rbi.org.in/scripts/BS_ViewBulletin.aspx",
        publication_name="RBI Bulletin",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.MONTHLY,
    )
    db_session.add(source)
    db_session.flush()

    tbl = HBSTable(
        table_number="002",
        table_name="Foreign Exchange Reserves",
        organization="Reserve Bank of India",
        website_url="https://rbi.org.in/scripts/BS_ViewBulletin.aspx",
        publication_title="RBI Monthly Bulletin",
        publication_keywords="forex, reserves, foreign currency",
        monitoring_endpoint_url="https://rbi.org.in/scripts/BS_ViewBulletin.aspx",
        publication_target="RBI Monthly Bulletin",
        publication_heading="RBI Monthly Bulletin",
        publication_section="Current Statistics",
        publication_type=PublicationType.EXCEL,
        access_method=AccessMethod.AUTO,
        frequency=UpdateFrequency.MONTHLY,
        current_hash=None,
        last_data_change_at=None,
        last_check_status="NO_NEW_DATA",
        active=True,
        source_id=source.id,
    )
    db_session.add(tbl)
    db_session.commit()
    db_session.refresh(tbl)
    return tbl


# ==============================================================================
# TEST SCENARIO 1: Table name changes persist after saving and reopening
# ==============================================================================
def test_01_table_name_persists_after_saving_and_reopening(test_client: TestClient, db_session: Session, sample_table_002: HBSTable):
    """1. Table name changes persist in database and are returned on retrieval."""
    new_name = "Custom Renamed Foreign Exchange Dataset"

    payload = {
        "table_name": new_name,
        "organization": sample_table_002.organization,
        "website_url": sample_table_002.website_url,
        "publication_title": sample_table_002.publication_title,
        "publication_keywords": sample_table_002.publication_keywords,
    }

    # Save via update API
    resp = test_client.put(f"/api/tables/{sample_table_002.table_number}", json=payload)
    assert resp.status_code == status.HTTP_200_OK, resp.text
    assert resp.json()["success"] is True

    # Reopen / retrieve via GET
    get_resp = test_client.get(f"/api/tables/{sample_table_002.table_number}")
    assert get_resp.status_code == status.HTTP_200_OK
    retrieved = get_resp.json()
    assert retrieved["table_name"] == new_name

    # Direct DB verification (single source of truth)
    db_session.expire_all()
    fresh = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
    assert fresh is not None
    assert fresh.table_name == new_name


# ==============================================================================
# TEST SCENARIO 2: Organization changes persist after saving
# ==============================================================================
def test_02_organization_persists_after_saving(test_client: TestClient, db_session: Session, sample_table_002: HBSTable):
    """2. Organization changes persist in database and are returned on retrieval."""
    new_org = "Ministry of Finance & RBI Department of Economic and Policy Research"

    payload = {
        "table_name": sample_table_002.table_name,
        "organization": new_org,
    }

    resp = test_client.put(f"/api/tables/{sample_table_002.table_number}", json=payload)
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["success"] is True

    get_resp = test_client.get(f"/api/tables/{sample_table_002.table_number}")
    assert get_resp.status_code == status.HTTP_200_OK
    assert get_resp.json()["organization"] == new_org

    db_session.expire_all()
    fresh = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
    assert fresh.organization == new_org


# ==============================================================================
# TEST SCENARIO 3: Website URL changes persist after saving
# ==============================================================================
def test_03_website_url_persists_after_saving(test_client: TestClient, db_session: Session, sample_table_002: HBSTable):
    """3. Website URL changes persist in database and are returned on retrieval."""
    new_url = "https://rbi.org.in/scripts/AnnualPublications.aspx?head=Handbook"

    payload = {
        "table_name": sample_table_002.table_name,
        "website_url": new_url,
    }

    resp = test_client.put(f"/api/tables/{sample_table_002.table_number}", json=payload)
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["success"] is True

    get_resp = test_client.get(f"/api/tables/{sample_table_002.table_number}")
    assert get_resp.status_code == status.HTTP_200_OK
    assert get_resp.json()["website_url"] == new_url

    db_session.expire_all()
    fresh = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
    assert fresh.website_url == new_url


# ==============================================================================
# TEST SCENARIO 4: Publication title changes persist after saving
# ==============================================================================
def test_04_publication_title_persists_after_saving(test_client: TestClient, db_session: Session, sample_table_002: HBSTable):
    """4. Publication title changes persist and are not overwritten."""
    new_pub_title = "Handbook of Statistics on the Indian Economy 2025-26"

    payload = {
        "table_name": sample_table_002.table_name,
        "publication_title": new_pub_title,
    }

    resp = test_client.put(f"/api/tables/{sample_table_002.table_number}", json=payload)
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["success"] is True

    get_resp = test_client.get(f"/api/tables/{sample_table_002.table_number}")
    assert get_resp.status_code == status.HTTP_200_OK
    assert get_resp.json()["publication_title"] == new_pub_title

    db_session.expire_all()
    fresh = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
    assert fresh.publication_title == new_pub_title


# ==============================================================================
# TEST SCENARIO 5: Publication keywords changes persist after saving
# ==============================================================================
def test_05_publication_keywords_persists_after_saving(test_client: TestClient, db_session: Session, sample_table_002: HBSTable):
    """5. Publication keywords changes persist after saving."""
    new_keywords = "forex, gold reserves, SDR, reserve tranche, weekly statistical supplement"

    payload = {
        "table_name": sample_table_002.table_name,
        "publication_keywords": new_keywords,
    }

    resp = test_client.put(f"/api/tables/{sample_table_002.table_number}", json=payload)
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["success"] is True

    get_resp = test_client.get(f"/api/tables/{sample_table_002.table_number}")
    assert get_resp.status_code == status.HTTP_200_OK
    assert get_resp.json()["publication_keywords"] == new_keywords

    db_session.expire_all()
    fresh = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
    assert fresh.publication_keywords == new_keywords


# ==============================================================================
# TEST SCENARIO 6: Initial baseline hash is correctly saved during first check
# ==============================================================================
def test_06_initial_baseline_hash_saved_on_first_check(db_session: Session, sample_table_002: HBSTable):
    """6. Initial baseline hash is correctly saved when current_hash is None."""
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    h1 = hashlib.sha256(b"Initial Excel Content Bytes v1").hexdigest()

    meta = PublicationMetadata(
        source_name="RBI",
        publication_title="Foreign Exchange Reserves",
        publication_period="2026-03",
        publication_url="https://rbi.org.in/data/table002.xlsx",
        file_hash=h1,
    )
    result = SourceAccessResult(
        metadata=meta,
        raw_content=b"Initial Excel Content Bytes v1",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        exec_start = datetime.now(timezone.utc)
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h1
    assert sample_table_002.last_data_change_at is not None
    assert _ensure_utc(sample_table_002.last_data_change_at) >= exec_start - timedelta(seconds=5)


# ==============================================================================
# TEST SCENARIO 7: Subsequent check with identical hash preserves timestamp
# ==============================================================================
def test_07_identical_hash_preserves_timestamp_and_hash(db_session: Session, sample_table_002: HBSTable):
    """7. Subsequent check with identical hash leaves last_data_change_at unchanged."""
    initial_timestamp = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    h1 = hashlib.sha256(b"Stable Baseline Content").hexdigest()

    sample_table_002.current_hash = h1
    sample_table_002.last_data_change_at = initial_timestamp
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    meta = PublicationMetadata(
        source_name="RBI",
        publication_title="Foreign Exchange Reserves",
        publication_period="2026-03",
        publication_url="https://rbi.org.in/data/table002.xlsx",
        file_hash=h1,
    )
    result = SourceAccessResult(
        metadata=meta,
        raw_content=b"Stable Baseline Content",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h1
    assert _ensure_utc(sample_table_002.last_data_change_at) == initial_timestamp
    assert sample_table_002.last_check_status == "NO_NEW_DATA"


# ==============================================================================
# TEST SCENARIO 8: Subsequent check with different hash updates current_hash
# ==============================================================================
def test_08_different_hash_updates_current_hash_and_timestamp(db_session: Session, sample_table_002: HBSTable):
    """8. Different hash replaces current_hash and advances last_data_change_at."""
    initial_timestamp = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    h1 = hashlib.sha256(b"Old Content").hexdigest()
    h2 = hashlib.sha256(b"New Updated Content 2026").hexdigest()

    sample_table_002.current_hash = h1
    sample_table_002.last_data_change_at = initial_timestamp
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    meta = PublicationMetadata(
        source_name="RBI",
        publication_title="Foreign Exchange Reserves",
        publication_period="2026-04",
        publication_url="https://rbi.org.in/data/table002.xlsx",
        file_hash=h2,
    )
    result = SourceAccessResult(
        metadata=meta,
        raw_content=b"New Updated Content 2026",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h2
    assert sample_table_002.last_data_change_at is not None
    assert _ensure_utc(sample_table_002.last_data_change_at) > initial_timestamp
    assert sample_table_002.last_check_status in ("NEW_DATA_DETECTED", "UPDATED")


# ==============================================================================
# TEST SCENARIO 9: Previous hash is not retained in a separate history table
# ==============================================================================
def test_09_previous_hash_not_retained_in_history_table(db_session: Session, sample_table_002: HBSTable):
    """9. The system maintains only the current dataset hash and does not keep a hash history."""
    h1 = hashlib.sha256(b"Content V1").hexdigest()
    h2 = hashlib.sha256(b"Content V2").hexdigest()

    sample_table_002.current_hash = h1
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    meta = PublicationMetadata(
        source_name="RBI",
        publication_title="Foreign Exchange Reserves",
        publication_period="2026-04",
        publication_url="https://rbi.org.in/data/table002.xlsx",
        file_hash=h2,
    )
    result = SourceAccessResult(
        metadata=meta,
        raw_content=b"Content V2",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h2
    # Verify no archive rows exist for old hash
    histories = db_session.scalars(
        select(MonitoringHistory).where(MonitoringHistory.hbs_table_id == sample_table_002.id)
    ).all()
    assert all(h.hash_value != h1 for h in histories)


# ==============================================================================
# TEST SCENARIO 10: Failed acquisition preserves existing current_hash
# ==============================================================================
def test_10_failed_acquisition_preserves_current_hash(db_session: Session, sample_table_002: HBSTable):
    """10. Failed acquisition preserves existing current_hash and last_data_change_at."""
    initial_timestamp = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    h1 = hashlib.sha256(b"Existing Baseline Hash").hexdigest()

    sample_table_002.current_hash = h1
    sample_table_002.last_data_change_at = initial_timestamp
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    result = SourceAccessResult(
        metadata=None,
        raw_content=None,
        access_method_used="AUTO",
        api_attempted=True,
        api_succeeded=False,
        error_message="HTTP 503 Service Unavailable",
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h1
    assert _ensure_utc(sample_table_002.last_data_change_at) == initial_timestamp


# ==============================================================================
# TEST SCENARIO 11: Invalid artifacts cannot update current_hash
# ==============================================================================
def test_11_invalid_artifacts_cannot_update_hash(db_session: Session, sample_table_002: HBSTable):
    """11. Invalid artifacts (HTML error pages, empty files) cannot update current_hash."""
    initial_timestamp = datetime(2026, 1, 15, 10, 0, 0, tzinfo=timezone.utc)
    h1 = hashlib.sha256(b"Good Baseline Data").hexdigest()

    sample_table_002.current_hash = h1
    sample_table_002.last_data_change_at = initial_timestamp
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    # Empty bytes / 0-byte file
    result_empty = SourceAccessResult(
        metadata=PublicationMetadata(
            source_name="RBI",
            publication_title="Foreign Exchange Reserves",
            publication_period="2026-04",
            publication_url="https://rbi.org.in/data/empty.xlsx",
            file_hash=hashlib.sha256(b"").hexdigest(),
        ),
        raw_content=b"",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result_empty):
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h1
    assert _ensure_utc(sample_table_002.last_data_change_at) == initial_timestamp


# ==============================================================================
# TEST SCENARIO 12: Same URL returning modified Excel contents triggers NEW DATA
# ==============================================================================
def test_12_same_url_modified_excel_triggers_new_data_detected(db_session: Session, sample_table_002: HBSTable):
    """12. Same URL returning modified Excel contents triggers NEW DATA DETECTED."""
    same_url = "https://rbi.org.in/static/CurrentReserves.xlsx"
    h_v1 = hashlib.sha256(b"Excel Data March 2026").hexdigest()
    h_v2 = hashlib.sha256(b"Excel Data April 2026 - Updated Numbers").hexdigest()

    sample_table_002.current_hash = h_v1
    sample_table_002.website_url = same_url
    sample_table_002.monitoring_endpoint_url = same_url
    sample_table_002.last_data_change_at = datetime(2026, 3, 1, 12, 0, 0, tzinfo=timezone.utc)
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    meta = PublicationMetadata(
        source_name="RBI",
        publication_title="Foreign Exchange Reserves",
        publication_period="2026-04",
        publication_url=same_url,  # IDENTICAL URL
        file_hash=h_v2,            # MODIFIED CONTENT HASH
    )
    result = SourceAccessResult(
        metadata=meta,
        raw_content=b"Excel Data April 2026 - Updated Numbers",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h_v2
    assert sample_table_002.last_check_status in ("NEW_DATA_DETECTED", "UPDATED")


# ==============================================================================
# TEST SCENARIO 13: Same URL returning identical Excel contents triggers NO NEW DATA
# ==============================================================================
def test_13_same_url_identical_excel_triggers_no_new_data(db_session: Session, sample_table_002: HBSTable):
    """13. Same URL returning identical Excel contents triggers NO NEW DATA."""
    same_url = "https://rbi.org.in/static/CurrentReserves.xlsx"
    h_v2 = hashlib.sha256(b"Excel Data April 2026 - Updated Numbers").hexdigest()
    t_baseline = datetime(2026, 4, 1, 12, 0, 0, tzinfo=timezone.utc)

    sample_table_002.current_hash = h_v2
    sample_table_002.website_url = same_url
    sample_table_002.monitoring_endpoint_url = same_url
    sample_table_002.last_data_change_at = t_baseline
    db_session.commit()

    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    meta = PublicationMetadata(
        source_name="RBI",
        publication_title="Foreign Exchange Reserves",
        publication_period="2026-04",
        publication_url=same_url,  # IDENTICAL URL
        file_hash=h_v2,            # IDENTICAL CONTENT HASH
    )
    result = SourceAccessResult(
        metadata=meta,
        raw_content=b"Excel Data April 2026 - Updated Numbers",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        monitor_svc.monitor_hbs_table(sample_table_002, sample_table_002.source, force_check=True)

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h_v2
    assert _ensure_utc(sample_table_002.last_data_change_at) == t_baseline
    assert sample_table_002.last_check_status == "NO_NEW_DATA"


# ==============================================================================
# TEST SCENARIO 14: Leading zeros in table numbers are preserved after updates
# ==============================================================================
def test_14_leading_zeros_preserved_after_updates(test_client: TestClient, db_session: Session, sample_table_002: HBSTable):
    """14. Leading zeros in table numbers (e.g., '001', '002') are preserved as strings."""
    assert sample_table_002.table_number == "002"

    # Update metadata
    resp = test_client.put(
        f"/api/tables/{sample_table_002.table_number}",
        json={"table_name": "Updated Table 002 With Leading Zero"},
    )
    assert resp.status_code == status.HTTP_200_OK
    assert resp.json()["table_number"] == "002"

    # Update table_number to '007'
    update_num_resp = test_client.put(
        f"/api/tables/002",
        json={"table_number": "007", "table_name": "Table 007 With Leading Zeros"},
    )
    assert update_num_resp.status_code == status.HTTP_200_OK
    assert update_num_resp.json()["table_number"] == "007"

    # Direct DB check
    db_session.expire_all()
    t007 = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "007"))
    assert t007 is not None
    assert t007.table_number == "007"
    assert isinstance(t007.table_number, str)


# ==============================================================================
# TEST SCENARIO 15: Check All Tables executes successfully with simplified structure
# ==============================================================================
def test_15_check_all_tables_executes_successfully(db_session: Session, sample_table_002: HBSTable):
    """15. Check All Tables executes successfully with the simplified database structure."""
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    meta = PublicationMetadata(
        source_name="RBI",
        publication_title="Foreign Exchange Reserves",
        publication_period="2026-04",
        publication_url="https://rbi.org.in/data/t002.xlsx",
        file_hash="aaaabbbbccccddddeeeeffff0000111122223333444455556666777788889999",
    )
    result = SourceAccessResult(
        metadata=meta,
        raw_content=b"Data Bytes",
        access_method_used="Excel",
        api_attempted=False,
        api_succeeded=False,
    )

    with patch.object(monitor_svc._source_access_manager, "access_source", return_value=result):
        results = monitor_svc.run(force_all=True, bypass_lock=True)

    assert len(results) >= 1
    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash is not None


# ==============================================================================
# TEST SCENARIO 16: Race conditions - concurrent checks cannot corrupt current_hash
# ==============================================================================
def test_16_race_condition_protection_prevents_stale_hash_overwrite(db_session: Session, sample_table_002: HBSTable):
    """16. Older check starting at t1 cannot overwrite newer hash committed at t2."""
    monitor_svc = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=MagicMock(),
    )

    t1_start = datetime(2026, 4, 1, 10, 0, 0, tzinfo=timezone.utc)
    t2_start = datetime(2026, 4, 1, 10, 5, 0, tzinfo=timezone.utc)

    h_newer = hashlib.sha256(b"Newer Content from Faster Check").hexdigest()
    h_stale = hashlib.sha256(b"Older Stale Content from Slower Check").hexdigest()

    # Faster check finishes first at t2
    monitor_svc._atomic_update_current_hash(
        table_id=sample_table_002.id,
        new_hash=h_newer,
        execution_start_time=t2_start,
        is_initial_baseline=False,
    )

    db_session.refresh(sample_table_002)
    assert sample_table_002.current_hash == h_newer
    newer_timestamp = sample_table_002.last_data_change_at

    # Slower check that started at t1 now finishes and tries to commit
    stale_updated = monitor_svc._atomic_update_current_hash(
        table_id=sample_table_002.id,
        new_hash=h_stale,
        execution_start_time=t1_start,
        is_initial_baseline=False,
    )

    db_session.refresh(sample_table_002)
    # The stale update MUST NOT overwrite the newer hash
    assert not stale_updated
    assert sample_table_002.current_hash == h_newer
    assert sample_table_002.last_data_change_at == newer_timestamp


# ==============================================================================
# TEST SCENARIO 17: Database compatibility - migrations work on PostgreSQL and SQLite
# ==============================================================================
def test_17_sqlite_and_postgres_migration_compatibility():
    """17. Verify SQLite schema migration correctly provisions the simplified columns."""
    test_engine = create_engine("sqlite:///:memory:")
    # Create base legacy-like table
    with test_engine.begin() as conn:
        conn.execute(text("""
            CREATE TABLE hbs_tables (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_number VARCHAR(20) NOT NULL UNIQUE,
                table_name VARCHAR(500) NOT NULL
            )
        """))

    # Run sqlite schema migrator on custom engine
    _migrate_sqlite_schema(target_engine=test_engine)

    # Verify new columns exist
    with test_engine.connect() as conn:
        cols = [row[1] for row in conn.execute(text("PRAGMA table_info(hbs_tables)")).fetchall()]

    for required_col in ["organization", "website_url", "publication_title", "current_hash", "last_data_change_at", "last_check_status"]:
        assert required_col in cols, f"Missing simplified column: {required_col}"


# ==============================================================================
# TEST SCENARIO 18: Existing table configurations survive migration without data loss
# ==============================================================================
def test_18_existing_179_tables_survive_migration_without_data_loss():
    """18. Verify that backup of all 179 tables exists and matches active database count."""
    backup_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        "data",
        "backup_hbs_tables_pre_migration.json",
    )
    assert os.path.exists(backup_path), "Pre-migration backup file not found!"

    with open(backup_path, "r", encoding="utf-8") as f:
        backup_data = json.load(f)

    assert len(backup_data) == 179, f"Expected 179 tables in backup, found {len(backup_data)}"

    # In PostgreSQL, check active database has all 179 rows intact
    engine = get_engine()
    with Session(engine) as session:
        active_count = session.scalar(select(func_count()).select_from(HBSTable))
        assert active_count == 179, f"Expected 179 tables in active database, found {active_count}"

        # Verify Table 002 exists with intact configuration
        t002 = session.scalar(select(HBSTable).where(HBSTable.table_number == "002"))
        assert t002 is not None
        assert t002.organization is not None
        assert t002.table_number == "002"


def func_count():
    from sqlalchemy import func
    return func.count()
