"""SQLAlchemy ORM models for the RBI source monitoring application.

This module defines the declarative schema for sources, monitoring history,
and notification logs. The models are designed for SQLAlchemy 2.x and are
compatible with SQLite in development and PostgreSQL in future production
workloads.
"""

from __future__ import annotations
from datetime import date, datetime, timezone
from enum import Enum
from typing import List, Optional

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    column,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    """Base class for all declarative ORM models."""


def normalize_publication_type(val: Any) -> Optional[str]:
    """Canonical normalization helper for publication types across database, schemas, and API."""
    if val is None:
        return None
    if hasattr(val, "value"):
        val = val.value
    s = str(val).strip()
    if not s:
        return None
    s_upper = s.upper().replace(" ", "_").replace("-", "_")
    if s_upper in ("AUTO", "AUTOMATIC", "AUTO_DETECT", "DETECT"):
        return "AUTO"
    if s_upper in ("DASHBOARD", "INTERACTIVE_DASHBOARD", "INTERACTIVEDASHBOARD"):
        return "INTERACTIVE_DASHBOARD"
    if s_upper in ("EXCEL", "XLS", "XLSX"):
        return "EXCEL"
    if s_upper in ("PUBLICATION_LISTING", "PUBLICATIONLISTING", "PUB_LISTING"):
        return "PUBLICATION_LISTING"
    if s_upper in ("HTML", "PDF", "CSV", "JSON", "API", "DOCUMENT"):
        return s_upper
    return s_upper


class PublicationType(str, Enum):
    """Supported publication formats for monitored sources."""

    AUTO = "AUTO"
    HTML = "HTML"
    PDF = "PDF"
    API = "API"
    EXCEL = "EXCEL"
    CSV = "CSV"
    JSON = "JSON"
    PUBLICATION_LISTING = "PUBLICATION_LISTING"
    INTERACTIVE_DASHBOARD = "INTERACTIVE_DASHBOARD"
    DASHBOARD = "INTERACTIVE_DASHBOARD"
    DOCUMENT = "DOCUMENT"

    @classmethod
    def _missing_(cls, value: object) -> Optional["PublicationType"]:
        norm = normalize_publication_type(value)
        if norm:
            for member in cls:
                if member.name == norm or member.value == norm:
                    return member
        return None


class AccessMethod(str, Enum):
    """Source access strategy method."""

    AUTO = "AUTO"
    API = "API"
    HTML = "HTML"
    PDF = "PDF"
    EXCEL = "Excel"
    CSV = "CSV"
    BROWSER = "BROWSER"
    SCRAPER = "SCRAPER"
    DASHBOARD = "DASHBOARD"
    PUBLICATION_LISTING = "PUBLICATION_LISTING"
    INTERACTIVE_BROWSER = "INTERACTIVE_BROWSER"

    @classmethod
    def _missing_(cls, value: object) -> Optional["AccessMethod"]:
        if isinstance(value, str):
            val_u = value.strip().upper().replace(" ", "_").replace("-", "_")
            if val_u in ("INTERACTIVE_BROWSER", "INTERACTIVEBROWSER", "INTERACTIVE_BROWSER_DOWNLOAD", "BROWSER_RENDERED_DOM"):
                return cls.INTERACTIVE_BROWSER
            if val_u in ("INTERACTIVE_DASHBOARD", "INTERACTIVEDASHBOARD", "DASHBOARD"):
                return cls.DASHBOARD
            if val_u in ("EXCEL", "XLS", "XLSX", "DIRECT_EXCEL"):
                return cls.EXCEL
            if val_u in ("PDF", "DIRECT_PDF"):
                return cls.PDF
            if val_u in ("STATIC_HTML", "STATICHTML", "STATIC_HTTP", "HTML", "RSS", "SITEMAP", "FEED"):
                return cls.HTML
            if val_u in ("PLAYWRIGHT", "PLAYWRIGHT_HEADLESS", "HEADLESS_BROWSER", "MANUAL_URL"):
                return cls.BROWSER
            if val_u in ("MANUAL_FILE_UPLOAD", "SCRAPER"):
                return cls.SCRAPER
            if val_u in ("AUTO", "AUTOMATIC", "AUTO_DETECT"):
                return cls.AUTO
            for member in cls:
                if member.name.upper() == val_u or member.value.upper() == val_u:
                    return member
        return None


class TargetType(str, Enum):
    """Supported monitoring target types."""

    AUTO = "AUTO"
    DOCUMENT = "DOCUMENT"
    API = "API"
    DASHBOARD = "DASHBOARD"
    PUBLICATION_LISTING = "PUBLICATION_LISTING"

    @classmethod
    def _missing_(cls, value: object) -> Optional["TargetType"]:
        if isinstance(value, str):
            val_u = value.strip().upper().replace(" ", "_").replace("-", "_")
            if val_u in ("INTERACTIVE_DASHBOARD", "INTERACTIVEDASHBOARD", "DASHBOARD"):
                return cls.DASHBOARD
            for member in cls:
                if member.name.upper() == val_u or member.value.upper() == val_u:
                    return member
        return None



class APIStatus(str, Enum):
    """Verification and availability status of source official API."""

    UNKNOWN = "UNKNOWN"
    AVAILABLE = "AVAILABLE"
    UNAVAILABLE = "UNAVAILABLE"
    FAILED = "FAILED"
    VERIFIED = "VERIFIED"

    @classmethod
    def _missing_(cls, value: object) -> Optional["APIStatus"]:
        if isinstance(value, str):
            val_u = value.strip().upper().replace(" ", "_").replace("-", "_")
            for member in cls:
                if member.name.upper() == val_u or member.value.upper() == val_u:
                    return member
        return cls.UNKNOWN


