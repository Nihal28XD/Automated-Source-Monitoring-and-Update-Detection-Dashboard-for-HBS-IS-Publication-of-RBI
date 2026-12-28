"""Tests for database models and persistence logic."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    MonitoringHistory,
    MonitoringStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)


def test_create_and_query_source(db_session: Session) -> None:
    """Verify creating and retrieving a Source model."""
    source = Source(
        source_name="Monetary Policy",
        organization="RBI",
        source_url="https://example.com/mp",
        publication_name="Monetary Policy Report",
        publication_type=PublicationType.HTML,
        frequency=UpdateFrequency.MONTHLY,
    )
    db_session.add(source)
    db_session.commit()

    queried = db_session.scalars(select(Source).where(Source.source_name == "Monetary Policy")).first()
    assert queried is not None
    assert queried.publication_name == "Monetary Policy Report"
    assert queried.active is True


def test_source_monitoring_history_relationship(db_session: Session, sample_source: Source) -> None:
    """Verify relationship between Source and MonitoringHistory."""
    history = MonitoringHistory(
        source_id=sample_source.id,
        status=MonitoringStatus.UPDATED,
        latest_publication_title="Test Publication 2026",
        latest_publication_year=2026,
        hash_value="abc123hash",
    )
    db_session.add(history)
    db_session.commit()

    db_session.refresh(sample_source)
    assert len(sample_source.monitoring_histories) == 1
    assert sample_source.monitoring_histories[0].status == MonitoringStatus.UPDATED
