"""Production-oriented source registry loader and database synchronizer for HBS-IS.

This module reads monitored source configurations from `data/source_registry.csv`,
validates each entry against domain business rules and schema constraints,
and synchronizes source definitions and 182 HBS-IS tables into the database idempotently.
"""

from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Set, Union
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from config.settings import settings
from database.models import (
    AccessMethod,
    APIStatus,
    HBSISDatasetDefinition,
    HBSTable,
    MappingStatus,
    PublicationType,
    Source,
    UpdateFrequency,
)

logger = logging.getLogger(__name__)

DEFAULT_REGISTRY_PATH = settings.data_dir / "source_registry.csv"

REQUIRED_CSV_COLUMNS: Set[str] = {
    "source_name",
    "organization",
    "source_url",
    "publication_name",
    "publication_type",
    "frequency",
    "active",
    "expected_release_month",
    "expected_release_day",
}


class SourceRegistryError(Exception):
    """Custom exception raised when source registry validation or loading fails."""


@dataclass
class RegistryTableItem:
    """Parsed HBS-IS table definition from the source registry CSV."""

    table_number: str
    table_name: str
    source_name: str
    organization: str
    source_url: str
    publication_name: str
    publication_type: PublicationType
    frequency: UpdateFrequency
    active: bool
    expected_release_month: Union[int, None]
    expected_release_day: Union[int, None]
    access_method: AccessMethod = AccessMethod.AUTO
    monitoring_endpoint_url: Union[str, None] = None
    publication_target: Union[str, None] = None
    publication_section: Union[str, None] = None
    publication_variant: Union[str, None] = None
    publication_keywords: Union[str, None] = None
    publication_exclude_keywords: Union[str, None] = None
    api_url: Union[str, None] = None
    api_status: APIStatus = APIStatus.UNKNOWN


def _parse_bool(value: Any, default: bool = True) -> bool:
    """Parse string or primitive into a boolean value."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        return value
    val_str = str(value).strip().lower()
    if val_str in {"1", "true", "yes", "t", "y"}:
        return True
    if val_str in {"0", "false", "no", "f", "n"}:
        return False
    raise SourceRegistryError(f"Invalid boolean value: {value!r}")


def _parse_optional_int(value: Any, field_name: str, min_val: int, max_val: int) -> Union[int, None]:
    """Parse string into an optional bounded integer."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    try:
        val_int = int(value)
    except (ValueError, TypeError) as exc:
        raise SourceRegistryError(
            f"Invalid integer for '{field_name}': {value!r}"
        ) from exc

    if not (min_val <= val_int <= max_val):
        raise SourceRegistryError(
            f"Field '{field_name}' must be between {min_val} and {max_val}, got {val_int}."
        )
    return val_int


def _parse_publication_type(value: str) -> PublicationType:
    """Parse string into a PublicationType enum."""
    if not value or not value.strip():
        return PublicationType.AUTO
    val_clean = value.strip()
    for pub_type in PublicationType:
        if pub_type.value.lower() == val_clean.lower() or pub_type.name.lower() == val_clean.lower():
            return pub_type
    valid_opts = [e.value for e in PublicationType]
    raise SourceRegistryError(
        f"Invalid publication_type: {value!r}. Must be one of {valid_opts}."
    )


def _parse_access_method(value: Any) -> AccessMethod:
    """Parse string into an AccessMethod enum."""
    if not value or not str(value).strip():
        return AccessMethod.AUTO
    val_clean = str(value).strip().upper()
    for m in AccessMethod:
        if m.value.upper() == val_clean or m.name.upper() == val_clean:
            return m
    return AccessMethod.AUTO


def _parse_api_status(value: Any) -> APIStatus:
    """Parse string into an APIStatus enum."""
    if not value or not str(value).strip():
        return APIStatus.UNKNOWN
    val_clean = str(value).strip().upper()
    for s in APIStatus:
        if s.value.upper() == val_clean or s.name.upper() == val_clean:
            return s
    return APIStatus.UNKNOWN


def _parse_frequency(value: str) -> UpdateFrequency:
    """Parse string into an UpdateFrequency enum."""
    if not value or not value.strip():
        raise SourceRegistryError("frequency cannot be empty.")
    val_clean = value.strip().upper()
    for freq in UpdateFrequency:
        if freq.value == val_clean or freq.name == val_clean:
            return freq
    valid_opts = [e.value for e in UpdateFrequency]
    raise SourceRegistryError(
        f"Invalid frequency: {value!r}. Must be one of {valid_opts}."
    )