class WorkbookChangeType(str, Enum):
    """Granular change classifications for Excel workbook and content changes."""

    DATA_VALUE_CHANGED = "DATA_VALUE_CHANGED"
    ROW_ADDED = "ROW_ADDED"
    ROW_REMOVED = "ROW_REMOVED"
    COLUMN_ADDED = "COLUMN_ADDED"
    COLUMN_REMOVED = "COLUMN_REMOVED"
    WORKSHEET_ADDED = "WORKSHEET_ADDED"
    WORKSHEET_REMOVED = "WORKSHEET_REMOVED"
    STRUCTURAL_CHANGE = "STRUCTURAL_CHANGE"
    FORMATTING_ONLY = "FORMATTING_ONLY"
    NO_CONTENT_CHANGE = "NO_CONTENT_CHANGE"
    INITIAL_BASELINE = "INITIAL_BASELINE"


class SourceDateType(str, Enum):
    """Category of evidence used to establish publication upload/update date."""

    HTTP_LAST_MODIFIED = "HTTP_LAST_MODIFIED"
    DOCUMENT_METADATA = "DOCUMENT_METADATA"
    API_TIMESTAMP = "API_TIMESTAMP"
    PAGE_DOM = "PAGE_DOM"
    EXCEL_CORE_PROPERTIES = "EXCEL_CORE_PROPERTIES"
    PDF_METADATA = "PDF_METADATA"
    UNAVAILABLE = "UNAVAILABLE"
    FAILED = "FAILED"
    VERIFIED = "VERIFIED"


class UpdateFrequency(str, Enum):
    """Supported monitoring frequencies."""

    DAILY = "DAILY"
    WEEKLY = "WEEKLY"
    MONTHLY = "MONTHLY"
    QUARTERLY = "QUARTERLY"
    ANNUAL = "ANNUAL"
    IRREGULAR = "IRREGULAR"


class MonitoringStatus(str, Enum):
    """Status values recorded for each monitoring run."""

    # Core existing statuses
    UPDATED = "UPDATED"
    NO_NEW_DATA = "NO_NEW_DATA"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    PUBLICATION_DELAYED = "PUBLICATION_DELAYED"
    ERROR = "ERROR"
    FAILED = "FAILED"

    # Granular change statuses (Requirement 5)
    NEW_PUBLICATION = "NEW_PUBLICATION"
    CONTENT_CHANGED = "CONTENT_CHANGED"
    NO_CHANGE = "NO_CHANGE"

    # Granular acquisition & validation failure statuses (Requirement 5)
    SECTION_NOT_FOUND = "SECTION_NOT_FOUND"
    DISCOVERY_FAILED = "DISCOVERY_FAILED"
    API_FAILED = "API_FAILED"
    DOWNLOAD_FAILED = "DOWNLOAD_FAILED"
    INVALID_ARTIFACT = "INVALID_ARTIFACT"
    METADATA_VALIDATION_FAILED = "METADATA_VALIDATION_FAILED"
    EXPORT_CONTROL_NOT_READY = "EXPORT_CONTROL_NOT_READY"
    VIEWER_NOT_READY = "VIEWER_NOT_READY"
    ACCESS_RESTRICTED = "ACCESS_RESTRICTED"
    CANDIDATE_MISMATCH = "CANDIDATE_MISMATCH"
    ACQUISITION_FAILED = "ACQUISITION_FAILED"

    # Authoritative outcome model statuses
    SUCCESS = "SUCCESS"
    BASELINE_ESTABLISHED = "BASELINE_ESTABLISHED"
    NEW_DATA_DETECTED = "NEW_DATA_DETECTED"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    TECHNICAL_FAILURE = "TECHNICAL_FAILURE"

    @classmethod
    def _missing_(cls, value: object) -> Optional["MonitoringStatus"]:
        if isinstance(value, str):
            val_u = value.strip().upper().replace(" ", "_").replace("-", "_")
            for member in cls:
                if member.name.upper() == val_u or member.value.upper() == val_u:
                    return member
        return None

    def __eq__(self, other: object) -> bool:
        if self is other:
            return True
        val = other.value if hasattr(other, "value") else str(other)
        if self.value == val:
            return True
        if self.value in ("NEW_PUBLICATION", "CONTENT_CHANGED", "SUCCESS") and val in ("UPDATED", "SUCCESS"):
            return True
        if self.value in ("UPDATED", "SUCCESS") and val in ("NEW_PUBLICATION", "CONTENT_CHANGED", "SUCCESS"):
            return True
        if self.value == "NO_CHANGE" and val == "NO_NEW_DATA":
            return True
        if self.value == "NO_NEW_DATA" and val == "NO_CHANGE":
            return True

        failure_statuses = {
            "SECTION_NOT_FOUND",
            "DISCOVERY_FAILED",
            "API_FAILED",
            "DOWNLOAD_FAILED",
            "INVALID_ARTIFACT",
            "METADATA_VALIDATION_FAILED",
            "VALIDATION_FAILED",
            "TECHNICAL_FAILURE",
            "EXPORT_CONTROL_NOT_READY",
            "VIEWER_NOT_READY",
            "ACCESS_RESTRICTED",
            "CANDIDATE_MISMATCH",
            "ACQUISITION_FAILED",
        }
        if self.value in failure_statuses and val in ("ERROR", "SOURCE_UNAVAILABLE", "FAILED", "VALIDATION_FAILED", "TECHNICAL_FAILURE"):
            return True
        if self.value in ("ERROR", "SOURCE_UNAVAILABLE", "FAILED", "VALIDATION_FAILED", "TECHNICAL_FAILURE") and val in failure_statuses:
            return True
        return False

    def __hash__(self) -> int:
        return hash(self.value)

    @property
    def is_updated(self) -> bool:
        """True if the status indicates an updated publication or content."""
        return self in (
            MonitoringStatus.UPDATED,
            MonitoringStatus.NEW_DATA_DETECTED,
            MonitoringStatus.NEW_PUBLICATION,
            MonitoringStatus.CONTENT_CHANGED,
            MonitoringStatus.SUCCESS,
        )



    @property
    def is_no_change(self) -> bool:
        """True if the status indicates no change."""
        return self in (
            MonitoringStatus.NO_NEW_DATA,
            MonitoringStatus.NO_CHANGE,
        )



    @property
    def is_failure(self) -> bool:
        """True if the status represents any acquisition, network, or validation failure."""
        return self in (
            MonitoringStatus.ERROR,
            MonitoringStatus.FAILED,
            MonitoringStatus.SOURCE_UNAVAILABLE,
            MonitoringStatus.SECTION_NOT_FOUND,
            MonitoringStatus.DISCOVERY_FAILED,
            MonitoringStatus.API_FAILED,
            MonitoringStatus.DOWNLOAD_FAILED,
            MonitoringStatus.INVALID_ARTIFACT,
            MonitoringStatus.METADATA_VALIDATION_FAILED,
            MonitoringStatus.VALIDATION_FAILED,
            MonitoringStatus.TECHNICAL_FAILURE,
            MonitoringStatus.EXPORT_CONTROL_NOT_READY,
            MonitoringStatus.VIEWER_NOT_READY,
            MonitoringStatus.ACCESS_RESTRICTED,
            MonitoringStatus.CANDIDATE_MISMATCH,
            MonitoringStatus.ACQUISITION_FAILED,
        )




