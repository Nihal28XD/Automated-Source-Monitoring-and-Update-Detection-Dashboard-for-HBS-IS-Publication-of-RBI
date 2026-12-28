"""System, dashboard, source, scheduler, and notification schemas."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from database.models import normalize_publication_type
from backend.schemas.common import normalize_optional_keywords, normalize_update_keywords

class HealthResponse(BaseModel):
    """System health check response."""
    status: str = Field("healthy", description="Application health status")
    database: str = Field(..., description="Database connection status")
    database_type: str = Field(..., description="Dialect: postgresql or sqlite")
    database_url_masked: str = Field(..., description="Masked connection URL")
    tables_total: int = Field(..., description="Total tables in registry")
    active_tables: int = Field(..., description="Number of actively monitored tables")
    configured_15_tables: int = Field(..., description="Count of Tables 001-015 present")
    timestamp: datetime = Field(..., description="Current UTC timestamp")



class DashboardStatsResponse(BaseModel):
    """Aggregate dashboard statistics."""
    total_tables: int
    active_tables: int
    inactive_tables: int
    checked_today: int
    pending_today: int
    updated_today: int
    no_new_data_today: int
    unavailable_today: int
    errors_today: int
    emails_sent_today: int
    emails_failed_today: int
    last_monitoring_run: str
    due_tables: int
    status_distribution: Dict[str, int]


class TrendItem(BaseModel):
    """7-day activity trend point."""
    date: str
    checked: int
    updated: int


class OrgStatItem(BaseModel):
    """Tables count by organization."""
    organization: str
    count: int


class PublicationQCStats(BaseModel):
    """QC statistics for publication targeting."""
    configured_count: int
    missing_target_count: int
    missing_endpoint_count: int
    missing_both_count: int
    total_tables: int



class SourceSummary(BaseModel):
    """Source item with health metrics."""
    source_id: int
    source_name: str
    organization: str
    publication_name: str
    access_method: str
    frequency: str
    active: bool
    source_url: str
    api_url: Optional[str] = ""
    api_status: str
    failure_count: int
    last_successful_check: Optional[str] = None
    last_failed_check: Optional[str] = None
    table_count: int
    table_numbers: str


class SourcesPageResponse(BaseModel):
    """Sources page data with summary cards."""
    sources: List[SourceSummary]
    healthy_count: int
    degraded_count: int
    unavailable_count: int
    api_verified_count: int
    scraper_count: int



class SchedulerInfoResponse(BaseModel):
    """Scheduler observability and status report."""
    scheduler_status: str
    is_live_run: bool
    current_run_status: str
    monitoring_window: str
    last_run_time: Optional[str] = None
    next_run_at: Optional[str] = None
    current_table_number: Optional[str] = None
    current_table_name: Optional[str] = None
    current_source: Optional[str] = None
    current_endpoint: Optional[str] = None
    tables_total: int = 0
    tables_checked: int = 0
    tables_due: int = 0
    tables_scheduled_today: int = 0
    tables_pending: int = 0
    tables_updated: int = 0
    tables_no_new_data: int = 0
    tables_unavailable: int = 0
    tables_failed: int = 0
    schedule_mode: str = "DAILY + JITTER"
    jitter: str = "±30 minutes"
    min_source_interval: str = "30 seconds"
    max_concurrency: int = 5
    max_concurrent_requests_per_source: int = 1
    last_table_checked_str: Optional[str] = None
    next_table_str: Optional[str] = None
    last_run_tables_checked: int = 0
    last_run_tables_updated: int = 0
    last_run_tables_no_new_data: int = 0
    last_run_tables_unavailable: int = 0
    last_run_tables_failed: int = 0
    latest_run_duration: Optional[float] = None
    last_error: Optional[str] = None


class NotificationItem(BaseModel):
    """Outbound notification log entry."""
    id: int
    source_name: Optional[str] = None
    table_number: Optional[str] = None
    table_name: Optional[str] = None
    notification_type: str
    recipient: str
    subject: str
    sent_at: str
    delivery_status: str
    error_message: Optional[str] = None


class PaginatedNotificationsResponse(BaseModel):
    """Paginated notifications response."""
    items: List[NotificationItem]
    total: int
    page: int
    page_size: int
    total_pages: int


class NotificationStatsResponse(BaseModel):
    """Notification KPI metrics."""
    sent: int
    failed: int
    pending: int
    total: int
    delivery_rate: float



class SettingsResponse(BaseModel):
    """Application settings summary."""
    app_name: str
    app_version: str
    database_type: str
    database_url_masked: str
    monitoring_window: str
    check_interval_minutes: int
    scheduler_timezone: str
    smtp_host: str
    smtp_port: int
    smtp_user_masked: str
    notification_recipient: str
    log_level: str
    cors_allowed_origins: List[str]


# -------------------------------------------------------------------------
# URL-Driven Discovery and Onboarding Schemas
# -------------------------------------------------------------------------

