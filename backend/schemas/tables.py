"""HBS table, verification, copy-config, and artifact schemas."""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Dict, List, Optional, Union

from pydantic import BaseModel, Field, field_validator, model_validator

from database.models import normalize_publication_type
from backend.schemas.common import normalize_optional_keywords, normalize_update_keywords

class MonitoringStateResponse(BaseModel):
    """Minimal monitoring state entity: Table Number | Current SHA-256."""
    table_number: str = Field(..., description="Monitored table number, e.g. '001'")
    current_sha256: Optional[str] = Field(None, description="Cryptographic SHA-256 hash of the currently tracked document")
    current_hash: Optional[str] = Field(None, description="Cryptographic SHA-256 hash of the currently tracked document")


class PublicationSnapshotResponse(BaseModel):
    """Snapshot representation of rolling publication."""
    id: Optional[int] = None
    table_id: Optional[int] = None
    label: Optional[str] = None
    period: Optional[str] = None
    publication_label: Optional[str] = None
    publication_period: Optional[str] = None
    publication_month: Optional[int] = None
    publication_year: Optional[int] = None
    uploaded_date: Optional[str] = None
    document_url: Optional[str] = None
    document_type: Optional[str] = "PDF"
    artifact_type: Optional[str] = "PDF"
    file_size: Optional[int] = None
    sha256: Optional[str] = None
    discovered_at: Optional[str] = None
    is_current: bool = True
    acquisition_method: Optional[str] = None
    category: Optional[str] = None
    source_published_at: Optional[str] = None
    source_last_updated_at: Optional[str] = None
    source_date_type: Optional[str] = None
    source_date_confidence: Optional[float] = None
    source_date_evidence: Optional[str] = None
    raw_metadata: Optional[Dict[str, Any]] = None
    first_detected_at: Optional[str] = None
    last_content_change_at: Optional[str] = None


class TableSummary(BaseModel):
    """Summary representation of a monitored HBS table."""
    id: int
    table_number: str
    table_name: str
    organization: Optional[str] = None
    website_url: Optional[str] = None
    publication_title: Optional[str] = None
    publication_keywords: Optional[str] = None
    current_hash: Optional[str] = None
    current_content_hash: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    last_data_change_at: Optional[str] = None
    last_check_status: Optional[str] = None
    source_name: Optional[str] = None
    source_url: Optional[str] = None
    monitoring_endpoint_url: Optional[str] = None
    publication_target: Optional[str] = None
    publication_section: Optional[str] = None
    publication_name: Optional[str] = None
    publication_heading: Optional[str] = None
    publication_variant: Optional[str] = None
    access_method: Optional[str] = None
    frequency: Optional[str] = None
    preferred_language: Optional[str] = "English"
    language_handling: Optional[str] = "AUTO"
    active: bool
    is_hidden: bool = False
    current_sha256: Optional[str] = None
    last_checked_at: Optional[str] = None
    next_check_at: Optional[str] = None
    publication: Optional[PublicationSnapshotResponse] = None
    current_publication: Optional[PublicationSnapshotResponse] = None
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
    api_url: Optional[str] = None
    api_endpoint: Optional[str] = None
    official_api_endpoint: Optional[str] = None
    api_base_url: Optional[str] = None
    reporting_period: Optional[str] = None
    source_published_at: Optional[str] = None
    source_last_updated_at: Optional[str] = None
    source_date_type: Optional[str] = None
    source_date_confidence: Optional[float] = None
    source_date_evidence: Optional[str] = None
    raw_metadata: Optional[Dict[str, Any]] = None
    first_detected_at: Optional[str] = None
    last_content_change_detected_at: Optional[str] = None
    last_successful_download_at: Optional[str] = None