class DiscoveryStageStatus(str, Enum):
    """Canonical two-stage publication discovery and acquisition statuses."""

    AUTOMATED_DISCOVERY = "AUTOMATED_DISCOVERY"
    AUTOMATED_ACQUISITION_SUCCESS = "AUTOMATED_ACQUISITION_SUCCESS"
    AUTOMATED_SUCCESS = "AUTOMATED_SUCCESS"
    INTERACTIVE_BROWSER_PENDING = "INTERACTIVE_BROWSER_PENDING"
    INTERACTIVE_BROWSER_RUNNING = "INTERACTIVE_BROWSER_RUNNING"
    INTERACTIVE_DISCOVERY_SUCCESS = "INTERACTIVE_DISCOVERY_SUCCESS"
    INTERACTIVE_BROWSER_SUCCESS = "INTERACTIVE_BROWSER_SUCCESS"
    WAITING_FOR_USER = "WAITING_FOR_USER"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    ACCESS_DENIED = "ACCESS_DENIED"
    NO_RELEVANT_PUBLICATION = "NO_RELEVANT_PUBLICATION"
    UNCONFIRMED_LATEST = "UNCONFIRMED_LATEST"
    MONITORING_SUCCESS = "MONITORING_SUCCESS"
    MONITORING_FAILED = "MONITORING_FAILED"
    BOTH_FAILED = "BOTH_FAILED"

    @classmethod
    def _missing_(cls, value: object) -> Optional["DiscoveryStageStatus"]:
        if isinstance(value, str):
            val_u = value.strip().upper().replace(" ", "_").replace("-", "_")
            if val_u in ("AUTOMATED_SUCCESS", "AUTOMATED_ACQUISITION_SUCCESS"):
                return cls.AUTOMATED_ACQUISITION_SUCCESS
            if val_u in ("INTERACTIVE_BROWSER_SUCCESS", "INTERACTIVE_DISCOVERY_SUCCESS"):
                return cls.INTERACTIVE_DISCOVERY_SUCCESS
            if val_u in ("BOTH_FAILED", "MONITORING_FAILED"):
                return cls.BOTH_FAILED
            for member in cls:
                if member.name.upper() == val_u or member.value.upper() == val_u:
                    return member
        return None


class NotificationType(str, Enum):
    """Supported notification channel types."""

    EMAIL = "EMAIL"
    TEAMS = "TEAMS"
    SLACK = "SLACK"
    SMS = "SMS"
    WHATSAPP = "WHATSAPP"


class DeliveryStatus(str, Enum):
    """Delivery outcome for notification attempts."""

    SENT = "SENT"
    FAILED = "FAILED"
    PENDING = "PENDING"


class MappingStatus(str, Enum):
    """Dataset mapping verification status."""

    UNMAPPED = "UNMAPPED"
    MAPPED = "MAPPED"
    VERIFIED = "VERIFIED"


