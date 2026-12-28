"""Tests for monitoring orchestration and comparison services."""

from __future__ import annotations

from unittest.mock import MagicMock
from sqlalchemy.orm import Session

from database.models import MonitoringStatus, Source
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from services.comparison_service import ComparisonService
from services.monitor_service import MonitorService
from services.notification_service import NotificationService


class DummyScraper(BaseScraper):
    """Test mock scraper returning controllable metadata."""

    def __init__(self, source: Source, metadata: PublicationMetadata) -> None:
        super().__init__(source)
        self._metadata = metadata

    def fetch(self) -> bytes:
        return b"<html><body><h1>Test Publication 2026</h1></body></html>"

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        return self._metadata

    def validate(self, metadata: PublicationMetadata) -> bool:
        return True


def test_monitor_service_first_run_establishes_baseline(
    db_session: Session, sample_source: Source
) -> None:
    """Verify that initial run records baseline without sending notification."""
    metadata = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Test Title",
        publication_url="https://example.com/test",
        publication_year=2026,
        file_hash="hash_v1",
    )
    scraper = DummyScraper(sample_source, metadata)
    notification_service = MagicMock(spec=NotificationService)

    monitor_service = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notification_service,
        scraper_factory=MagicMock(get_scraper=lambda s: scraper),
        notification_recipient="test@example.com",
    )

    result = monitor_service.monitor_source(sample_source)

    assert result.comparison_result is not None
    assert result.comparison_result.status == MonitoringStatus.NO_NEW_DATA
    assert result.notification_sent is False
    assert result.monitoring_history is not None
    assert result.monitoring_history.hash_value == "hash_v1"
    notification_service.send_publication_alert.assert_not_called()


def test_monitor_service_subsequent_run_detects_update(
    db_session: Session, sample_source: Source
) -> None:
    """Verify that subsequent run with changed content triggers update alert."""
    from services.notification_service import NotificationRecipientResult, NotificationResult

    # First run (Baseline)
    meta1 = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Test Title v1",
        file_hash="hash_v1",
    )
    scraper1 = DummyScraper(sample_source, meta1)
    notification_service = MagicMock(spec=NotificationService)
    notification_service.send_publication_alert.return_value = NotificationResult(
        attempted=1,
        sent=1,
        failed=0,
        items=[NotificationRecipientResult(recipient="test@example.com", sent=True, error_message=None)],
        duplicate_skipped=False,
    )

    monitor_service = MonitorService(
        session=db_session,
        comparison_service=ComparisonService(),
        notification_service=notification_service,
        scraper_factory=MagicMock(get_scraper=lambda s: scraper1),
        notification_recipient="test@example.com",
    )
    monitor_service.monitor_source(sample_source)

    # Second run with update
    meta2 = PublicationMetadata(
        source_name=sample_source.source_name,
        publication_title="Test Title v2 (Updated)",
        file_hash="hash_v2",
    )
    scraper2 = DummyScraper(sample_source, meta2)
    monitor_service._source_access_manager.scraper_factory = MagicMock(get_scraper=lambda s: scraper2)

    result2 = monitor_service.monitor_source(sample_source)

    assert result2.comparison_result is not None
    assert result2.comparison_result.status == MonitoringStatus.UPDATED
    assert result2.notification_sent is True
    notification_service.send_publication_alert.assert_called_once()