class TableDetail(TableSummary):
    """Detailed metadata for a monitored HBS table."""
    chapter_name: Optional[str] = None
    api_url: Optional[str] = None
    api_endpoint: Optional[str] = None
    official_api_endpoint: Optional[str] = None
    api_base_url: Optional[str] = None
    api_parameters: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    publication_parameters: Optional[str] = None
    target_type: Optional[str] = None
    uploaded_date: Optional[str] = None
    api_status: Optional[str] = None
    publication_type: Optional[str] = None
    publication_keywords: Optional[str] = None
    publication_exclude_keywords: Optional[str] = None
    expected_release_month: Optional[int] = None
    expected_release_day: Optional[int] = None
    remarks: Optional[str] = None
    last_acquisition: Optional[str] = None
    notification_enabled: bool = True
    status: Optional[str] = None
    latest_publication: Optional[str] = None
    latest_publication_date: Optional[str] = None
    publication_period: Optional[str] = None
    days_delayed: Optional[int] = None
    is_due: Optional[bool] = None
    source_id: Optional[int] = None
    publication: Optional[PublicationSnapshotResponse] = None
    current_publication: Optional[PublicationSnapshotResponse] = None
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

    @field_validator("publication_keywords", mode="before")
    @classmethod
    def validate_publication_keywords(cls, v: Any) -> Optional[str]:
        return normalize_optional_keywords(v)

    @field_validator("publication_type", mode="before")
    @classmethod
    def normalize_publication_type_field(cls, v: Any) -> Optional[str]:
        return normalize_publication_type(v)


class TableBrief(BaseModel):
    """Minimal representation of a table for search/selector dropdowns."""
    id: int
    table_number: str
    table_name: str
    organization: Optional[str] = None
    source_url: Optional[str] = None
    monitoring_endpoint_url: Optional[str] = None
    api_url: Optional[str] = None
    api_endpoint: Optional[str] = None
    official_api_endpoint: Optional[str] = None
    api_base_url: Optional[str] = None
    api_parameters: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    publication_parameters: Optional[str] = None
    target_type: Optional[str] = None
    access_method: Optional[str] = None
    publication_target: Optional[str] = None
    publication_section: Optional[str] = None
    publication_name: Optional[str] = None
    publication_heading: Optional[str] = None
    publication_variant: Optional[str] = None
    publication_keywords: Optional[str] = None
    publication_exclude_keywords: Optional[str] = None
    publication_type: Optional[str] = None
    frequency: Optional[str] = None
    expected_release_month: Optional[int] = None
    expected_release_day: Optional[int] = None
    preferred_language: Optional[str] = "English"
    language_handling: Optional[str] = "AUTO"
    active: bool = True
    is_hidden: bool = False

    @field_validator("publication_keywords", mode="before")
    @classmethod
    def validate_publication_keywords(cls, v: Any) -> Optional[str]:
        return normalize_optional_keywords(v)

    @field_validator("publication_type", mode="before")
    @classmethod
    def normalize_publication_type_field(cls, v: Any) -> Optional[str]:
        return normalize_publication_type(v)



class PaginatedTablesResponse(BaseModel):
    """Paginated list of tables with QC stats."""
    items: List[Dict[str, Any]]
    total: int
    page: int
    page_size: int
    total_pages: int
    config_stats: PublicationQCStats


class TableCreateRequest(BaseModel):
    """Payload to add a new HBS-IS table."""
    table_number: str
    table_name: str
    organization: str
    source_url: str
    website_url: Optional[str] = None
    publication_title: Optional[str] = None
    monitoring_endpoint_url: Optional[str] = None
    publication_target: Optional[str] = None
    publication_section: Optional[str] = None
    publication_heading: Optional[str] = None
    publication_name: Optional[str] = None
    publication_variant: Optional[str] = None
    publication_keywords: Optional[str] = None
    publication_exclude_keywords: Optional[str] = None
    api_url: Optional[str] = None
    api_endpoint: Optional[str] = None
    official_api_endpoint: Optional[str] = None
    api_base_url: Optional[str] = None
    api_parameters: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    publication_parameters: Optional[str] = None
    target_type: Optional[str] = None
    access_method: str = "AUTO"
    publication_type: str = "AUTO"
    frequency: str = "DAILY"
    expected_release_month: Optional[int] = 0
    expected_release_day: Optional[int] = 0
    initial_next_check_date: Optional[str] = None
    initial_next_check_time: Optional[str] = None
    preferred_language: Optional[str] = "English"
    language_handling: Optional[str] = "AUTO"
    active: bool = True

    @model_validator(mode="before")
    @classmethod
    def resolve_api_field_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            api_val = (
                data.get("api_url")
                or data.get("api_endpoint")
                or data.get("official_api_endpoint")
                or data.get("api_base_url")
            )
            if api_val is not None:
                data["api_url"] = api_val
        return data

    @field_validator("publication_keywords", mode="before")
    @classmethod
    def validate_publication_keywords(cls, v: Any) -> Optional[str]:
        return normalize_update_keywords(v)

    @field_validator("api_url")
    @classmethod
    def validate_api_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v_str = str(v).strip()
        if not v_str:
            return None
        if not (v_str.startswith("http://") or v_str.startswith("https://")):
            raise ValueError(f"API endpoint URL must start with http:// or https:// (received: '{v_str}')")
        return v_str

    @field_validator("publication_type", mode="before")
    @classmethod
    def validate_publication_type(cls, v: Any) -> str:
        return normalize_publication_type(v) or "AUTO"


