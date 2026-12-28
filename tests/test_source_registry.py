"""Unit tests for the source registry CSV loader and synchronizer."""

from __future__ import annotations

from pathlib import Path
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import PublicationType, Source, UpdateFrequency
from database.source_registry import (
    SourceRegistryError,
    load_source_registry,
    sync_sources_to_database,
    validate_source_registry,
)


def test_load_valid_source_registry(tmp_path: Path) -> None:
    """Verify loading a valid CSV returns populated Source instances."""
    csv_file = tmp_path / "source_registry.csv"
    csv_file.write_text(
        "source_name,organization,source_url,publication_name,publication_type,frequency,active,expected_release_month,expected_release_day\n"
        "Test Source,Test Org,https://example.com/data,Test Pub,HTML,MONTHLY,true,6,15\n",
        encoding="utf-8",
    )

    sources = load_source_registry(csv_file)
    assert len(sources) == 1
    src = sources[0]
    assert src.source_name == "Test Source"
    assert src.organization == "Test Org"
    assert src.source_url == "https://example.com/data"
    assert src.publication_name == "Test Pub"
    assert src.publication_type == PublicationType.HTML
    assert src.frequency == UpdateFrequency.MONTHLY
    assert src.active is True
    assert src.expected_release_month == 6
    assert src.expected_release_day == 15


def test_validate_duplicate_table_number_raises(tmp_path: Path) -> None:
    """Verify duplicate table numbers in CSV raise SourceRegistryError."""
    csv_file = tmp_path / "duplicate.csv"
    csv_file.write_text(
        "source_name,organization,source_url,publication_name,publication_type,frequency,active,expected_release_month,expected_release_day\n"
        "HBS-IS Table 001 - Source 1,Org 1,https://example.com/dup1,Pub 1,HTML,DAILY,true,,\n"
        "HBS-IS Table 001 - Source 2,Org 2,https://example.com/dup2,Pub 2,PDF,WEEKLY,true,,\n",
        encoding="utf-8",
    )

    with pytest.raises(SourceRegistryError, match="Duplicate HBS-IS table_number"):
        validate_source_registry(csv_file)


def test_validate_missing_headers_raises(tmp_path: Path) -> None:
    """Verify CSV with missing required columns raises SourceRegistryError."""
    csv_file = tmp_path / "invalid_header.csv"
    csv_file.write_text("source_name,organization\nData,Org\n", encoding="utf-8")

    with pytest.raises(SourceRegistryError, match="Missing required CSV header columns"):
        validate_source_registry(csv_file)


def test_sync_sources_to_database_idempotent(db_session: Session, tmp_path: Path) -> None:
    """Verify sync_sources_to_database updates existing rows and inserts new rows cleanly."""
    csv_file = tmp_path / "source_registry.csv"
    csv_file.write_text(
        "source_name,organization,source_url,publication_name,publication_type,frequency,active,expected_release_month,expected_release_day\n"
        "HBS-IS Table 001 - Initial Name,Org,https://example.com/sync,Pub,HTML,MONTHLY,true,,\n",
        encoding="utf-8",
    )

    sources = load_source_registry(csv_file)
    stats1 = sync_sources_to_database(db_session, sources)
    db_session.commit()
    assert stats1["inserted_tables"] == 1

    stored1 = db_session.scalar(select(Source).where(Source.source_url == "https://example.com/sync"))
    assert stored1 is not None
    initial_id = stored1.id

    # Re-sync with overwrite_existing=True
    csv_file.write_text(
        "source_name,organization,source_url,publication_name,publication_type,frequency,active,expected_release_month,expected_release_day\n"
        "HBS-IS Table 001 - Updated Name,Org,https://example.com/sync,Pub,HTML,MONTHLY,true,,\n",
        encoding="utf-8",
    )
    updated_sources = load_source_registry(csv_file)
    stats2 = sync_sources_to_database(db_session, updated_sources, overwrite_existing=True)
    db_session.commit()
    assert stats2["updated_tables"] == 1

    stored2 = db_session.scalar(select(Source).where(Source.source_url == "https://example.com/sync"))
    assert stored2 is not None
    assert stored2.id == initial_id  # Primary key preserved!
