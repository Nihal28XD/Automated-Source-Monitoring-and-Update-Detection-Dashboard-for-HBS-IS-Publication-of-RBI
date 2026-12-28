"""Seed script for populating source metadata from source_registry.csv into the database."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict, Optional

from database.database import create_database, get_engine, session_scope
from database.source_registry import (
    DEFAULT_REGISTRY_PATH,
    SourceRegistryError,
    load_source_registry,
    sync_sources_to_database,
    validate_source_registry,
)

logger = logging.getLogger(__name__)


def seed_sources(
    registry_path: Optional[Path] = None,
    overwrite_existing: bool = False,
) -> Dict[str, int]:
    """Synchronize monitored sources from source_registry.csv into the database idempotently.

    Validation is performed before opening any database session or modifying tables.

    Args:
        registry_path: Optional custom path to source_registry.csv.
        overwrite_existing: If True, overwrite existing database fields with CSV values.

    Returns:
        Dictionary containing counts for 'inserted', 'updated', and 'total'.

    Raises:
        SourceRegistryError: If validation or loading fails.
    """
    if not overwrite_existing and str(get_engine().url).startswith("sqlite"):
        create_database()
    target_path = registry_path or DEFAULT_REGISTRY_PATH
    logger.info("Starting source registry synchronization from: %s", target_path)

    # 1. Validate CSV before database session operations
    try:
        validate_source_registry(target_path)
    except SourceRegistryError as exc:
        logger.error("Source registry validation failed for %s: %s", target_path, exc)
        raise

    # 2. Load Registry items from CSV
    try:
        items = load_source_registry(target_path)
    except SourceRegistryError as exc:
        logger.error("Source registry loading failed for %s: %s", target_path, exc)
        raise

    logger.info("Loaded %d items from registry file.", len(items))

    # 3. Synchronize cleanly inside session scope (idempotent, preserves PKs, no auto-deletion)
    with session_scope() as session:
        stats = sync_sources_to_database(session, items, overwrite_existing=overwrite_existing)
        logger.info(
            "Source registry synchronization complete: %d CSV rows, %d unique sources, %d HBS-IS tables.",
            stats["csv_rows"],
            stats["unique_sources"],
            stats["hbs_tables"],
        )
        return stats


if __name__ == "__main__":
    seed_sources()