class TableUpdateRequest(BaseModel):
    """Payload to update an existing table configuration."""
    table_name: str
    table_number: Optional[str] = None
    organization: Optional[str] = None
    source_url: Optional[str] = None
    website_url: Optional[str] = None
    publication_title: Optional[str] = None
    monitoring_endpoint_url: Optional[str] = None
    publication_target: Optional[str] = None
    publication_section: Optional[str] = None
    publication_heading: Optional[str] = None
    publication_name: Optional[str] = None
    publication_variant: Optional[str] = None
    publication_keywords: Optional[str] = None
    publication_exclude_keywords: Optional[str] = None
    api_url: Optional[str] = None
    api_endpoint: Optional[str] = None
    official_api_endpoint: Optional[str] = None
    api_base_url: Optional[str] = None
    clear_api_url: Optional[bool] = False
    api_parameters: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    publication_parameters: Optional[str] = None
    target_type: Optional[str] = None
    access_method: str = "AUTO"
    publication_type: str = "AUTO"
    frequency: str = "DAILY"
    expected_release_month: Optional[int] = 0
    expected_release_day: Optional[int] = 0
    preferred_language: Optional[str] = "English"
    language_handling: Optional[str] = "AUTO"
    active: bool = True
    is_hidden: Optional[bool] = None

    @model_validator(mode="before")
    @classmethod
    def resolve_api_field_aliases(cls, data: Any) -> Any:
        if isinstance(data, dict):
            api_val = (
                data.get("api_url")
                or data.get("api_endpoint")
                or data.get("official_api_endpoint")
                or data.get("api_base_url")
            )
            if api_val is not None:
                data["api_url"] = api_val
        return data

    @field_validator("publication_keywords", mode="before")
    @classmethod
    def validate_publication_keywords(cls, v: Any) -> Optional[str]:
        return normalize_update_keywords(v)

    @field_validator("api_url")
    @classmethod
    def validate_api_url(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v_str = str(v).strip()
        if not v_str:
            return None
        if v_str == "__CLEAR__":
            return "__CLEAR__"
        if not (v_str.startswith("http://") or v_str.startswith("https://")):
            raise ValueError(f"API endpoint URL must start with http:// or https:// (received: '{v_str}')")
        return v_str

    @field_validator("publication_type", mode="before")
    @classmethod
    def validate_publication_type(cls, v: Any) -> Optional[str]:
        return normalize_publication_type(v) or "AUTO"


class ToggleActiveRequest(BaseModel):
    """Payload to toggle table active status."""
    active: bool


class ToggleHiddenRequest(BaseModel):
    """Payload to toggle table hidden status."""
    is_hidden: bool


class VerifyApiRequest(BaseModel):
    """Dry-run test request for official API endpoint or target endpoint."""
    api_url: str
    publication_target: Optional[str] = None
    publication_section: Optional[str] = None
    publication_variant: Optional[str] = None
    publication_keywords: Optional[str] = None
    publication_exclude_keywords: Optional[str] = None
    table_name: Optional[str] = None
    organization: Optional[str] = None
    api_parameters: Optional[str] = None
    publication_parameters: Optional[str] = None
    target_type: Optional[str] = None
    preferred_language: Optional[str] = "English"
    language_handling: Optional[str] = "AUTO"


class VerifyApiResponse(BaseModel):
    """Dry-run API verification outcome."""
    success: bool
    target_type: Optional[str] = None
    http_status: Optional[int] = None
    content_type: Optional[str] = None
    response_time_ms: Optional[int] = None
    records_found: Optional[int] = None
    accepted_candidates_count: Optional[int] = None
    rejected_candidates_count: Optional[int] = None
    publication_title: Optional[str] = None
    latest_publication: Optional[str] = None
    publication_period: Optional[str] = None
    normalized_period: Optional[str] = None
    uploaded_date: Optional[str] = None
    publication_year: Optional[int] = None
    document_url: Optional[str] = None
    artifact_type: Optional[str] = None
    artifact_sha256: Optional[str] = None
    file_hash: Optional[str] = None
    language_status: Optional[str] = None
    detected_language: Optional[str] = None
    language_diagnostics: Optional[Dict[str, Any]] = None
    status: Optional[str] = None
    error: Optional[str] = None
    remarks: Optional[str] = None
    rejected_candidates: Optional[List[Dict[str, Any]]] = None

    @field_validator("http_status", mode="before")
    @classmethod
    def parse_http_status(cls, v: Any) -> Optional[int]:
        if v is None or v == "N/A" or v == "":
            return None
        try:
            return int(v)
        except (ValueError, TypeError):
            return None


class VerifyTargetRequest(BaseModel):
    """Dry-run test request for any monitoring target (AUTO, PUBLICATION_LISTING, API, DASHBOARD, DOCUMENT)."""
    target_url: str
    target_type: str = "AUTO"
    publication_parameters: Optional[str] = None
    publication_target: Optional[str] = None
    publication_section: Optional[str] = None
    publication_variant: Optional[str] = None
    publication_keywords: Optional[str] = None
    publication_exclude_keywords: Optional[str] = None
    table_name: Optional[str] = None
    table_number: Optional[str] = None
    organization: Optional[str] = None
    api_parameters: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    preferred_language: Optional[str] = "English"
    language_handling: Optional[str] = "AUTO"


class VerifyTargetResponse(BaseModel):
    """Dry-run verification outcome for target verification."""
    success: bool
    target_type: str = "AUTO"
    target_url: Optional[str] = None
    http_status: Optional[int] = None
    content_type: Optional[str] = None
    response_time_ms: Optional[int] = None
    records_found: Optional[int] = None
    latest_publication: Optional[str] = None
    normalized_period: Optional[str] = None
    publication_period: Optional[str] = None
    uploaded_date: Optional[str] = None
    document_url: Optional[str] = None
    artifact_type: Optional[str] = None
    artifact_sha256: Optional[str] = None
    sha256: Optional[str] = None
    previous_sha256: Optional[str] = None
    file_size: Optional[int] = None
    section: Optional[str] = None
    section_found: Optional[bool] = None
    discovered_sections_count: Optional[int] = None
    target: Optional[str] = None
    comparison: Optional[str] = None
    language_status: Optional[str] = None
    detected_language: Optional[str] = None
    language_diagnostics: Optional[Dict[str, Any]] = None
    status: Optional[str] = None
    remarks: Optional[str] = None
    error: Optional[str] = None
    error_detail: Optional[str] = None
    accepted_candidates_count: Optional[int] = None
    rejected_candidates_count: Optional[int] = None

    @field_validator("http_status", mode="before")
    @classmethod
    def parse_http_status(cls, v: Any) -> Optional[int]:
        if v is None or v == "N/A" or v == "":
            return None
        try:
            return int(v)
        except (ValueError, TypeError):
            return None


class CopyConfigPreviewRequest(BaseModel):
    """Request to preview configuration copy from source table to targets."""
    source_table_number: Optional[str] = None
    source_table_id: Optional[int] = None
    target_table_numbers: Optional[List[str]] = None
    target_table_ids: Optional[List[int]] = None
    fields: Optional[List[str]] = None


class CopyConfigApplyRequest(BaseModel):
    """Request to apply configuration copy from source table to targets."""
    source_table_number: Optional[str] = None
    source_table_id: Optional[int] = None
    target_table_numbers: Optional[List[str]] = None
    target_table_ids: Optional[List[int]] = None
    fields: Optional[List[str]] = None


class CopyConfigurationResponse(BaseModel):
    """Clean reusable configuration dictionary for copying into another table."""
    source_table_number: str
    source_table_name: str
    organization: Optional[str] = None
    source_url: Optional[str] = None
    monitoring_endpoint_url: Optional[str] = None
    access_method: Optional[str] = None
    api_url: Optional[str] = None
    api_parameters: Optional[str] = None
    dashboard_parameters: Optional[str] = None
    publication_parameters: Optional[str] = None
    target_type: Optional[str] = None
    publication_heading: Optional[str] = None
    publication_name: Optional[str] = None
    publication_section: Optional[str] = None
    publication_target: Optional[str] = None
    publication_variant: Optional[str] = None
    publication_keywords: Optional[str] = None
    publication_exclude_keywords: Optional[str] = None
    publication_type: Optional[str] = None
    frequency: Optional[str] = None
    preferred_language: Optional[str] = "English"
    language_handling: Optional[str] = "AUTO"
    active: bool = True

    @field_validator("publication_keywords", mode="before")
    @classmethod
    def validate_publication_keywords(cls, v: Any) -> Optional[str]:
        return normalize_optional_keywords(v)

    @field_validator("publication_type", mode="before")
    @classmethod
    def normalize_publication_type_field(cls, v: Any) -> Optional[str]:
        return normalize_publication_type(v)



class WorkbookChangeItem(BaseModel):
    """Item representation of a workbook/cell change record."""
    id: int
    hbs_table_id: int
    table_id: int
    from_artifact_id: Optional[int] = None
    to_artifact_id: int
    change_type: str
    worksheet_name: Optional[str] = None
    cell_reference: Optional[str] = None
    row_context: Optional[str] = None
    column_context: Optional[str] = None
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    summary: Optional[str] = None
    detected_at: Optional[str] = None
    created_at: Optional[str] = None


class ArtifactVersionItem(BaseModel):
    """Item representation of a publication artifact version."""
    id: int
    hbs_table_id: int
    table_id: int
    version_number: int
    sha256: str
    file_size: Optional[int] = None
    document_url: Optional[str] = None
    content_type: Optional[str] = None
    storage_path: Optional[str] = None
    reporting_period: Optional[str] = None
    source_published_at: Optional[str] = None
    source_last_updated_at: Optional[str] = None
    detected_at: Optional[str] = None
    change_summary: Optional[str] = None
    change_type: Optional[str] = None
    is_current: bool = True
    created_at: Optional[str] = None



class BaselineArtifactDTO(BaseModel):
    """Details of the currently stored baseline artifact for a table."""
    publication_title: str
    file_name: str
    file_format: str
    reporting_period: Optional[str] = None
    source_upload_date: Optional[str] = None
    first_detected_at: Optional[str] = None
    last_downloaded_at: Optional[str] = None
    sha256: str
    baseline_status: str
    document_url: Optional[str] = None
    download_available: bool = False


class LatestComparisonDTO(BaseModel):
    """Details of the most recent comparison result against baseline."""
    comparison_result: str
    last_compared_at: Optional[str] = None
    new_artifact_discovered: bool = False
    is_different_from_baseline: bool = False
    old_file_name: Optional[str] = None
    new_file_name: Optional[str] = None
    old_sha256: Optional[str] = None
    new_sha256: Optional[str] = None
    summary: Optional[str] = None


class ArtifactVersionDTO(BaseModel):
    """Historical artifact version record."""
    id: int
    version_id: str
    version_number: int
    file_name: str
    sha256: str
    detected_at: Optional[str] = None
    acquisition_method: Optional[str] = None
    validation_result: str = "VALID"
    is_current: bool = False
    reporting_period: Optional[str] = None
    file_size: Optional[int] = None
    change_type: Optional[str] = None
    change_summary: Optional[str] = None
    document_url: Optional[str] = None
    download_available: bool = False


class ArtifactChangeSummaryResponse(BaseModel):
    """Consolidated artifact-level change history and baseline summary."""
    table_number: str
    table_name: str
    organization: str
    current_baseline: Optional[BaselineArtifactDTO] = None
    latest_comparison: Optional[LatestComparisonDTO] = None
    previous_versions: List[ArtifactVersionDTO] = []
    granular_changes_count: int = 0