class Source(Base):
    """Represents a government data source/provider that should be monitored."""

    __tablename__ = "sources"

    __table_args__ = (
        Index("ix_sources_source_name", "source_name"),
        Index("ix_sources_organization", "organization"),
        Index("ix_sources_publication_type", "publication_type"),
        Index("ix_sources_source_url", "source_url"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_name: Mapped[str] = mapped_column(String(255), nullable=False)
    organization: Mapped[str] = mapped_column(String(255), nullable=False)
    source_url: Mapped[str] = mapped_column(String(1024), nullable=False)
    publication_name: Mapped[str] = mapped_column(Text, nullable=False)
    publication_type: Mapped[PublicationType] = mapped_column(
        SAEnum(PublicationType, native_enum=False), nullable=False, default=PublicationType.AUTO
    )
    frequency: Mapped[UpdateFrequency] = mapped_column(
        SAEnum(UpdateFrequency, native_enum=False),
        nullable=False,
    )
    expected_release_month: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    expected_release_day: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    access_method: Mapped[AccessMethod] = mapped_column(
        SAEnum(AccessMethod, native_enum=False),
        nullable=False,
        default=AccessMethod.AUTO,
    )
    api_url: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    api_parameters: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    api_status: Mapped[APIStatus] = mapped_column(
        SAEnum(APIStatus, native_enum=False),
        nullable=False,
        default=APIStatus.UNKNOWN,
    )
    api_last_verified_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    next_check_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_successful_check: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    last_failed_check: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    failure_count: Mapped[int] = mapped_column(
        Integer,
        default=0,
        nullable=False,
    )
    preferred_language: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
        default="English",
    )
    language_handling: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
        default="AUTO",
    )
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


    monitoring_histories: Mapped[List["MonitoringHistory"]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    notification_logs: Mapped[List["NotificationLog"]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    hbs_tables: Mapped[List["HBSTable"]] = relationship(
        back_populates="source",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    def __repr__(self) -> str:
        """Return a readable representation of the source."""
        return (
            f"Source(id={self.id!r}, source_name={self.source_name!r}, "
            f"organization={self.organization!r})"
        )




class MonitoringHistory(Base):
    """Represents a single monitoring run for a source."""

    __tablename__ = "monitoring_history"

    __table_args__ = (
        Index("ix_monitoring_history_status", "status"),
        Index("ix_monitoring_history_last_checked", "last_checked"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hbs_table_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    source_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("sources.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    status: Mapped[MonitoringStatus] = mapped_column(
        SAEnum(MonitoringStatus, native_enum=False, length=50), nullable=False
    )
    latest_publication_title: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    latest_publication_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    publication_period: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    latest_publication_url: Mapped[Optional[str]] = mapped_column(
        String(1024),
        nullable=True,
    )
    latest_file_name: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )
    http_status: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )
    etag: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )
    last_modified: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )
    publication_date: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    last_checked: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    access_method_used: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    configuration_mode: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, default="AUTO")
    attempted_methods: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    remarks: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    response_time_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    hash_value: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    uploaded_date: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    source_published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source_last_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    source_date_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_date_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_date_evidence: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    change_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    change_details: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    stage_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    automated_discovery_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    interactive_browser_status: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


    source: Mapped[Source] = relationship(back_populates="monitoring_histories")
    hbs_table: Mapped[Optional["HBSTable"]] = relationship(back_populates="monitoring_histories")

    @property
    def target_type(self) -> str:
        """Return logical target type for this history entry."""
        if self.access_method_used == "PUBLICATION_LISTING" or (
            self.hbs_table and getattr(self.hbs_table, "target_type", None) == "PUBLICATION_LISTING"
        ):
            return "PUBLICATION_LISTING"
        return "TABLE"

    def __repr__(self) -> str:
        """Return a readable representation of the monitoring run."""
        return (
            f"MonitoringHistory(id={self.id!r}, status={self.status!r}, "
            f"detected_at={self.detected_at!r})"
        )


class NotificationLog(Base):
    """Represents a notification delivery attempt."""

    __tablename__ = "notification_logs"

    __table_args__ = (
        Index("ix_notification_logs_source_id", "source_id"),
        Index("ix_notification_logs_hbs_table_id", "hbs_table_id"),
        Index("ix_notification_logs_notification_type", "notification_type"),
        Index("ix_notification_logs_sent_at", "sent_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("sources.id", ondelete="CASCADE"),
        nullable=False,
    )
    hbs_table_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="SET NULL"),
        nullable=True,
    )
    notification_type: Mapped[NotificationType] = mapped_column(
        SAEnum(NotificationType, native_enum=False),
        nullable=False,
    )
    recipient: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(500), nullable=False)
    sent_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    delivery_status: Mapped[DeliveryStatus] = mapped_column(
        SAEnum(DeliveryStatus, native_enum=False),
        nullable=False,
    )
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


    source: Mapped[Source] = relationship(back_populates="notification_logs")
    hbs_table: Mapped[Optional["HBSTable"]] = relationship(back_populates="notification_logs")

    def __repr__(self) -> str:
        return (
            f"NotificationLog(id={self.id!r}, type={self.notification_type!r}, "
            f"status={self.delivery_status!r})"
        )


