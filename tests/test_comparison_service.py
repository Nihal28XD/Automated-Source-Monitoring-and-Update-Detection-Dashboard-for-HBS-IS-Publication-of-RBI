"""Unit tests for ComparisonService logic."""

from __future__ import annotations

from database.models import MonitoringStatus
from scrapers.base_scraper import PublicationMetadata
from services.comparison_service import ComparisonService


def test_first_run_establishes_baseline() -> None:
    """Verify first-time monitoring check returns NO_NEW_DATA to avoid baseline alerts."""
    service = ComparisonService()
    current = PublicationMetadata(
        source_name="Monetary Policy Report",
        publication_title="Monetary Policy Report 2026",
        publication_url="https://rbi.org.in/mpr.pdf",
        file_hash="a" * 64,
    )

    result = service.compare(previous=None, current=current)
    assert result.status == MonitoringStatus.NO_NEW_DATA
    assert result.summary == "Initial baseline metadata established."
    assert result.changed_fields == []


def test_same_publication_returns_no_new_data() -> None:
    """Verify identical current and previous metadata returns NO_NEW_DATA."""
    service = ComparisonService()
    prev = PublicationMetadata(
        source_name="Monetary Policy Report",
        publication_title="Monetary Policy Report 2026",
        publication_url="https://rbi.org.in/mpr.pdf",
        file_hash="a" * 64,
    )
    curr = PublicationMetadata(
        source_name="Monetary Policy Report",
        publication_title="Monetary Policy Report 2026",
        publication_url="https://rbi.org.in/mpr.pdf",
        file_hash="A" * 64,  # Case-insensitive hash match
    )

    result = service.compare(previous=prev, current=curr)
    assert result.status == MonitoringStatus.NO_NEW_DATA
    assert result.changed_fields == []


def test_changed_hash_returns_updated() -> None:
    """Verify changed file_hash flags UPDATED status."""
    service = ComparisonService()
    prev = PublicationMetadata(
        source_name="Monetary Policy Report",
        publication_title="Monetary Policy Report 2026",
        publication_url="https://rbi.org.in/mpr.pdf",
        file_hash="a" * 64,
    )
    curr = PublicationMetadata(
        source_name="Monetary Policy Report",
        publication_title="Monetary Policy Report 2026",
        publication_url="https://rbi.org.in/mpr.pdf",
        file_hash="b" * 64,
    )

    result = service.compare(previous=prev, current=curr)
    assert result.status == MonitoringStatus.UPDATED
    assert "file_hash" in result.changed_fields


def test_new_publication_url_returns_updated() -> None:
    """Verify new publication URL flags UPDATED status."""
    service = ComparisonService()
    prev = PublicationMetadata(
        source_name="WSS",
        publication_title="WSS Report",
        publication_url="https://rbi.org.in/wss_v1.pdf",
    )
    curr = PublicationMetadata(
        source_name="WSS",
        publication_title="WSS Report",
        publication_url="https://rbi.org.in/wss_v2.pdf",
    )

    result = service.compare(previous=prev, current=curr)
    assert result.status == MonitoringStatus.UPDATED
    assert "publication_url" in result.changed_fields


def test_missing_current_metadata_returns_error() -> None:
    """Verify None current metadata returns ERROR status safely."""
    service = ComparisonService()
    result = service.compare(previous=None, current=None)
    assert result.status == MonitoringStatus.ERROR