def _validate_url(url: str) -> str:
    """Validate that url is non-empty and uses http or https scheme."""
    if not url or not url.strip():
        raise SourceRegistryError("source_url cannot be empty.")
    clean_url = url.strip()
    parsed = urlparse(clean_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SourceRegistryError(f"Invalid HTTP/HTTPS source_url: {clean_url!r}")
    return clean_url


def extract_table_number(source_name: str, index_fallback: int = 1) -> tuple[str, str]:
    """Extract table number and table name from source_name string."""
    name_clean = source_name.strip()
    # Match patterns like 'HBS-IS Table 001 - Title' or 'Table 1 - Title'
    match = re.search(r"(?:HBS-IS\s+)?Table\s+(\d+)\s*[-:]?\s*(.*)", name_clean, re.IGNORECASE)
    if match:
        tbl_num = f"{int(match.group(1)):03d}"
        tbl_name = match.group(2).strip() or name_clean
        return tbl_num, tbl_name

    # Fallback to index if no explicit table number in title
    return f"{index_fallback:03d}", name_clean


def validate_source_registry(path: Union[str, Path] = DEFAULT_REGISTRY_PATH) -> None:
    """Validate the source registry CSV file structure and business rules.

    Raises:
        SourceRegistryError: If file is missing, empty, or fails validation checks.
    """
    registry_file = Path(path)
    if not registry_file.is_file():
        raise SourceRegistryError(f"Source registry CSV file not found at: {registry_file}")

    with open(registry_file, mode="r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise SourceRegistryError("Source registry CSV is empty or missing headers.")

        fieldnames_set = set(reader.fieldnames)
        missing_headers = REQUIRED_CSV_COLUMNS - fieldnames_set
        if missing_headers:
            raise SourceRegistryError(
                f"Missing required CSV header columns: {sorted(missing_headers)}"
            )

        seen_table_numbers: Set[str] = set()

        for line_num, row in enumerate(reader, start=2):
            source_name = (row.get("source_name") or "").strip()
            if not source_name:
                raise SourceRegistryError(f"Row {line_num}: 'source_name' cannot be empty.")

            organization = (row.get("organization") or "").strip()
            if not organization:
                raise SourceRegistryError(f"Row {line_num}: 'organization' cannot be empty.")

            publication_name = (row.get("publication_name") or "").strip()
            if not publication_name:
                raise SourceRegistryError(f"Row {line_num}: 'publication_name' cannot be empty.")

            raw_url = row.get("source_url") or ""
            _validate_url(raw_url)

            tbl_num, _ = extract_table_number(source_name, index_fallback=line_num - 1)
            if tbl_num in seen_table_numbers:
                raise SourceRegistryError(f"Row {line_num}: Duplicate HBS-IS table_number found: {tbl_num!r}")
            seen_table_numbers.add(tbl_num)

            _parse_publication_type(row.get("publication_type") or "")
            _parse_frequency(row.get("frequency") or "")
            _parse_bool(row.get("active"))
            _parse_optional_int(row.get("expected_release_month"), "expected_release_month", 1, 12)
            _parse_optional_int(row.get("expected_release_day"), "expected_release_day", 1, 31)


def load_source_registry(path: Union[str, Path] = DEFAULT_REGISTRY_PATH) -> List[RegistryTableItem]:
    """Load and parse monitored HBS-IS tables from CSV into RegistryTableItem models.

    Args:
        path: Path to the source registry CSV file.

    Returns:
        List of parsed `RegistryTableItem` objects.

    Raises:
        SourceRegistryError: If validation fails or file reading encounters errors.
    """
    registry_file = Path(path)
    validate_source_registry(registry_file)

    items: List[RegistryTableItem] = []
    with open(registry_file, mode="r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        for idx, row in enumerate(reader, start=1):
            source_name = (row["source_name"] or "").strip()
            tbl_num, tbl_name = extract_table_number(source_name, index_fallback=idx)

            raw_endpoint_url = (row.get("monitoring_endpoint_url") or "").strip() or None
            raw_target = (row.get("publication_target") or "").strip() or None
            raw_section = (row.get("publication_section") or "").strip() or None
            raw_variant = (row.get("publication_variant") or "").strip() or None
            raw_keywords = (row.get("publication_keywords") or "").strip() or None
            raw_exclude = (row.get("publication_exclude_keywords") or "").strip() or None
            raw_api_url = (row.get("api_url") or "").strip() or None
            item = RegistryTableItem(
                table_number=tbl_num,
                table_name=tbl_name,
                source_name=source_name,
                organization=(row["organization"] or "").strip(),
                source_url=_validate_url(row["source_url"]),
                publication_name=(row["publication_name"] or "").strip(),
                publication_type=_parse_publication_type(row["publication_type"]),
                frequency=_parse_frequency(row["frequency"]),
                active=_parse_bool(row.get("active")),
                expected_release_month=_parse_optional_int(
                    row.get("expected_release_month"), "expected_release_month", 1, 12
                ),
                expected_release_day=_parse_optional_int(
                    row.get("expected_release_day"), "expected_release_day", 1, 31
                ),
                access_method=_parse_access_method(row.get("access_method")),
                monitoring_endpoint_url=raw_endpoint_url,
                publication_target=raw_target,
                publication_section=raw_section,
                publication_variant=raw_variant,
                publication_keywords=raw_keywords,
                publication_exclude_keywords=raw_exclude,
                api_url=raw_api_url,
                api_status=_parse_api_status(row.get("api_status")),
            )
            items.append(item)

    logger.info("Successfully loaded %d HBS-IS table definitions from %s", len(items), registry_file)
    return items


def sync_sources_to_database(
    session: Session,
    registry_items: List[RegistryTableItem],
    overwrite_existing: bool = False,
) -> dict[str, int]:
    """Synchronize source objects and 182 HBS-IS tables into the database idempotently.

    1. Deduplicates unique `Source` records by `(organization, source_url)`.
    2. Inserts new sources or updates existing sources (if overwrite_existing=True).
    3. Creates or updates `HBSTable` records mapped to their parent `Source`.
    4. Protects officer-managed database edits when overwrite_existing=False.

    Args:
        session: Active SQLAlchemy session.
        registry_items: List of `RegistryTableItem` definitions.
        overwrite_existing: If True, overwrite existing database fields with CSV values.
                           If False, preserve officer modifications made via dashboard.

    Returns:
        Dictionary with synchronization summary metrics.
    """
    if not registry_items:
        logger.info("No registry items provided for synchronization.")
        return {
            "csv_rows": 0,
            "unique_sources": 0,
            "inserted_sources": 0,
            "updated_sources": 0,
            "hbs_tables": 0,
            "inserted_tables": 0,
            "updated_tables": 0,
            "inserted": 0,
            "updated": 0,
            "total": 0,
        }

    # Step 1: Group registry items by unique (organization, source_url)
    unique_sources_map: dict[tuple[str, str], RegistryTableItem] = {}
    for item in registry_items:
        key = (item.organization, item.source_url)
        if key not in unique_sources_map:
            unique_sources_map[key] = item

    # Step 2: Synchronize Source entities
    inserted_sources = 0
    updated_sources = 0
    source_orm_map: dict[tuple[str, str], Source] = {}

    for (org, url), item in unique_sources_map.items():
        existing_src = session.scalar(
            select(Source).where(Source.organization == org, Source.source_url == url)
        )
        if not existing_src:
            existing_src = session.scalar(select(Source).where(Source.source_url == url))

        if existing_src:
            if overwrite_existing:
                existing_src.organization = org
                existing_src.source_url = url
                existing_src.source_name = f"{org} Data Source" if "HBS-IS Table" in item.source_name else item.source_name
                existing_src.publication_name = item.publication_name
                existing_src.publication_type = item.publication_type
                existing_src.frequency = item.frequency
                existing_src.active = item.active
                existing_src.access_method = item.access_method
                existing_src.api_url = item.api_url
                existing_src.api_status = item.api_status
                updated_sources += 1
            source_orm_map[(org, url)] = existing_src
        else:
            new_src = Source(
                source_name=f"{org} Data Source" if "HBS-IS Table" in item.source_name else item.source_name,
                organization=org,
                source_url=url,
                publication_name=item.publication_name,
                publication_type=item.publication_type,
                frequency=item.frequency,
                active=item.active,
                expected_release_month=item.expected_release_month,
                expected_release_day=item.expected_release_day,
                access_method=item.access_method,
                api_url=item.api_url,
                api_status=item.api_status,
            )
            session.add(new_src)
            inserted_sources += 1
            source_orm_map[(org, url)] = new_src

    session.flush()

    # Step 3: Synchronize HBSTable entities and HBSISDatasetDefinition records
    inserted_tables = 0
    updated_tables = 0

    for item in registry_items:
        parent_src = source_orm_map[(item.organization, item.source_url)]
        existing_tbl = session.scalar(
            select(HBSTable).where(HBSTable.table_number == item.table_number)
        )
        if existing_tbl:
            if overwrite_existing:
                if not existing_tbl.table_name:
                    existing_tbl.table_name = item.table_name
                if not getattr(existing_tbl, "organization", None):
                    existing_tbl.organization = item.organization
                if not getattr(existing_tbl, "website_url", None):
                    existing_tbl.website_url = item.monitoring_endpoint_url or item.source_url
                if not getattr(existing_tbl, "publication_title", None):
                    existing_tbl.publication_title = item.publication_target or item.publication_name or item.table_name
                existing_tbl.publication_name = item.publication_name
                existing_tbl.publication_type = item.publication_type
                existing_tbl.frequency = item.frequency
                existing_tbl.active = item.active
                existing_tbl.expected_release_month = item.expected_release_month
                existing_tbl.expected_release_day = item.expected_release_day
                existing_tbl.access_method = item.access_method
                existing_tbl.monitoring_endpoint_url = item.monitoring_endpoint_url or item.source_url
                if item.publication_target is not None:
                    existing_tbl.publication_target = item.publication_target
                if item.publication_section is not None:
                    existing_tbl.publication_section = item.publication_section
                if item.publication_variant is not None:
                    existing_tbl.publication_variant = item.publication_variant
                if item.publication_keywords is not None:
                    existing_tbl.publication_keywords = item.publication_keywords
                if item.publication_exclude_keywords is not None:
                    existing_tbl.publication_exclude_keywords = item.publication_exclude_keywords
                existing_tbl.api_url = item.api_url
                existing_tbl.api_status = item.api_status
                existing_tbl.source_id = parent_src.id
                updated_tables += 1
            target_tbl = existing_tbl
        else:
            new_tbl = HBSTable(
                table_number=item.table_number,
                table_name=item.table_name,
                organization=item.organization,
                website_url=item.monitoring_endpoint_url or item.source_url,
                publication_title=item.publication_target or item.publication_name or item.table_name,
                publication_name=item.publication_name,
                publication_type=item.publication_type,
                frequency=item.frequency,
                active=item.active,
                expected_release_month=item.expected_release_month,
                expected_release_day=item.expected_release_day,
                access_method=item.access_method,
                monitoring_endpoint_url=item.monitoring_endpoint_url or item.source_url,
                publication_target=item.publication_target,
                publication_section=item.publication_section,
                publication_variant=item.publication_variant,
                publication_keywords=item.publication_keywords,
                publication_exclude_keywords=item.publication_exclude_keywords,
                api_url=item.api_url,
                api_status=item.api_status,
                source_id=parent_src.id,
            )
            session.add(new_tbl)
            target_tbl = new_tbl
            inserted_tables += 1

        session.flush()

        # Step 4: Ensure HBSISDatasetDefinition exists with UNMAPPED status
        existing_ds_def = session.scalar(
            select(HBSISDatasetDefinition).where(
                HBSISDatasetDefinition.hbs_is_table_id == target_tbl.id
            )
        )
        if not existing_ds_def:
            new_ds_def = HBSISDatasetDefinition(
                hbs_is_table_id=target_tbl.id,
                mapping_status=MappingStatus.UNMAPPED,
                active=True,
            )
            session.add(new_ds_def)

    session.flush()

    summary = {
        "csv_rows": len(registry_items),
        "unique_sources": len(unique_sources_map),
        "inserted_sources": inserted_sources,
        "updated_sources": updated_sources,
        "hbs_tables": len(registry_items),
        "inserted_tables": inserted_tables,
        "updated_tables": updated_tables,
        "inserted": inserted_tables if inserted_tables > 0 else inserted_sources,
        "updated": updated_tables if updated_tables > 0 else updated_sources,
        "total": len(registry_items),
    }

    logger.info(
        "Source registry synchronization completed:\n"
        "- CSV rows: %d\n"
        "- unique sources: %d\n"
        "- HBS-IS tables: %d\n"
        "- inserted sources: %d\n"
        "- updated sources: %d\n"
        "- inserted tables: %d\n"
        "- updated tables: %d",
        summary["csv_rows"],
        summary["unique_sources"],
        summary["hbs_tables"],
        summary["inserted_sources"],
        summary["updated_sources"],
        summary["inserted_tables"],
        summary["updated_tables"],
    )

    return summary


__all__ = [
    "RegistryTableItem",
    "SourceRegistryError",
    "extract_table_number",
    "load_source_registry",
    "sync_sources_to_database",
    "validate_source_registry",
]