class HBSTable(Base):
    """Represents an HBS-IS table mapped to a government publication."""

    __tablename__ = "hbs_tables"

    __table_args__ = (
        Index("ix_hbs_tables_source_id", "source_id"),
        Index("ix_hbs_tables_active", "active"),
        Index("ix_hbs_tables_next_check_at", "next_check_at"),
        Index("ix_hbs_tables_is_hidden", "is_hidden"),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    table_number: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        nullable=False,
        index=True,
    )

    table_name: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
    )

    organization: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default="Reserve Bank of India",
    )

    website_url: Mapped[str] = mapped_column(
        String(2048),
        nullable=False,
        default="",
    )

    publication_title: Mapped[str] = mapped_column(
        String(500),
        nullable=False,
        default="",
    )

    current_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
    )

    current_content_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
    )

    last_data_change_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_check_status: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
        default="NO_NEW_DATA",
    )

    chapter_name: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    publication_name: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
    )

    publication_type: Mapped[Optional[PublicationType]] = mapped_column(
        SAEnum(PublicationType, native_enum=False),
        nullable=True,
        default=PublicationType.AUTO,
    )

    frequency: Mapped[Optional[UpdateFrequency]] = mapped_column(
        SAEnum(UpdateFrequency, native_enum=False),
        nullable=True,
    )

    expected_release_month: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )

    expected_release_day: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )

    access_method: Mapped[Optional[AccessMethod]] = mapped_column(
        SAEnum(AccessMethod, native_enum=False),
        nullable=True,
        default=AccessMethod.AUTO,
    )

    monitoring_endpoint_url: Mapped[Optional[str]] = mapped_column(
        String(1024),
        nullable=True,
    )

    publication_target: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
    )

    publication_section: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    publication_variant: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    publication_keywords: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
    )

    publication_exclude_keywords: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
    )

    api_url: Mapped[Optional[str]] = mapped_column(
        String(1024),
        nullable=True,
    )

    api_parameters: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    dashboard_parameters: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    publication_parameters: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    preferred_language: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
        default="English",
    )

    language_handling: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
        default="AUTO",
    )

    api_status: Mapped[Optional[APIStatus]] = mapped_column(
        SAEnum(APIStatus, native_enum=False),
        nullable=True,
        default=APIStatus.UNKNOWN,
    )

    api_last_verified_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_checked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    next_check_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    reporting_period: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
    )

    source_published_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    source_last_updated_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    source_date_type: Mapped[Optional[str]] = mapped_column(
        String(50),
        nullable=True,
    )

    source_date_confidence: Mapped[Optional[float]] = mapped_column(
        Float,
        nullable=True,
    )

    source_date_evidence: Mapped[Optional[str]] = mapped_column(
        String(500),
        nullable=True,
    )

    first_detected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_content_change_detected_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    last_successful_download_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )

    active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
    )

    is_hidden: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
    )

    remarks: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    source_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("sources.id", ondelete="SET NULL"),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


    source: Mapped[Source] = relationship(back_populates="hbs_tables")

    @property
    def last_hash(self) -> Optional[str]:
        """Return the current baseline hash for this table."""
        val = getattr(self, "current_hash", None)
        if val:
            return val
        if hasattr(self, "_last_hash") and self._last_hash is not None:
            return self._last_hash
        if self.monitoring_histories:
            latest = max(self.monitoring_histories, key=lambda h: h.last_checked or h.detected_at or h.created_at)
            return latest.hash_value
        return None

    @last_hash.setter
    def last_hash(self, value: Optional[str]) -> None:
        self.current_hash = value
        self._last_hash = value

    @property
    def publication_heading(self) -> Optional[str]:
        """Alias for publication_name for legacy/alternate nomenclature compatibility."""
        return self.publication_name

    @publication_heading.setter
    def publication_heading(self, value: Optional[str]) -> None:
        self.publication_name = value

    @property
    def last_sha256(self) -> Optional[str]:
        return self.current_hash or self.last_hash

    @last_sha256.setter
    def last_sha256(self, value: Optional[str]) -> None:
        self.current_hash = value
        self._last_hash = value

    monitoring_histories: Mapped[List["MonitoringHistory"]] = relationship(
        back_populates="hbs_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    notification_logs: Mapped[List["NotificationLog"]] = relationship(
        back_populates="hbs_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    dataset_definition: Mapped[Optional["HBSISDatasetDefinition"]] = relationship(
        back_populates="hbs_table",
        uselist=False,
        cascade="all, delete-orphan",
    )

    monitoring_state: Mapped[Optional["MonitoringState"]] = relationship(
        back_populates="hbs_table",
        uselist=False,
        cascade="all, delete-orphan",
    )

    daily_executions: Mapped[List["DailyTableExecution"]] = relationship(
        back_populates="hbs_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    daily_schedules: Mapped[List["DailyTableSchedule"]] = relationship(
        back_populates="hbs_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    publication_snapshots: Mapped[List["PublicationSnapshot"]] = relationship(
        back_populates="hbs_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    artifact_versions: Mapped[List["PublicationArtifactVersion"]] = relationship(
        back_populates="hbs_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    workbook_changes: Mapped[List["WorkbookChangeRecord"]] = relationship(
        back_populates="hbs_table",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )

    @property
    def current_publication_snapshot(self) -> Optional["PublicationSnapshot"]:
        """Return active/current publication snapshot under KEEP_LATEST_ONLY retention."""
        if hasattr(self, "_current_publication_snapshot") and self._current_publication_snapshot is not None:
            return self._current_publication_snapshot
        if self.publication_snapshots:
            currents = [s for s in self.publication_snapshots if s.is_current]
            if currents:
                return max(currents, key=lambda s: s.discovered_at or s.created_at)
            return max(self.publication_snapshots, key=lambda s: s.discovered_at or s.created_at)
        return None

    @current_publication_snapshot.setter
    def current_publication_snapshot(self, value: Optional["PublicationSnapshot"]) -> None:
        self._current_publication_snapshot = value

    @property
    def monitoring_url(self) -> Optional[str]:
        """Table-specific monitoring endpoint URL (primary scraper target)."""
        return self.monitoring_endpoint_url

    @monitoring_url.setter
    def monitoring_url(self, value: Optional[str]) -> None:
        self.monitoring_endpoint_url = value

    @property
    def official_api_endpoint(self) -> Optional[str]:
        """Table-level official API endpoint."""
        return self.api_url

    @official_api_endpoint.setter
    def official_api_endpoint(self, value: Optional[str]) -> None:
        self.api_url = value

    @property
    def api_endpoint(self) -> Optional[str]:
        """Alias for api_url."""
        return self.api_url

    @api_endpoint.setter
    def api_endpoint(self, value: Optional[str]) -> None:
        self.api_url = value

    @property
    def api_base_url(self) -> Optional[str]:
        """Alias for api_url."""
        return self.api_url

    @api_base_url.setter
    def api_base_url(self, value: Optional[str]) -> None:
        self.api_url = value

    def get_dashboard_parameters(self) -> dict:
        """Parse structured dashboard parameters from dashboard_parameters or api_parameters."""
        raw = getattr(self, "dashboard_parameters", None) or getattr(self, "api_parameters", None)
        if not raw or not isinstance(raw, str):
            return {}
        raw = raw.strip()
        if not raw:
            return {}
        if raw.startswith("{") and raw.endswith("}"):
            try:
                import json
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return {str(k).strip(): str(v).strip() for k, v in parsed.items()}
            except Exception:
                pass
        import re
        result = {}
        for line in re.split(r"[&\n]+", raw):
            line = line.strip()
            if not line:
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                result[k.strip()] = v.strip()
            elif ":" in line:
                k, v = line.split(":", 1)
                result[k.strip()] = v.strip()
        return result

    @property
    def target_type(self) -> str:
        """Normalized monitoring target type: AUTO, DOCUMENT, API, DASHBOARD, or PUBLICATION_LISTING."""
        pub_t = normalize_publication_type(self.publication_type) or "AUTO"
        if pub_t in ("INTERACTIVE_DASHBOARD", "DASHBOARD"):
            return "DASHBOARD"
        if hasattr(self, "_target_type_override") and self._target_type_override:
            return self._target_type_override
        acc_m = str(self.access_method.value if hasattr(self.access_method, "value") else (self.access_method or "")).upper()
        if pub_t == "AUTO":
            return "AUTO"
        if pub_t == "PUBLICATION_LISTING":
            return "PUBLICATION_LISTING"
        if pub_t == "API":
            return "API"
        if pub_t in ("HTML", "PDF", "EXCEL", "CSV", "JSON", "DOCUMENT"):
            if acc_m == "PUBLICATION_LISTING":
                return "PUBLICATION_LISTING"
            return "DOCUMENT"
        if acc_m == "PUBLICATION_LISTING" or bool(self.publication_parameters):
            return "PUBLICATION_LISTING"
        if acc_m == "API" or (self.api_url and self.api_url.strip()):
            return "API"
        if acc_m in ("DASHBOARD", "BROWSER") or bool(self.dashboard_parameters):
            return "DASHBOARD"
        if acc_m == "AUTO":
            return "AUTO"
        return "AUTO"

    @target_type.setter
    def target_type(self, value: Optional[str]) -> None:
        if not value:
            self._target_type_override = None
            return
        val_u = value.strip().upper()
        if self.publication_type in (PublicationType.INTERACTIVE_DASHBOARD, PublicationType.DASHBOARD):
            self._target_type_override = "DASHBOARD"
            return
        self._target_type_override = value
        # Only initialize publication_type / access_method if not already defined
        if val_u in ("DASHBOARD", "INTERACTIVE_DASHBOARD"):
            if not self.publication_type:
                self.publication_type = PublicationType.INTERACTIVE_DASHBOARD
            if not self.access_method:
                self.access_method = AccessMethod.DASHBOARD
        elif val_u == "PUBLICATION_LISTING":
            if not self.publication_type:
                self.publication_type = PublicationType.PUBLICATION_LISTING
            if not self.access_method:
                self.access_method = AccessMethod.PUBLICATION_LISTING
        elif val_u == "API":
            if not self.publication_type:
                self.publication_type = PublicationType.API
            if not self.access_method:
                self.access_method = AccessMethod.API
        elif val_u == "DOCUMENT":
            if not self.publication_type:
                self.publication_type = PublicationType.PDF
            if not self.access_method:
                self.access_method = AccessMethod.AUTO
        elif val_u == "AUTO":
            self.publication_type = PublicationType.AUTO
            self.access_method = AccessMethod.AUTO

    def get_publication_parameters(self) -> dict:
        """Parse structured publication listing parameters from publication_parameters or dashboard_parameters."""
        raw = getattr(self, "publication_parameters", None) or getattr(self, "dashboard_parameters", None)
        if not raw or not isinstance(raw, str):
            return {}
        raw = raw.strip()
        if not raw:
            return {}
        if raw.startswith("{") and raw.endswith("}"):
            try:
                import json
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    return parsed
            except Exception:
                pass
        import re
        result = {}
        for line in re.split(r"[&\n]+", raw):
            line = line.strip()
            if not line:
                continue
            if "=" in line:
                k, v = line.split("=", 1)
                result[k.strip()] = v.strip()
            elif ":" in line:
                k, v = line.split(":", 1)
                result[k.strip()] = v.strip()
        return result

    def get_publication_listing_configuration(self) -> dict:
        """Convenience alias for get_publication_parameters."""
        return self.get_publication_parameters()

    def __repr__(self) -> str:
        return (
            f"HBSTable(table_number={self.table_number!r}, "
            f"table_name={self.table_name!r})"
        )




