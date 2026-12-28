"""Service responsible for comparing current metadata against stored metadata."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import MonitoringHistory, MonitoringStatus, Source
from scrapers.base_scraper import PublicationMetadata
from utils.helpers import normalize_to_utc, now_utc


@dataclass
class ComparisonResult:
    """Structured result for a publication metadata comparison."""

    status: MonitoringStatus
    changed_fields: List[str]
    old_values: Dict[str, Optional[Any]]
    new_values: Dict[str, Optional[Any]]
    summary: str
    timestamp: datetime
    primary_change_type: Optional[str] = None
    change_details_json: Optional[str] = None

    @property
    def change_detected(self) -> bool:
        """Indicate whether an update or change was detected."""
        return (
            self.status in (
                MonitoringStatus.UPDATED,
                MonitoringStatus.NEW_PUBLICATION,
                MonitoringStatus.CONTENT_CHANGED,
            )
            or bool(self.changed_fields)
        )

    @property
    def is_updated(self) -> bool:
        """Indicate whether status represents an updated publication or content."""
        return self.status in (
            MonitoringStatus.UPDATED,
            MonitoringStatus.NEW_PUBLICATION,
            MonitoringStatus.CONTENT_CHANGED,
        )


class ComparisonService:
    """Compare newly scraped metadata against stored historical metadata.

    Determines whether content has changed (`UPDATED`), remained unchanged (`NO_NEW_DATA`),
    or established a baseline on initial run.
    """

    COMPARE_FIELDS: Sequence[str] = (
        "file_hash",
        "publication_url",
        "publication_title",
        "publication_period",
        "publication_date",
        "publication_year",
        "etag",
        "last_modified",
    )

    def __init__(self) -> None:
        """Initialize ComparisonService."""
        self.logger = logging.getLogger(self.__class__.__name__)
        self.logger.debug("ComparisonService initialized")

    def get_latest_history(
        self,
        source_id: int,
        session: Session,
        hbs_table_id: Optional[int] = None,
    ) -> Optional[MonitoringHistory]:
        """Fetch the most recent successful MonitoringHistory record for an HBS table or source.

        Args:
            source_id: Source database primary key.
            session: Active SQLAlchemy session.
            hbs_table_id: Optional HBS table database primary key.

        Returns:
            The most recent successful MonitoringHistory instance or None if no valid history exists.
        """
        statement = select(MonitoringHistory).where(
            MonitoringHistory.status.in_([MonitoringStatus.UPDATED, MonitoringStatus.NO_NEW_DATA])
        )
        if hbs_table_id is not None:
            statement = statement.where(MonitoringHistory.hbs_table_id == hbs_table_id)
        else:
            statement = statement.where(MonitoringHistory.source_id == source_id)

        statement = statement.order_by(MonitoringHistory.detected_at.desc())
        return session.scalars(statement).first()

    def compare_source(
        self,
        source: Source,
        current_metadata: PublicationMetadata,
        session: Session,
        hbs_table_id: Optional[int] = None,
    ) -> ComparisonResult:
        """Query latest database history for an HBS table/source and perform comparison against current metadata."""
        latest_history = self.get_latest_history(source.id, session, hbs_table_id=hbs_table_id)
        current_baseline_hash: Optional[str] = None
        if hbs_table_id:
            try:
                from database.models import MonitoringState
                m_state = session.scalar(
                    select(MonitoringState).where(MonitoringState.table_id == hbs_table_id)
                )
                if m_state and m_state.current_sha256:
                    current_baseline_hash = m_state.current_sha256
            except Exception:
                current_baseline_hash = None

        previous_metadata: Optional[PublicationMetadata] = None
        effective_hash = current_baseline_hash or (latest_history.hash_value if latest_history else None)
        if latest_history is not None or current_baseline_hash is not None:
            previous_metadata = PublicationMetadata(
                source_name=source.source_name,
                publication_title=latest_history.latest_publication_title if latest_history else None,
                publication_period=getattr(latest_history, "publication_period", None) if latest_history else None,
                publication_url=latest_history.latest_publication_url if latest_history else None,
                publication_year=latest_history.latest_publication_year if latest_history else None,
                publication_date=latest_history.publication_date if latest_history else None,
                file_hash=effective_hash,
                etag=latest_history.etag if latest_history else None,
                last_modified=latest_history.last_modified if latest_history else None,
            )
        return self.compare(previous_metadata, current_metadata)

    def compare(
        self,
        previous: Optional[PublicationMetadata],
        current: PublicationMetadata,
    ) -> ComparisonResult:
        """Compare previous and current publication metadata.

        Args:
            previous: Previously stored publication metadata, or None if first run.
            current: Newly scraped publication metadata.

        Returns:
            A :class:`ComparisonResult` describing the comparison outcome.
        """
        timestamp = datetime.now(timezone.utc)
        source_name = current.source_name if current else "Unknown"

        self.logger.info(
            "Metadata Comparison | source_name=%r | previous_title=%r | previous_url=%s | previous_hash=%s | current_title=%r | current_url=%s | current_hash=%s",
            source_name,
            previous.publication_title if previous else "None",
            previous.publication_url if previous else "None",
            previous.file_hash if previous else "None",
            current.publication_title if current else "None",
            current.publication_url if current else "None",
            current.file_hash if current else "None",
        )

        # 1. Handle missing/invalid current metadata
        if current is None:
            self.logger.warning("Current metadata is None for source=%s", source_name)
            return ComparisonResult(
                status=MonitoringStatus.ERROR,
                changed_fields=[],
                old_values={},
                new_values={},
                summary="Current metadata is missing.",
                timestamp=timestamp,
            )

        # 2. Handle first-time baseline run (previous is None or lacks historical values)
        if previous is None or self._is_empty_metadata(previous):
            self.logger.info(
                "Initial run for source=%s. Establishing baseline without alert notification.",
                source_name,
            )
            return ComparisonResult(
                status=MonitoringStatus.NO_NEW_DATA,
                changed_fields=[],
                old_values={},
                new_values={},
                summary="Initial baseline metadata established.",
                timestamp=timestamp,
            )


        try:
            changed_fields: List[str] = []
            old_values: Dict[str, Optional[Any]] = {}
            new_values: Dict[str, Optional[Any]] = {}

            for field_name in self.COMPARE_FIELDS:
                old_val = getattr(previous, field_name, None)
                new_val = getattr(current, field_name, None)
                old_values[field_name] = old_val
                new_values[field_name] = new_val

                if self.has_changed(field_name, old_val, new_val):
                    changed_fields.append(field_name)
                    self.logger.debug(
                        "Field change detected for source=%s field=%s: old=%r -> new=%r",
                        source_name,
                        field_name,
                        old_val,
                        new_val,
                    )

            if changed_fields:
                is_edition_change = any(
                    f in changed_fields
                    for f in [
                        "publication_title",
                        "publication_period",
                        "edition",
                        "publication_year",
                        "publication_date",
                        "publication_url",
                    ]
                )
                status = (
                    MonitoringStatus.NEW_PUBLICATION
                    if is_edition_change
                    else MonitoringStatus.CONTENT_CHANGED
                )
            else:
                status = MonitoringStatus.NO_NEW_DATA
            summary = self.generate_change_summary(
                status=status,
                changed_fields=changed_fields,
                old_values=old_values,
                new_values=new_values,
            )

            self.logger.info(
                "Comparison complete for source=%s | status=%s | changed_fields=%s | reason=%s",
                source_name,
                status.value,
                changed_fields,
                summary,
            )

            return ComparisonResult(
                status=status,
                changed_fields=changed_fields,
                old_values=old_values,
                new_values=new_values,
                summary=summary,
                timestamp=timestamp,
            )
        except Exception as exc:
            self.logger.exception(
                "Error during metadata comparison for source=%s", source_name
            )
            return ComparisonResult(
                status=MonitoringStatus.ERROR,
                changed_fields=[],
                old_values={},
                new_values={},
                summary=f"Comparison error: {exc}",
                timestamp=timestamp,
            )

    def has_changed(
        self,
        field_name: str,
        previous_value: Optional[Any],
        current_value: Optional[Any],
    ) -> bool:
        """Determine whether a specific field value has changed."""
        if previous_value is None and current_value is None:
            return False

        # Only flag change if current_value is non-null and differs from previous_value
        if previous_value is None or current_value is None:
            return current_value is not None

        if isinstance(previous_value, datetime) and isinstance(current_value, datetime):
            p_dt = normalize_to_utc(previous_value)
            c_dt = normalize_to_utc(current_value)
            return p_dt != c_dt

        if field_name == "file_hash":
            return self.compare_hash(str(previous_value), str(current_value))
        if field_name == "etag":
            return str(previous_value).strip() != str(current_value).strip()
        if field_name == "last_modified":
            return str(previous_value).strip() != str(current_value).strip()

        return previous_value != current_value

    def compare_hash(
        self,
        previous_hash: Optional[str],
        current_hash: Optional[str],
    ) -> bool:
        """Compare SHA-256 hash values case-insensitively."""
        if previous_hash is None and current_hash is None:
            return False
        if previous_hash is None or current_hash is None:
            return current_hash is not None
        return previous_hash.strip().lower() != current_hash.strip().lower()

    def generate_change_summary(
        self,
        status: MonitoringStatus,
        changed_fields: List[str],
        old_values: Dict[str, Optional[Any]],
        new_values: Dict[str, Optional[Any]],
    ) -> str:
        """Generate a clean human-readable summary of comparison results."""
        if status == MonitoringStatus.ERROR:
            return "Comparison failed due to error."
        if not changed_fields:
            return "No changes detected in monitored publication metadata (baseline match)."

        if "file_hash" in changed_fields and len(changed_fields) == 1:
            return f"Publication file revised: SHA-256 hash changed ({old_values.get('file_hash')} -> {new_values.get('file_hash')})."
        elif "publication_title" in changed_fields or "publication_period" in changed_fields or "publication_url" in changed_fields:
            changes = [
                f"{field}: {old_values.get(field)!r} -> {new_values.get(field)!r}"
                for field in changed_fields
            ]
            return "New publication edition detected: " + "; ".join(changes)

        changes = [
            f"{field}: {old_values.get(field)!r} -> {new_values.get(field)!r}"
            for field in changed_fields
        ]
        return "Updated metadata fields: " + "; ".join(changes)

    def detect_delay(
        self,
        frequency: Optional[Any],
        expected_release_month: Optional[int],
        expected_release_day: Optional[int],
        latest_publication_date: Optional[datetime],
        reference_time: Optional[datetime] = None,
    ) -> bool:
        """Evaluate whether a publication is overdue past its expected release schedule.

        Distinguishes NO_NEW_DATA from PUBLICATION_DELAYED.

        Args:
            frequency: UpdateFrequency enum or string.
            expected_release_month: Optional 1-12 integer.
            expected_release_day: Optional 1-31 integer.
            latest_publication_date: Timestamp of the latest detected publication.
            reference_time: Current evaluation time (defaults to UTC now).

        Returns:
            True if publication appears delayed, False otherwise.
        """
        now = normalize_to_utc(reference_time) or now_utc()
        pub_date = normalize_to_utc(latest_publication_date)

        # 1. Check explicit expected month and day
        if expected_release_month is not None:
            current_month = now.month
            current_day = now.day
            expected_day = expected_release_day or 1

            if current_month > expected_release_month or (current_month == expected_release_month and current_day > (expected_day + 7)):
                if pub_date is None:
                    return True
                if pub_date.year < now.year:
                    return True
                if pub_date.year == now.year and pub_date.month < expected_release_month:
                    return True

        # 2. Check periodic frequency thresholds
        if pub_date is not None and isinstance(pub_date, datetime) and isinstance(now, datetime):
            try:
                age_days = (now - pub_date).total_seconds() / 86400.0
                freq_str = str(frequency.value if hasattr(frequency, "value") else frequency).upper()

                if freq_str == "DAILY" and age_days > 4:
                    return True
                if freq_str == "WEEKLY" and age_days > 14:
                    return True
                if freq_str == "MONTHLY" and age_days > 45:
                    return True
                if freq_str == "QUARTERLY" and age_days > 120:
                    return True
                if freq_str == "ANNUAL" and age_days > 400:
                    return True
            except (TypeError, AttributeError):
                pass

        return False

    def _is_empty_metadata(self, metadata: PublicationMetadata) -> bool:
        """Check whether metadata lacks publication identity attributes."""
        return (
            metadata.publication_title is None
            and metadata.publication_period is None
            and metadata.publication_identity is None
            and metadata.file_hash is None
            and metadata.etag is None
            and metadata.last_modified is None
            and metadata.publication_url is None
        )


__all__ = ["ComparisonService", "ComparisonResult"]
