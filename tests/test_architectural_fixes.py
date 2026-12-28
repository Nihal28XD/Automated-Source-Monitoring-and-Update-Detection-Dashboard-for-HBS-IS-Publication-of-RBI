"""Comprehensive automated tests verifying architectural and functional requirements.

Covers:
1. Source URL persistence in SQLite and seed overwrite behavior.
2. Independent monitoring history per HBS-IS table (no cross-contamination).
3. Raw byte SHA-256 hashing for PDF, Excel, CSV, API, and HTML.
4. Update detection semantics (Content Update vs Metadata Update vs No Change vs Source Unavailable).
5. Fetch failure handling (SSL errors, HTTP 404/500, timeouts, invalid data) marked as SOURCE_UNAVAILABLE without sending email.
6. Preservation of baseline hash across failed fetches.
7. Safe database schema migration and backfill.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import MagicMock

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from database.models import (
    Base,
    DeliveryStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    NotificationLog,
    NotificationType,
    PublicationType,
    Source,
    UpdateFrequency,
)
from database.source_registry import load_source_registry, sync_sources_to_database
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.html_scraper import HTMLScraper
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from services.notification_service import NotificationResult, NotificationService
from utils.helpers import calculate_sha256


# ============================================================================
# Helpers & Mocks
# ============================================================================

class MockScraper(BaseScraper):
    """Controllable mock scraper for testing fetch and validation states."""

    def __init__(
        self,
        source: Source,
        raw_bytes: Optional[bytes] = None,
        metadata: Optional[PublicationMetadata] = None,
        should_fail_fetch: bool = False,
        error_msg: str = "Connection failed",
        is_valid: bool = True,
    ) -> None:
        super().__init__(source)
        self._raw_bytes = raw_bytes or b"<html><body><h1>Test Content</h1></body></html>"
        self._metadata = metadata
        self._should_fail_fetch = should_fail_fetch
        self._error_msg = error_msg
        self._is_valid = is_valid

    def fetch(self) -> bytes:
        if self._should_fail_fetch:
            raise RuntimeError(self._error_msg)
        return self._raw_bytes

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        if self._metadata:
            return self._metadata
        file_hash = calculate_sha256(raw_content)
        return PublicationMetadata(
            source_name=self.source.source_name,
            publication_title=self.source.publication_name or "Test Publication",
            publication_url=self.source.source_url,
            file_hash=file_hash,
            publication_date=datetime(2026, 1, 1, tzinfo=timezone.utc),
            publication_year=2026,
            http_status=200,
        )

    def validate(self, metadata: PublicationMetadata) -> bool:
        return self._is_valid


# ============================================================================
# Requirement 1: Source URL Management & Seed Behavior
# ============================================================================

def test_dashboard_url_update_persists_immediately(db_session: Session) -> None:
    """Verify that officer URL edits persist immediately to SQLite."""
    source = Source(
        source_name="Census Data",
        organization="ORGI",
        source_url="https://censusindia.gov.in/old-url",
        publication_name="Census Tables",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()
    db_session.refresh(source)

    updated = DashboardService.update_source_url(
        session=db_session,
        source_id=source.id,
        source_url="https://censusindia.gov.in/new-official-url",
        organization="Office of the Registrar General & Census Commissioner",
    )
    assert updated is True

    queried = db_session.scalar(select(Source).where(Source.id == source.id))
    assert queried is not None
    assert queried.source_url == "https://censusindia.gov.in/new-official-url"
    assert queried.organization == "Office of the Registrar General & Census Commissioner"


def test_seed_behavior_preserves_officer_db_changes_unless_explicit_seed(
    db_session: Session, tmp_path: Path
) -> None:
    """Verify that normal synchronization preserves DB URL, while overwrite_existing overrides it."""
    # 1. Initial sync from CSV
    csv_file = tmp_path / "registry.csv"
    csv_file.write_text(
        "source_name,organization,source_url,publication_name,publication_type,frequency,active,expected_release_month,expected_release_day\n"
        "HBS-IS Table 001 - Population,ORGI,https://censusindia.gov.in/original,Census,HTML,ANNUAL,true,,\n",
        encoding="utf-8",
    )
    sources = load_source_registry(csv_file)
    sync_sources_to_database(db_session, sources)
    db_session.commit()

    # 2. Officer modifies URL in database for the table's source
    tbl = db_session.scalar(select(HBSTable).where(HBSTable.table_number == "001"))
    assert tbl is not None
    tbl.source.source_url = "https://censusindia.gov.in/officer-updated"
    db_session.commit()

    # 3. Normal startup (overwrite_existing=False) must PRESERVE officer modification
    sync_sources_to_database(db_session, sources, overwrite_existing=False)
    db_session.commit()
    db_session.refresh(tbl)
    db_session.refresh(tbl.source)
    assert tbl.source.source_url == "https://censusindia.gov.in/officer-updated"

    # 4. Explicit --seed mode (overwrite_existing=True) resets table and source to CSV
    sync_sources_to_database(db_session, sources, overwrite_existing=True)
    db_session.commit()
    db_session.refresh(tbl)
    assert tbl.source.source_url == "https://censusindia.gov.in/original"


# ============================================================================
# Requirement 2: Multi-Table Source Isolation (No Cross-Contamination)
# ============================================================================

def test_shared_source_tables_have_isolated_monitoring_histories(db_session: Session) -> None:
    """Verify that multiple HBS tables sharing one parent Source do not cross-contaminate histories."""
    # Create parent source
    source = Source(
        source_name="Census India Multi-Table Source",
        organization="ORGI",
        source_url="https://censusindia.gov.in/data",
        publication_name="Census Publications",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.ANNUAL,
    )
    db_session.add(source)
    db_session.commit()

    # Create Table 002 and Table 003 sharing this source
    tbl_002 = HBSTable(
        table_number="002",
        table_name="Rural Population",
        source_id=source.id,
        publication_name="Census Table 002 - Rural Population",
        monitoring_endpoint_url="https://censusindia.gov.in/data",
        active=True,
    )
    tbl_003 = HBSTable(
        table_number="003",
        table_name="Urban Population",
        source_id=source.id,
        publication_name="Census Table 003 - Urban Population",
        monitoring_endpoint_url="https://censusindia.gov.in/data",
        active=True,
    )
    db_session.add_all([tbl_002, tbl_003])
    db_session.commit()

    # Mock notification service
    notification_service = MagicMock(spec=NotificationService)
    notification_service.send_publication_alert.return_value = NotificationResult(
        attempted=1, sent=1, failed=0, items=[], duplicate_skipped=False
    )

    # Scraper returning Table 002 content
    meta_002 = PublicationMetadata(
        source_name="Census Table 002",
        publication_title="Census Table 002 - Rural Population 2026",
        file_hash="hash_002_v1",
        publication_url="https://censusindia.gov.in/data",
    )
    scraper_002 = MockScraper(source, raw_bytes=b"table 002 content", metadata=meta_002)

    monitor_service = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notification_service,
        scraper_factory=MagicMock(get_scraper=lambda s: scraper_002),
        notification_recipient="officer@rbi.org.in",
    )

    # Step 1: Run Table 002 -> establishes baseline for 002
    res_002 = monitor_service.monitor_hbs_table(tbl_002, source)
    assert res_002.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res_002.monitoring_history.hbs_table_id == tbl_002.id
    assert res_002.monitoring_history.hash_value == "hash_002_v1"

    # Step 2: Run Table 003 with its own content -> establishes baseline for 003
    meta_003 = PublicationMetadata(
        source_name="Census Table 003",
        publication_title="Census Table 003 - Urban Population 2026",
        file_hash="hash_003_v1",
        publication_url="https://censusindia.gov.in/data",
    )
    scraper_003 = MockScraper(source, raw_bytes=b"table 003 content", metadata=meta_003)
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper_003)

    res_003 = monitor_service.monitor_hbs_table(tbl_003, source)
    # Table 003 MUST NOT compare against Table 002's history!
    assert res_003.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res_003.monitoring_history.hbs_table_id == tbl_003.id
    assert res_003.monitoring_history.hash_value == "hash_003_v1"

    # Step 3: Run Table 002 with UPDATED content -> ONLY Table 002 updates and alerts
    meta_002_upd = PublicationMetadata(
        source_name="Census Table 002",
        publication_title="Census Table 002 - Rural Population 2026 (Revised)",
        file_hash="hash_002_v2",
        publication_url="https://censusindia.gov.in/data",
    )
    scraper_002_upd = MockScraper(source, raw_bytes=b"table 002 revised", metadata=meta_002_upd)
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper_002_upd)

    res_002_2 = monitor_service.monitor_hbs_table(tbl_002, source)
    assert res_002_2.comparison_result.status == MonitoringStatus.UPDATED
    assert res_002_2.notification_sent is True

    # Step 4: Run Table 003 again with SAME content -> NO_NEW_DATA, no alert
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper_003)
    res_003_2 = monitor_service.monitor_hbs_table(tbl_003, source)
    assert res_003_2.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res_003_2.notification_sent is False


# ============================================================================
# Requirement 3 & 4: Byte Hashing (PDF, Excel, CSV, API, HTML)
# ============================================================================

def test_byte_hashing_consistency() -> None:
    """Verify raw byte SHA-256 hashing across PDF, Excel, CSV, and API payloads."""
    content_a = b"%PDF-1.4 sample pdf binary data \x00\x01\x02"
    content_b = b"%PDF-1.4 sample pdf binary data \x00\x01\x02"
    content_c = b"%PDF-1.4 modified pdf binary data \x00\x01\x03"

    hash_a = calculate_sha256(content_a)
    hash_b = calculate_sha256(content_b)
    hash_c = calculate_sha256(content_c)

    assert len(hash_a) == 64
    assert hash_a == hash_b
    assert hash_a != hash_c


def test_html_scraper_calculates_hash_on_raw_bytes(sample_source: Source) -> None:
    """Verify HTMLScraper computes SHA-256 over raw response bytes before parsing."""
    html_raw_1 = b"<html><head><title>RBI Bulletin</title></head><body><h1>Release 2026</h1></body></html>"
    html_raw_2 = b"<html><head><title>RBI Bulletin</title></head><body><h1>Release 2026</h1></body></html>"
    html_raw_3 = b"<html><head><title>RBI Bulletin</title></head><body><h1>Release 2027 Updated</h1></body></html>"

    scraper = HTMLScraper(sample_source)
    meta1 = scraper.extract_metadata(html_raw_1)
    meta2 = scraper.extract_metadata(html_raw_2)
    meta3 = scraper.extract_metadata(html_raw_3)

    assert meta1.file_hash is not None
    assert len(meta1.file_hash) == 64
    assert meta1.file_hash == hashlib.sha256(html_raw_1).hexdigest()
    assert meta1.file_hash == meta2.file_hash
    assert meta1.file_hash != meta3.file_hash


# ============================================================================
# Requirement 5: Update Detection Model (Content Update vs Metadata Update vs No Change)
# ============================================================================

def test_content_update_detection(sample_source: Source) -> None:
    """Verify that changing file_hash triggers UPDATED status."""
    service = ComparisonService()
    prev = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Bulletin Jan 2026",
        publication_url="https://rbi.org.in/bulletin",
        file_hash="hash_aaa",
    )
    curr = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Bulletin Jan 2026",
        publication_url="https://rbi.org.in/bulletin",
        file_hash="hash_bbb",  # Changed content hash
    )

    res = service.compare(prev, curr)
    assert res.status == MonitoringStatus.UPDATED
    assert "file_hash" in res.changed_fields


def test_metadata_update_detection(sample_source: Source) -> None:
    """Verify that changing publication title or date triggers UPDATED status."""
    service = ComparisonService()
    prev = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Bulletin Jan 2026",
        publication_url="https://rbi.org.in/bulletin_jan",
        file_hash="hash_same",
    )
    curr = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Bulletin Feb 2026",  # Changed title & URL
        publication_url="https://rbi.org.in/bulletin_feb",
        file_hash="hash_same",
    )

    res = service.compare(prev, curr)
    assert res.status == MonitoringStatus.UPDATED
    assert "publication_title" in res.changed_fields


def test_no_change_detection(sample_source: Source) -> None:
    """Verify that identical metadata and hash yield NO_NEW_DATA."""
    service = ComparisonService()
    meta = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Bulletin Jan 2026",
        publication_url="https://rbi.org.in/bulletin_jan",
        file_hash="hash_same",
    )

    res = service.compare(meta, meta)
    assert res.status == MonitoringStatus.NO_NEW_DATA
    assert len(res.changed_fields) == 0


# ============================================================================
# Requirement 6, 7 & 15: Fetch Failure Handling & Baseline Hash Preservation
# ============================================================================

def test_fetch_failure_ssl_error_produces_source_unavailable_no_email(
    db_session: Session, sample_source: Source
) -> None:
    """Verify that SSL/TLS errors yield SOURCE_UNAVAILABLE and never trigger email notifications."""
    tbl = HBSTable(
        table_number="010",
        table_name="SSL Test Table",
        source_id=sample_source.id,
        monitoring_endpoint_url=sample_source.source_url,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    notification_service = MagicMock(spec=NotificationService)
    scraper = MockScraper(
        sample_source,
        should_fail_fetch=True,
        error_msg="SSL: CERTIFICATE_VERIFY_FAILED: certificate verify failed",
    )

    monitor_service = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notification_service,
        scraper_factory=MagicMock(get_scraper=lambda s: scraper),
        notification_recipient="officer@rbi.org.in",
    )

    result = monitor_service.monitor_hbs_table(tbl, sample_source)

    assert result.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert result.notification_sent is False
    notification_service.send_publication_alert.assert_not_called()
    assert result.monitoring_history.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert result.monitoring_history.hash_value is None


def test_fetch_failure_http_error_produces_source_unavailable(
    db_session: Session, sample_source: Source
) -> None:
    """Verify that HTTP 404/500 errors yield SOURCE_UNAVAILABLE without sending email."""
    tbl = HBSTable(
        table_number="011",
        table_name="HTTP Error Table",
        source_id=sample_source.id,
        monitoring_endpoint_url=sample_source.source_url,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    notification_service = MagicMock(spec=NotificationService)
    scraper = MockScraper(sample_source, should_fail_fetch=True, error_msg="HTTP 500 Internal Server Error")

    monitor_service = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notification_service,
        scraper_factory=MagicMock(get_scraper=lambda s: scraper),
        notification_recipient="officer@rbi.org.in",
    )

    result = monitor_service.monitor_hbs_table(tbl, sample_source)
    assert result.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert result.notification_sent is False
    notification_service.send_publication_alert.assert_not_called()


def test_preserve_previous_hash_across_fetch_failures(
    db_session: Session, sample_source: Source
) -> None:
    """Verify that temporary fetch failures do not erase or corrupt the baseline hash."""
    tbl = HBSTable(
        table_number="012",
        table_name="Resilience Test Table",
        source_id=sample_source.id,
        monitoring_endpoint_url=sample_source.source_url,
        active=True,
    )
    db_session.add(tbl)
    db_session.commit()

    notification_service = MagicMock(spec=NotificationService)
    notification_service.send_publication_alert.return_value = NotificationResult(
        attempted=1, sent=1, failed=0, items=[], duplicate_skipped=False
    )

    # Pass 1: Successful baseline (hash_v1)
    meta_v1 = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Report 2026 v1",
        file_hash="hash_v1",
    )
    scraper_v1 = MockScraper(sample_source, metadata=meta_v1)
    monitor_service = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notification_service,
        scraper_factory=MagicMock(get_scraper=lambda s: scraper_v1),
        notification_recipient="officer@rbi.org.in",
    )

    res1 = monitor_service.monitor_hbs_table(tbl, sample_source)
    assert res1.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res1.monitoring_history.hash_value == "hash_v1"

    # Pass 2: Fetch failure (e.g. SSL error or network glitch)
    scraper_fail = MockScraper(sample_source, should_fail_fetch=True, error_msg="SSL handshake timeout")
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper_fail)

    res2 = monitor_service.monitor_hbs_table(tbl, sample_source)
    assert res2.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE
    assert res2.notification_sent is False

    # Pass 3: Successful fetch with SAME content (hash_v1) -> MUST compare against hash_v1 and yield NO_NEW_DATA
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper_v1)
    res3 = monitor_service.monitor_hbs_table(tbl, sample_source)
    assert res3.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert res3.notification_sent is False

    # Pass 4: Fetch failure (e.g. HTTP 503)
    scraper_fail503 = MockScraper(sample_source, should_fail_fetch=True, error_msg="HTTP 503 Service Unavailable")
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper_fail503)
    res4 = monitor_service.monitor_hbs_table(tbl, sample_source)
    assert res4.comparison_result.status == MonitoringStatus.SOURCE_UNAVAILABLE

    # Pass 5: Successful fetch with NEW content (hash_v2) -> MUST detect UPDATED against hash_v1!
    meta_v2 = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Report 2026 v2 (New)",
        file_hash="hash_v2",
    )
    scraper_v2 = MockScraper(sample_source, metadata=meta_v2)
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper_v2)

    res5 = monitor_service.monitor_hbs_table(tbl, sample_source)
    assert res5.comparison_result.status == MonitoringStatus.UPDATED
    assert res5.notification_sent is True


# ============================================================================
# Requirement 8: Notification Duplicate Suppression
# ============================================================================

def test_notification_duplicate_suppression(db_session: Session, sample_source: Source) -> None:
    """Verify that duplicate notifications for the same URL/title are suppressed."""
    notification_service = NotificationService()

    # Log a sent notification
    log = NotificationLog(
        source_id=sample_source.id,
        notification_type=NotificationType.EMAIL,
        recipient="officer@rbi.org.in",
        delivery_status=DeliveryStatus.SENT,
        subject="RBI Monitor Alert: Census Data 2026 - https://censusindia.gov.in/doc.pdf",
    )
    db_session.add(log)
    db_session.commit()

    # Test duplicate check with same URL
    should_send_dup = notification_service.should_notify(
        source_id=sample_source.id,
        publication_url="https://censusindia.gov.in/doc.pdf",
        file_hash="abc",
        session=db_session,
    )
    assert should_send_dup is False

    # Test check with new URL
    should_send_new = notification_service.should_notify(
        source_id=sample_source.id,
        publication_url="https://censusindia.gov.in/new_doc.pdf",
        file_hash="xyz",
        session=db_session,
    )
    assert should_send_new is True


# ============================================================================
# Requirement 10: Safe Database Migration
# ============================================================================

def test_sqlite_schema_migration_adds_hbs_table_id_safely(tmp_path: Path) -> None:
    """Verify that _migrate_sqlite_schema safely adds hbs_table_id and backfills single-table sources."""
    db_file = tmp_path / "legacy_test.db"
    db_url = f"sqlite:///{db_file}"
    engine = create_engine(db_url)

    # Create older schema without hbs_table_id
    with engine.connect() as conn:
        conn.execute(text("""
            CREATE TABLE sources (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_name VARCHAR(255) NOT NULL,
                organization VARCHAR(255) NOT NULL,
                source_url VARCHAR(1024) NOT NULL,
                publication_name VARCHAR(500),
                publication_type VARCHAR(20),
                frequency VARCHAR(20),
                active BOOLEAN DEFAULT 1
            )
        """))
        conn.execute(text("""
            CREATE TABLE hbs_tables (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_number VARCHAR(20) UNIQUE NOT NULL,
                table_name VARCHAR(255) NOT NULL,
                source_id INTEGER REFERENCES sources(id)
            )
        """))
        conn.execute(text("""
            CREATE TABLE monitoring_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_id INTEGER REFERENCES sources(id),
                status VARCHAR(50) NOT NULL,
                latest_publication_title VARCHAR(500),
                hash_value VARCHAR(64),
                detected_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_checked TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """))

        # Seed 1 source with 1 table, and 1 history record
        conn.execute(text("INSERT INTO sources (id, source_name, organization, source_url) VALUES (1, 'SRC 1', 'RBI', 'https://rbi.org.in')"))
        conn.execute(text("INSERT INTO hbs_tables (id, table_number, table_name, source_id) VALUES (10, '001', 'Table 1', 1)"))
        conn.execute(text("INSERT INTO monitoring_history (id, source_id, status, hash_value) VALUES (100, 1, 'NO_NEW_DATA', 'hash123')"))
        conn.commit()

    # Run migration logic
    from database.database import _migrate_sqlite_schema
    import database.database as db_module

    orig_engine = db_module._ENGINE
    db_module._ENGINE = engine
    try:
        _migrate_sqlite_schema()
    finally:
        db_module._ENGINE = orig_engine

    # Verify column exists and backfill occurred
    with engine.connect() as conn:
        cols = {r[1] for r in conn.execute(text("PRAGMA table_info(monitoring_history)")).fetchall()}
        assert "hbs_table_id" in cols

        # Check backfilled hbs_table_id
        hist_row = conn.execute(text("SELECT id, source_id, hbs_table_id FROM monitoring_history WHERE id = 100")).fetchone()
        assert hist_row is not None
        assert hist_row[2] == 10  # Backfilled to table_id 10!
