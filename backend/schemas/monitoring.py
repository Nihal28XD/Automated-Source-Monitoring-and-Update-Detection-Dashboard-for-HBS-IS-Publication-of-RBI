"""Monitoring run, history, and per-table check schemas."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from database.models import normalize_publication_type
from backend.schemas.common import normalize_optional_keywords, normalize_update_keywords

class CheckTableResponse(BaseModel):
    """Response returned when an on-demand table check is triggered."""
    table_id: Optional[int] = None
    table_number: str
    table_name: str
    status: str
    change_detected: bool
    previous_sha256: Optional[str] = None
    current_sha256: Optional[str] = None
    current_hash: Optional[str] = None
    current_content_hash: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    notification_sent: bool
    notification_status: str
    summary: Optional[str] = None
    checked_at: str
    access_method: Optional[str] = None
    detected_acquisition_method: Optional[str] = None
    diagnostic_reason: Optional[str] = None
    latency_ms: Optional[int] = None
    latest_publication_title: Optional[str] = None
    notification_error: Optional[str] = None
    stage_status: Optional[str] = None
    automated_discovery_status: Optional[str] = None
    interactive_browser_status: Optional[str] = None
    candidates_discovered_count: Optional[int] = 0
    selected_publication: Optional[str] = None
    reporting_period: Optional[str] = None
    source_upload_date: Optional[str] = None
    sha256: Optional[str] = None



class MonitoringHistoryItem(BaseModel):
    """Single monitoring history record."""
    history_id: int
    table_number: Optional[str] = None
    table_name: Optional[str] = None
    source_id: int
    source_name: str
    organization: str
    publication_name: Optional[str] = None
    access_method_used: Optional[str] = None
    configuration_mode: Optional[str] = "AUTO"
    attempted_methods: Optional[str] = None
    status: str
    detected_at: str
    publication_date: Optional[str] = None
    publication_period: Optional[str] = None
    uploaded_date: Optional[str] = None
    target_type: Optional[str] = None
    response_time_ms: Optional[int] = 0
    source_url: Optional[str] = None
    document_url: Optional[str] = None
    remarks: Optional[str] = None
    hash_value: Optional[str] = None
    file_hash: Optional[str] = None
    source_published_at: Optional[str] = None
    source_last_updated_at: Optional[str] = None
    source_date_type: Optional[str] = None
    source_date_confidence: Optional[float] = None
    source_date_evidence: Optional[str] = None
    raw_metadata: Optional[Dict[str, Any]] = None
    change_type: Optional[str] = None
    change_details: Optional[str] = None


class PaginatedHistoryResponse(BaseModel):
    """Paginated monitoring history response."""
    items: List[MonitoringHistoryItem]
    total: int
    page: int
    page_size: int
    total_pages: int



class TableRunResultItem(BaseModel):
    """Detailed result for an individual table checked during a monitoring run."""
    table_id: Optional[int] = None
    table_number: str
    table_name: str
    status: str
    change_detected: bool
    summary: Optional[str] = None
    notification_sent: bool = False
    error_message: Optional[str] = None
    detected_acquisition_method: Optional[str] = None
    diagnostic_reason: Optional[str] = None
    stage_status: Optional[str] = None
    automated_discovery_status: Optional[str] = None
    interactive_browser_status: Optional[str] = None
    candidates_discovered_count: Optional[int] = 0
    selected_publication: Optional[str] = None
    reporting_period: Optional[str] = None
    source_upload_date: Optional[str] = None
    sha256: Optional[str] = None
    previous_checked_at: Optional[str] = None
    current_checked_at: Optional[str] = None
    failure_category: Optional[str] = None
    display_status: Optional[str] = None
    organization: Optional[str] = None
    current_stage: Optional[str] = None
    last_successful_operation: Optional[str] = None
    last_progress_at: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    deadline_at: Optional[str] = None
    timeout_seconds: Optional[int] = None
    elapsed_seconds: Optional[float] = None
    remaining_seconds: Optional[float] = None
    estimated_remaining_seconds: Optional[float] = None
    progress_percent: Optional[int] = None
    safety_ceiling_seconds: Optional[int] = None
    stall_timeout_seconds: Optional[int] = None
    is_stalled: Optional[bool] = False
    stalled_reason: Optional[str] = None
    task_id: Optional[str] = None
    queue_stage: Optional[str] = None
    attempt_number: Optional[int] = None
    deferral_reason: Optional[str] = None
    cancellation_requested: Optional[bool] = False
    cancellation_reason: Optional[str] = None
    visited_pages: Optional[List[str]] = None
    stage_timings_history: Optional[List[Dict[str, Any]]] = None
    stage_timings_ms: Optional[Dict[str, int]] = None


class MonitoringRunRequest(BaseModel):
    """Trigger monitoring run request."""
    force_all: bool = False
    table_ids: Optional[List[Union[int, str]]] = None
    background: bool = True


class MonitoringRunResponse(BaseModel):
    """Trigger monitoring run response."""
    evaluated_count: int
    message: str
    timestamp: str
    run_id: Optional[str] = None
    status: Optional[str] = None
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    duration_seconds: Optional[float] = None
    total_configured_tables: Optional[int] = None
    successfully_checked_tables: Optional[int] = None
    new_data_detected_count: Optional[int] = None
    no_new_data_count: Optional[int] = None
    failed_checks_count: Optional[int] = None
    skipped_count: Optional[int] = 0
    not_run_count: Optional[int] = None
    remaining_count: Optional[int] = None
    normal_pending_count: Optional[int] = 0
    deferred_count: Optional[int] = 0
    elapsed_seconds: Optional[float] = None
    current_table_number: Optional[str] = None
    current_table_name: Optional[str] = None
    current_organization: Optional[str] = None
    current_stage: Optional[str] = None
    current_queue_stage: Optional[str] = None
    current_operation: Optional[str] = None
    current_estimated_remaining_seconds: Optional[float] = None
    last_heartbeat_at: Optional[str] = None
    last_progress_at: Optional[str] = None
    stage_started_at: Optional[str] = None
    retry_count: Optional[int] = 0
    stalled_reason: Optional[str] = None
    cancel_requested: Optional[bool] = None
    notification_delivery_status: Optional[str] = None
    selected_count: Optional[int] = None
    successful_count: Optional[int] = None
    changed_count: Optional[int] = None
    failed_count: Optional[int] = None
    results: Optional[List[TableRunResultItem]] = None


class MonitoringRunCancelResponse(BaseModel):
    """Response for cooperative cancellation request."""
    run_id: str
    status: str
    cancel_requested: bool
    message: str


class MonitoringRunQueueModifyRequest(BaseModel):
    """Request to add or remove tables in an active monitoring run queue."""
    table_ids: List[Union[int, str]]


class MonitoringRunTableCancelRequest(BaseModel):
    """Request to cancel/skip the currently executing table in an active run."""
    table_id: Optional[Union[int, str]] = None


class MonitoringRunQueueModifyResponse(BaseModel):
    """Response after modifying an active monitoring run queue or cancelling current table."""
    run_id: str
    added_count: int = 0
    removed_count: int = 0
    already_present_count: int = 0
    skipped_count: int = 0
    message: str
    run: Optional[MonitoringRunResponse] = None


class MonitoringRunSummaryItem(BaseModel):
    """Summary metadata for a persisted monitoring run."""
    run_id: str
    status: str
    schedule_type: str
    started_at: Optional[str] = None
    completed_at: Optional[str] = None
    duration_seconds: Optional[float] = None
    tables_total: int = 0
    tables_checked: int = 0
    tables_updated: int = 0
    tables_no_new_data: int = 0
    tables_unavailable: int = 0
    tables_failed: int = 0
    emails_sent: int = 0
    emails_failed: int = 0
    notification_delivery_status: str = "NOT_REQUIRED"


class MonitoringRunListResponse(BaseModel):
    """List of persisted monitoring runs."""
    items: List[MonitoringRunSummaryItem]
    total: int