class HBSISDatasetDefinition(Base):
    """Represents the dataset, indicator, and field-level mapping for an HBS-IS table."""

    __tablename__ = "hbs_dataset_definitions"

    __table_args__ = (
        Index("ix_hbs_dataset_definitions_mapping_status", "mapping_status"),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    hbs_is_table_id: Mapped[int] = mapped_column(
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
    )

    dataset_name: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    dataset_identifier: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    indicator: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    fields: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    dimensions: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    geography: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    period: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    unit: Mapped[Optional[str]] = mapped_column(
        String(100),
        nullable=True,
    )

    extraction_notes: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    dataset_hash: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
    )

    active: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
    )

    mapping_status: Mapped[MappingStatus] = mapped_column(
        SAEnum(MappingStatus, native_enum=False),
        nullable=False,
        default=MappingStatus.UNMAPPED,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )

    hbs_table: Mapped["HBSTable"] = relationship(
        back_populates="dataset_definition",
    )

    def __repr__(self) -> str:
        return (
            f"HBSISDatasetDefinition(hbs_is_table_id={self.hbs_is_table_id!r}, "
            f"mapping_status={self.mapping_status!r})"
        )




class MonitoringRun(Base):
    """Represents an overall monitoring run across multiple tables."""

    __tablename__ = "monitoring_runs"

    __table_args__ = (
        Index("ix_monitoring_runs_status", "status"),
        Index("ix_monitoring_runs_started_at", "started_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    run_id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc))
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    schedule_type: Mapped[str] = mapped_column(String(50), nullable=False, default="DAILY")
    status: Mapped[str] = mapped_column(String(50), nullable=False, default="RUNNING")
    tables_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_checked: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_updated: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_no_new_data: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_unavailable: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    emails_sent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    emails_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    results_summary_json: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_progress_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    current_table_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    current_table_number: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    current_stage: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    current_operation: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    stage_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stalled_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


    def __repr__(self) -> str:
        return f"MonitoringRun(run_id={self.run_id!r}, status={self.status!r}, tables_checked={self.tables_checked!r})"


class SchedulerState(Base):
    """Singleton record capturing live scheduler state, run locks, and real-time execution progress."""

    __tablename__ = "scheduler_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    scheduler_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    schedule_frequency: Mapped[str] = mapped_column(String(50), default="DAILY", nullable=False)
    schedule_time: Mapped[str] = mapped_column(String(20), default="04:00", nullable=False)
    schedule_timezone: Mapped[str] = mapped_column(String(50), default="Asia/Kolkata", nullable=False)
    last_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    is_scheduler_running: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_run_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_run_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    next_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    current_run_status: Mapped[str] = mapped_column(String(50), default="IDLE", nullable=False)
    current_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    current_table_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    current_table_number: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    current_table_name: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    current_source: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    current_endpoint: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    active_checks_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    active_table_numbers: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    tables_total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_due: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_checked: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_updated: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_no_new_data: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_unavailable: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    tables_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    emails_sent: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    emails_failed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    run_lock_owner: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    run_lock_acquired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


    def __repr__(self) -> str:
        return f"SchedulerState(status={self.current_run_status!r}, running={self.is_scheduler_running!r})"


class MonitoringState(Base):
    """Represents the minimal current-state entity for table SHA-256 change detection.

    Retains only the table identity and its single current SHA-256 hash.
    Old hashes and multiple hashes per table are strictly prohibited.
    """

    __tablename__ = "monitoring_state"

    __table_args__ = (
        Index("ix_monitoring_state_table_id", "table_id"),
        Index("ix_monitoring_state_table_number", "table_number"),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    table_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        unique=True,
        nullable=False,
    )

    table_number: Mapped[str] = mapped_column(
        String(20),
        unique=True,
        nullable=False,
    )

    current_sha256: Mapped[Optional[str]] = mapped_column(
        String(64),
        nullable=True,
    )

    etag: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    last_modified: Mapped[Optional[str]] = mapped_column(
        String(255),
        nullable=True,
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


    hbs_table: Mapped["HBSTable"] = relationship(
        back_populates="monitoring_state",
    )

    def __repr__(self) -> str:
        return f"MonitoringState(table_number={self.table_number!r}, current_sha256={self.current_sha256!r})"


class DailyExecutionStatus(str, Enum):
    """Lifecycle and outcome states for daily table executions."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    SUCCESS = "SUCCESS"
    NO_NEW_DATA = "NO_NEW_DATA"
    UPDATED = "UPDATED"
    SOURCE_UNAVAILABLE = "SOURCE_UNAVAILABLE"
    FAILED = "FAILED"
    COMPLETED = "COMPLETED"


class DailyTableExecution(Base):
    """Persists daily table execution state for restart safety, concurrency locking, and deduplication."""

    __tablename__ = "daily_table_executions"

    __table_args__ = (
        UniqueConstraint("table_id", "monitoring_date", name="uq_daily_table_execution"),
        Index("ix_daily_table_executions_date", "monitoring_date"),
        Index("ix_daily_table_executions_key", "execution_key"),
        Index("ix_daily_table_executions_status", "status"),
        Index("ix_daily_table_executions_lease", "lease_expires_at"),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    table_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        nullable=False,
    )

    monitoring_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
    )

    execution_key: Mapped[str] = mapped_column(
        String(64),
        unique=True,
        nullable=False,
    )

    status: Mapped[str] = mapped_column(
        String(50),
        nullable=False,
        default=DailyExecutionStatus.PENDING.value,
    )

    worker_id: Mapped[Optional[str]] = mapped_column(
        String(128),
        nullable=True,
    )

    locked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    retry_count: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
    )

    error_message: Mapped[Optional[str]] = mapped_column(
        Text,
        nullable=True,
    )

    executed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


    hbs_table: Mapped["HBSTable"] = relationship(
        back_populates="daily_executions",
    )

    def __repr__(self) -> str:
        return f"DailyTableExecution(key={self.execution_key!r}, status={self.status!r}, worker={self.worker_id!r})"



class DailyTableSchedule(Base):
    """Persists generated daily scheduled check time for an HBS table for restart safety."""

    __tablename__ = "daily_table_schedules"

    __table_args__ = (
        UniqueConstraint("table_id", "monitoring_date", name="uq_daily_table_schedule"),
        Index("ix_daily_table_schedules_date", "monitoring_date"),
        Index("ix_daily_table_schedules_time", "scheduled_time"),
    )

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )

    table_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        nullable=False,
    )

    table_number: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
    )

    monitoring_date: Mapped[date] = mapped_column(
        Date,
        nullable=False,
    )

    scheduled_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )

    nominal_time: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    jitter_offset_minutes: Mapped[Optional[int]] = mapped_column(
        Integer,
        nullable=True,
    )

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )

    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


    hbs_table: Mapped["HBSTable"] = relationship(
        back_populates="daily_schedules",
    )

    def __repr__(self) -> str:
        return f"DailyTableSchedule(table_number={self.table_number!r}, date={self.monitoring_date!r}, time={self.scheduled_time!r})"


class PublicationSnapshot(Base):
    """Represents a validated snapshot of a rolling publication for an HBS table.

    Stores the active/current publication artifact and metadata. Under KEEP_LATEST_ONLY
    retention, exactly one current record exists per HBS table.
    """

    __tablename__ = "publication_snapshots"

    __table_args__ = (
        Index("ix_publication_snapshots_hbs_table_id", "hbs_table_id"),
        Index("ix_publication_snapshots_period", "publication_period"),
        Index("ix_publication_snapshots_sha256", "sha256"),
        Index(
            "ix_publication_snapshots_current_unique",
            "hbs_table_id",
            unique=True,
            sqlite_where=(column("is_current") == True),
            postgresql_where=(column("is_current") == True),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hbs_table_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    publication_label: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    publication_period: Mapped[str] = mapped_column(String(50), nullable=False)
    publication_month: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    publication_year: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    uploaded_date: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    document_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    document_type: Mapped[str] = mapped_column(String(50), nullable=False, default="PDF")
    file_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    discovered_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    acquisition_method: Mapped[Optional[str]] = mapped_column(String(50), nullable=True, default="STATIC_HTTP")
    source_published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    source_last_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    source_date_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    source_date_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_date_evidence: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    first_detected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_content_change_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


    hbs_table: Mapped["HBSTable"] = relationship(back_populates="publication_snapshots")


class PublicationArtifactVersion(Base):
    """Immutable record of each downloaded publication artifact version and its SHA-256."""

    __tablename__ = "publication_artifact_versions"

    __table_args__ = (
        Index("ix_artifact_versions_hbs_table_id", "hbs_table_id"),
        Index("ix_artifact_versions_sha256", "sha256"),
        Index("ix_artifact_versions_detected_at", "detected_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hbs_table_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    document_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    content_type: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    storage_path: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    reporting_period: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    source_published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    source_last_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    change_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    change_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    is_current: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )


    hbs_table: Mapped["HBSTable"] = relationship(back_populates="artifact_versions")
    changes_to: Mapped[List["WorkbookChangeRecord"]] = relationship(
        "WorkbookChangeRecord",
        foreign_keys="[WorkbookChangeRecord.to_artifact_id]",
        back_populates="to_artifact",
        cascade="all, delete-orphan",
    )


class WorkbookChangeRecord(Base):
    """Granular cell, row, or structural diff record between two artifact versions."""

    __tablename__ = "workbook_change_records"

    __table_args__ = (
        Index("ix_workbook_changes_hbs_table_id", "hbs_table_id"),
        Index("ix_workbook_changes_change_type", "change_type"),
        Index("ix_workbook_changes_detected_at", "detected_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hbs_table_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("hbs_tables.id", ondelete="CASCADE"),
        nullable=False,
    )
    from_artifact_id: Mapped[Optional[int]] = mapped_column(
        Integer,
        ForeignKey("publication_artifact_versions.id", ondelete="SET NULL"),
        nullable=True,
    )
    to_artifact_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("publication_artifact_versions.id", ondelete="CASCADE"),
        nullable=False,
    )
    change_type: Mapped[str] = mapped_column(String(50), nullable=False)
    worksheet_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    cell_reference: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    row_context: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    column_context: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    old_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    new_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )

    hbs_table: Mapped["HBSTable"] = relationship(back_populates="workbook_changes")
    from_artifact: Mapped[Optional[PublicationArtifactVersion]] = relationship(
        "PublicationArtifactVersion",
        foreign_keys=[from_artifact_id],
    )
    to_artifact: Mapped[PublicationArtifactVersion] = relationship(
        "PublicationArtifactVersion",
        foreign_keys=[to_artifact_id],
        back_populates="changes_to",
    )


class SharedPublicationAcquisition(Base):
    """Canonical shared publication acquisition record with cross-process DB locking and idempotency."""

    __tablename__ = "shared_publication_acquisitions"

    __table_args__ = (
        UniqueConstraint("identity_key", name="uq_shared_acq_identity_key"),
        Index("ix_shared_acq_identity_key", "identity_key"),
        Index("ix_shared_acq_sha256", "sha256"),
        Index("ix_shared_acq_status", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    identity_key: Mapped[str] = mapped_column(String(500), nullable=False)
    canonical_organization: Mapped[str] = mapped_column(String(255), nullable=False)
    normalized_domain: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    canonical_target: Mapped[str] = mapped_column(String(500), nullable=False)
    reporting_period: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    document_url: Mapped[Optional[str]] = mapped_column(String(2048), nullable=True)
    document_type: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    publication_title: Mapped[Optional[str]] = mapped_column(String(500), nullable=True)
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    current_content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    file_size: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    acquisition_method: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    reference_table_number: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    execution_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    status: Mapped[str] = mapped_column(String(30), nullable=False, default="IDLE")
    locked_by: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_acquired_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    source_published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    source_last_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc)
    )

class NotificationOutbox(Base):
    """Persistent outbox for consolidated per-run change notifications.

    Guarantees at-least-once / idempotent delivery without losing detected changes
    if HTTPS email delivery temporarily fails. Never stores old SHA-256 values.
    """

    __tablename__ = "notification_outbox"

    __table_args__ = (
        UniqueConstraint("monitoring_run_id", name="uq_notification_outbox_run_id"),
        Index("ix_notification_outbox_status", "status"),
        Index("ix_notification_outbox_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    monitoring_run_id: Mapped[str] = mapped_column(String(120), nullable=False)
    changed_tables_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    recipient: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="PENDING")  # PENDING, SENT, FAILED
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    max_retries: Mapped[int] = mapped_column(Integer, nullable=False, default=3)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    failed_checks_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    error_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


class ValidationEvidence(Base):
    """Auditable validation evidence for every monitored acquisition without retaining raw files."""

    __tablename__ = "validation_evidence"

    __table_args__ = (
        Index("ix_validation_evidence_table_id", "hbs_table_id"),
        Index("ix_validation_evidence_table_num", "table_number"),
        Index("ix_validation_evidence_run_id", "monitoring_run_id"),
        Index("ix_validation_evidence_created_at", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    hbs_table_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    table_number: Mapped[str] = mapped_column(String(50), nullable=False)
    monitoring_run_id: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    monitoring_history_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Discovery & navigation metadata (sanitized; never stores transient tokenized download URLs)
    configured_source_url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    final_page_url: Mapped[str] = mapped_column(String(2048), nullable=False, default="")
    selected_publication_title: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    selected_report_hierarchy: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    listing_title: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    parent_section: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    selected_dropdown_values_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    pagination_info_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")

    # Acquisition metadata
    download_mechanism: Mapped[str] = mapped_column(String(100), nullable=False, default="")
    http_status: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    content_type: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    content_disposition: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    filename: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    file_size: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    detected_format: Mapped[str] = mapped_column(String(50), nullable=False, default="UNKNOWN")

    # Extracted document & data verification evidence
    extracted_reporting_period: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    extracted_document_title: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    worksheet_names_or_page_info_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    relevant_headers_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    representative_rows_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    validation_checks_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")

    # Integrity & baseline comparison
    sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    independent_sha256: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    canonical_content_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    hash_match: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    hash_comparison_result: Mapped[str] = mapped_column(String(100), nullable=False, default="UNVERIFIED")
    previous_baseline_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    current_baseline_hash: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    had_previous_baseline: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    final_decision: Mapped[str] = mapped_column(String(50), nullable=False, default="FAILED")

    # Performance & redacted diagnostics
    stage_timings_ms_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    diagnostics_redacted: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=lambda: datetime.now(timezone.utc)
    )
