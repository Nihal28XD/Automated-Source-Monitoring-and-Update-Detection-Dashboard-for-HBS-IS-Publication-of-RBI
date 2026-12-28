"""HBS table catalog, CRUD, configuration copy, verification, and artifact routes."""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, time as dtime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import desc, func, select, text
from sqlalchemy.orm import Session

from backend.dependencies import get_db
from backend.schemas import (
    ArtifactChangeSummaryResponse,
    ArtifactVersionDTO,
    ArtifactVersionItem,
    BaselineArtifactDTO,
    CheckTableResponse,
    CopyConfigApplyRequest,
    CopyConfigPreviewRequest,
    CopyConfigurationResponse,
    DashboardStatsResponse,
    HealthResponse,
    InteractiveBrowserCloseResponse,
    InteractiveBrowserInspectRequest,
    InteractiveBrowserInspectResponse,
    InteractiveBrowserSessionStatusResponse,
    InteractiveBrowserStartRequest,
    InteractiveBrowserStartResponse,
    InteractiveBrowserValidateRequest,
    InteractiveBrowserValidateResponse,
    LatestComparisonDTO,
    ManualDocumentUploadRequest,
    MonitoringHistoryItem,
    MonitoringRunCancelResponse,
    MonitoringRunListResponse,
    MonitoringRunQueueModifyRequest,
    MonitoringRunQueueModifyResponse,
    MonitoringRunRequest,
    MonitoringRunResponse,
    MonitoringRunSummaryItem,
    MonitoringRunTableCancelRequest,
    MonitoringStateResponse,
    NotificationItem,
    NotificationStatsResponse,
    OnboardingSaveRequest,
    OnboardingSaveResponse,
    OnboardingTestRunRequest,
    OnboardingTestRunResponse,
    OrgStatItem,
    PaginatedHistoryResponse,
    PaginatedNotificationsResponse,
    PaginatedTablesResponse,
    PublicationQCStats,
    SchedulerInfoResponse,
    SettingsResponse,
    SourcesPageResponse,
    SourceSummary,
    TableBrief,
    TableCreateRequest,
    TableDetail,
    TableSummary,
    TableUpdateRequest,
    ToggleActiveRequest,
    ToggleHiddenRequest,
    TrendItem,
    UrlInspectRequest,
    UrlInspectResponse,
    ValidateCandidateRequest,
    ValidateCandidateResponse,
    VerifyApiRequest,
    VerifyApiResponse,
    VerifyTargetRequest,
    VerifyTargetResponse,
    WorkbookChangeItem,
)
from config.settings import settings
from database.database import get_engine
from database.models import (
    DailyTableExecution,
    DailyTableSchedule,
    HBSTable,
    MonitoringHistory,
    MonitoringRun,
    MonitoringState,
    MonitoringStatus,
    NotificationLog,
    NotificationOutbox,
    PublicationType,
    SchedulerState,
    Source,
    normalize_publication_type,
)
from scrapers.base_scraper import PublicationMetadata
from services.comparison_service import ComparisonResult, ComparisonService
from services.dashboard_service import (
    DashboardService,
    format_short_dt,
    format_utc_and_ist,
    validate_official_api_url,
)
from services.monitor_service import MonitorService
from services.notification_service import NotificationService
from services.scheduler_status_service import SchedulerStatusService
from utils.helpers import is_valid_sha256, normalize_to_utc, now_utc

logger = logging.getLogger("rbi_monitor.api")
router = APIRouter()


# ─── Table Catalog Endpoints ────────────────────────────────────────────────


@router.get("/api/tables/all-brief", response_model=List[TableBrief], tags=["Tables"])
def list_tables_brief(db: Session = Depends(get_db)) -> List[dict]:
    """Lightweight sorted list of all tables for dropdowns and copy configuration selectors."""
    records = db.execute(
        select(HBSTable, Source)
        .join(Source, HBSTable.source_id == Source.id)
        .order_by(HBSTable.table_number.asc())
    ).all()

    result = []
    for t, s in records:
        method_val = (
            t.access_method.value if t.access_method and hasattr(t.access_method, "value")
            else str(t.access_method or s.access_method or "AUTO")
        )
        pub_type_val = (
            normalize_publication_type(t.publication_type)
            or normalize_publication_type(s.publication_type)
            or "AUTO"
        )
        freq_val = (
            t.frequency.value if t.frequency and hasattr(t.frequency, "value")
            else str(t.frequency or s.frequency or "DAILY")
        )
        result.append({
            "id": t.id,
            "table_number": t.table_number,
            "table_name": t.table_name,
            "organization": s.organization,
            "source_url": s.source_url,
            "website_url": getattr(t, "website_url", None) or t.monitoring_endpoint_url or s.source_url,
            "monitoring_endpoint_url": t.monitoring_endpoint_url or s.source_url,
            "api_url": t.api_url or "",
            "api_parameters": getattr(t, "api_parameters", None) or "",
            "access_method": method_val,
            "publication_target": t.publication_target or "",
            "publication_section": t.publication_section or "",
            "publication_heading": t.publication_name or s.publication_name or "",
            "publication_name": t.publication_name or s.publication_name or "",
            "publication_variant": t.publication_variant or "",
            "publication_keywords": t.publication_keywords or "",
            "publication_exclude_keywords": t.publication_exclude_keywords or "",
            "publication_type": pub_type_val,
            "frequency": freq_val,
            "expected_release_month": t.expected_release_month,
            "expected_release_day": t.expected_release_day,
            "active": t.active,
            "is_hidden": bool(getattr(t, "is_hidden", False)),
        })
    return result


@router.get("/api/tables", response_model=Any, tags=["Tables"])
def list_tables(
    page: Optional[int] = Query(None, ge=1, description="Page number"),
    page_size: Optional[int] = Query(None, ge=1, le=500, description="Items per page"),
    search: Optional[str] = Query(None, description="Search term for number, name, publication, or source"),
    status_filter: Optional[str] = Query(None, alias="status", description="Filter by monitoring status"),
    active: Optional[bool] = Query(None, description="Filter by active state"),
    frequency: Optional[str] = Query(None, description="Filter by update frequency"),
    access_method: Optional[str] = Query(None, description="Filter by access method"),
    config_filter: Optional[str] = Query(None, description="Filter by publication configuration status"),
    hidden: Optional[str] = Query("visible", description="Filter by hidden status: 'visible' (default), 'hidden', or 'all'"),
    sort_by: str = Query("table_number", description="Sort field"),
    sort_order: str = Query("asc", description="Sort direction"),
    all_records: bool = Query(False, alias="all", description="Return all matching records unpaginated"),
    db: Session = Depends(get_db),
) -> Any:
    """Get tables catalog with search, filtering, sorting, pagination, and publication targeting QC metrics."""
    tables_list = DashboardService.get_all_tables(db)
    qc_stats = DashboardService.get_publication_configuration_stats(db)

    # 1. Search Filter
    if search and search.strip():
        tables_list = DashboardService.filter_tables_catalog(tables=tables_list, search_term=search.strip())

    # 2. Config Filter
    if config_filter:
        cf_clean = config_filter.lower()
        if "incomplete" in cf_clean:
            tables_list = [t for t in tables_list if t.get("configuration_incomplete")]
        elif "configured" in cf_clean:
            tables_list = [t for t in tables_list if t.get("publication_target_configured")]

    # 3. Status Filter
    if status_filter and status_filter != "All Statuses" and status_filter != "All":
        tables_list = [t for t in tables_list if t.get("status") == status_filter]

    # 4. Active Filter
    if active is not None:
        tables_list = [t for t in tables_list if bool(t.get("active")) == active]

    # 5. Frequency Filter
    if frequency and frequency != "All Frequencies" and frequency != "All":
        tables_list = [t for t in tables_list if t.get("frequency") == frequency]

    # 6. Access Method Filter
    if access_method and access_method != "All Methods" and access_method != "All":
        tables_list = [t for t in tables_list if t.get("access_method") == access_method]

    # 7. Hidden Visibility Filter
    if hidden:
        h_clean = hidden.lower().strip()
        if h_clean in ("visible", "false", "visible tables", "visible only"):
            tables_list = [t for t in tables_list if not t.get("is_hidden")]
        elif h_clean in ("hidden", "true", "hidden tables", "hidden only"):
            tables_list = [t for t in tables_list if t.get("is_hidden")]

    # 8. Sorting
    reverse = (sort_order == "desc")
    if sort_by == "table_number":
        tables_list.sort(key=lambda t: t.get("table_number", ""), reverse=reverse)
    elif sort_by == "table_name":
        tables_list.sort(key=lambda t: (t.get("table_name") or "").lower(), reverse=reverse)
    elif sort_by == "organization":
        tables_list.sort(key=lambda t: (t.get("organization") or "").lower(), reverse=reverse)
    elif sort_by == "status":
        tables_list.sort(key=lambda t: t.get("status", ""), reverse=reverse)
    elif sort_by == "last_checked":
        tables_list.sort(key=lambda t: t.get("last_checked_raw") or datetime.min.replace(tzinfo=timezone.utc), reverse=reverse)
    elif sort_by == "next_check":
        tables_list.sort(key=lambda t: t.get("next_check_raw") or datetime.max.replace(tzinfo=timezone.utc), reverse=reverse)

    total = len(tables_list)

    # Backwards compatibility: If called without pagination parameters or filters, return raw list
    if (
        page is None
        and page_size is None
        and not all_records
        and not search
        and not status_filter
        and not config_filter
        and active is None
        and not frequency
        and not access_method
    ):
        return tables_list

    effective_page = page or 1
    effective_page_size = page_size or 25

    if all_records:
        return {
            "items": tables_list,
            "total": total,
            "page": 1,
            "page_size": total,
            "total_pages": 1,
            "config_stats": qc_stats,
        }

    total_pages = max(1, (total + effective_page_size - 1) // effective_page_size)
    clamped_page = max(1, min(effective_page, total_pages)) if total > 0 else 1
    start_idx = (clamped_page - 1) * effective_page_size
    end_idx = min(start_idx + effective_page_size, total)
    page_items = tables_list[start_idx:end_idx]

    return {
        "items": page_items,
        "total": total,
        "page": clamped_page,
        "page_size": effective_page_size,
        "total_pages": total_pages,
        "config_stats": qc_stats,
    }


@router.get("/api/tables/{table_number}", response_model=TableDetail, tags=["Tables"])
def get_table(table_number: str, db: Session = Depends(get_db)) -> dict:
    """Get complete metadata for a specific table by its table number."""
    all_tables = DashboardService.get_all_tables(db)
    matched = next((t for t in all_tables if t.get("table_number") == table_number), None)

    if not matched:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )

    res = dict(matched)
    res["id"] = matched.get("table_id") or matched.get("id")
    res["source_url"] = (
        matched.get("website_url")
        or matched.get("monitoring_endpoint_url")
        or matched.get("source_url")
        or matched.get("base_source_url")
    )
    res["publication_target"] = matched.get("publication_target") or ""
    res["publication_section"] = matched.get("publication_section") or ""
    res["publication_heading"] = matched.get("publication_heading") or matched.get("publication_name") or ""
    res["publication_name"] = matched.get("publication_name") or matched.get("publication_heading") or ""
    res["publication_variant"] = matched.get("publication_variant") or ""
    res["publication_keywords"] = matched.get("publication_keywords") or ""
    res["publication_exclude_keywords"] = matched.get("publication_exclude_keywords") or ""
    res["api_url"] = matched.get("api_url") or ""
    res["api_endpoint"] = matched.get("api_url") or ""
    res["official_api_endpoint"] = matched.get("api_url") or ""
    res["api_base_url"] = matched.get("api_url") or ""
    res["api_parameters"] = matched.get("api_parameters") or ""
    res["dashboard_parameters"] = matched.get("dashboard_parameters") or ""
    res["publication_parameters"] = matched.get("publication_parameters") or ""
    res["target_type"] = matched.get("target_type")
    res["remarks"] = matched.get("remarks") or ""
    curr_h = matched.get("current_hash") or matched.get("current_sha256")
    if not is_valid_sha256(curr_h):
        curr_h = None
    res["current_hash"] = curr_h
    res["current_sha256"] = curr_h
    res["last_checked_at"] = matched.get("last_checked_full") or matched.get("last_checked")
    res["next_check_at"] = matched.get("next_check_full") or matched.get("next_check")
    res["last_acquisition"] = matched.get("last_acquisition") or "—"
    res["days_delayed"] = matched.get("days_delayed", 0)
    res["is_due"] = matched.get("is_due", False)
    res["publication"] = matched.get("publication")
    res["current_publication"] = matched.get("current_publication")
    res["preferred_language"] = matched.get("preferred_language") or "English"
    res["language_handling"] = matched.get("language_handling") or "AUTO"
    res["reporting_period"] = matched.get("reporting_period") or ""
    res["source_published_at"] = matched.get("source_published_at")
    res["source_last_updated_at"] = matched.get("source_last_updated_at")
    res["source_date_type"] = matched.get("source_date_type")
    res["source_date_confidence"] = matched.get("source_date_confidence")
    res["source_date_evidence"] = matched.get("source_date_evidence")
    res["first_detected_at"] = matched.get("first_detected_at")
    res["last_content_change_detected_at"] = matched.get("last_content_change_detected_at")
    res["last_successful_download_at"] = matched.get("last_successful_download_at")
    return res


@router.get("/api/hbs-tables/{table_id}", response_model=TableDetail, tags=["Tables"])
def get_hbs_table(table_id: str, db: Session = Depends(get_db)) -> dict:
    """Get complete metadata and publication snapshot for a specific HBS table by ID or table number."""
    all_tables = DashboardService.get_all_tables(db)
    matched = None
    if table_id.isdigit():
        tid_int = int(table_id)
        matched = next((t for t in all_tables if t.get("table_id") == tid_int or t.get("id") == tid_int), None)
    if not matched:
        matched = next((t for t in all_tables if t.get("table_number") == str(table_id)), None)

    if not matched:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"HBS Table '{table_id}' not found",
        )

    res = dict(matched)
    res["id"] = matched.get("table_id") or matched.get("id")
    res["source_url"] = (
        matched.get("website_url")
        or matched.get("monitoring_endpoint_url")
        or matched.get("source_url")
        or matched.get("base_source_url")
    )
    res["publication_target"] = matched.get("publication_target") or ""
    res["publication_section"] = matched.get("publication_section") or ""
    res["publication_heading"] = matched.get("publication_heading") or matched.get("publication_name") or ""
    res["publication_name"] = matched.get("publication_name") or matched.get("publication_heading") or ""
    res["publication_variant"] = matched.get("publication_variant") or ""
    res["publication_keywords"] = matched.get("publication_keywords") or ""
    res["publication_exclude_keywords"] = matched.get("publication_exclude_keywords") or ""
    res["api_url"] = matched.get("api_url") or ""
    res["api_endpoint"] = matched.get("api_url") or ""
    res["official_api_endpoint"] = matched.get("api_url") or ""
    res["api_base_url"] = matched.get("api_url") or ""
    res["api_parameters"] = matched.get("api_parameters") or ""
    res["dashboard_parameters"] = matched.get("dashboard_parameters") or ""
    res["publication_parameters"] = matched.get("publication_parameters") or ""
    res["target_type"] = matched.get("target_type")
    res["remarks"] = matched.get("remarks") or ""
    curr_h = matched.get("current_hash") or matched.get("current_sha256")
    if not is_valid_sha256(curr_h):
        curr_h = None
    res["current_hash"] = curr_h
    res["current_sha256"] = curr_h
    res["last_checked_at"] = matched.get("last_checked_full") or matched.get("last_checked")
    res["next_check_at"] = matched.get("next_check_full") or matched.get("next_check")
    res["last_acquisition"] = matched.get("last_acquisition") or "—"
    res["days_delayed"] = matched.get("days_delayed", 0)
    res["is_due"] = matched.get("is_due", False)
    res["publication"] = matched.get("publication")
    res["current_publication"] = matched.get("current_publication")
    res["preferred_language"] = matched.get("preferred_language") or "English"
    res["language_handling"] = matched.get("language_handling") or "AUTO"
    res["reporting_period"] = matched.get("reporting_period") or ""
    res["source_published_at"] = matched.get("source_published_at")
    res["source_last_updated_at"] = matched.get("source_last_updated_at")
    res["source_date_type"] = matched.get("source_date_type")
    res["source_date_confidence"] = matched.get("source_date_confidence")
    res["source_date_evidence"] = matched.get("source_date_evidence")
    res["first_detected_at"] = matched.get("first_detected_at")
    res["last_content_change_detected_at"] = matched.get("last_content_change_detected_at")
    res["last_successful_download_at"] = matched.get("last_successful_download_at")
    return res


@router.post("/api/tables", response_model=dict, status_code=status.HTTP_201_CREATED, tags=["Tables"])
def add_table(req: TableCreateRequest, db: Session = Depends(get_db)) -> dict:
    """Register a new HBS-IS table with complete publication and endpoint configuration."""
    clean_num = req.table_number.strip()
    clean_name = req.table_name.strip()
    clean_org = req.organization.strip()
    clean_src = req.source_url.strip()
    clean_end = req.monitoring_endpoint_url.strip() if req.monitoring_endpoint_url else clean_src
    clean_target = req.publication_target.strip() if req.publication_target else None
    clean_section = req.publication_section.strip() if req.publication_section else None
    clean_variant = req.publication_variant.strip() if req.publication_variant else None
    clean_keywords = req.publication_keywords.strip() if req.publication_keywords else None
    clean_exclude = req.publication_exclude_keywords.strip() if req.publication_exclude_keywords else None
    clean_api = None
    for candidate in (req.api_url, req.api_endpoint, req.official_api_endpoint, req.api_base_url):
        if candidate and str(candidate).strip():
            clean_api = str(candidate).strip()
            break
    clean_params = req.api_parameters.strip() if req.api_parameters else None
    clean_dash = req.dashboard_parameters.strip() if req.dashboard_parameters else None
    clean_pub_params = req.publication_parameters.strip() if req.publication_parameters else None

    # Parse initial check date / time if provided
    init_d = date.today()
    if req.initial_next_check_date:
        try:
            init_d = date.fromisoformat(req.initial_next_check_date)
        except Exception:
            init_d = date.today()

    init_t = dtime(10, 30)
    if req.initial_next_check_time:
        try:
            parts = req.initial_next_check_time.split(":")
            init_t = dtime(int(parts[0]), int(parts[1]))
        except Exception:
            init_t = dtime(10, 30)

    norm_pub = normalize_publication_type(req.publication_type) or "AUTO"
    # Strategy resolution
    if "AUTO" in req.access_method:
        resolved_method = "AUTO"
    elif "API" in req.access_method:
        resolved_method = "API"
    elif "BROWSER" in req.access_method or "DASHBOARD" in req.access_method:
        resolved_method = "BROWSER"
    elif "PUBLICATION_LISTING" in req.access_method:
        resolved_method = "PUBLICATION_LISTING"
    else:
        resolved_method = norm_pub if norm_pub in ["HTML", "PDF", "EXCEL", "CSV", "JSON", "DASHBOARD", "PUBLICATION_LISTING", "INTERACTIVE_DASHBOARD"] else "AUTO"

    resolved_target_type = req.target_type
    if norm_pub == "INTERACTIVE_DASHBOARD" and (resolved_target_type is None or resolved_target_type == "PUBLICATION_LISTING"):
        resolved_target_type = "DASHBOARD"

    ok, msg = DashboardService.add_new_table(
        session=db,
        table_number=clean_num,
        table_name=clean_name,
        organization=clean_org,
        source_url=clean_src,
        monitoring_endpoint_url=clean_end,
        publication_target=clean_target,
        publication_section=clean_section,
        publication_variant=clean_variant,
        publication_keywords=clean_keywords,
        publication_exclude_keywords=clean_exclude,
        api_url=clean_api,
        access_method=resolved_method,
        frequency=req.frequency,
        expected_release_month=int(req.expected_release_month or 0),
        expected_release_day=int(req.expected_release_day or 0),
        api_parameters=clean_params,
        dashboard_parameters=clean_dash,
        publication_parameters=clean_pub_params,
        target_type=resolved_target_type,
        init_check_date=init_d,
        init_check_time=init_t,
        preferred_language=req.preferred_language,
        language_handling=req.language_handling,
        publication_type=norm_pub,
    )

    if not ok:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg,
        )

    # If api_url, api_parameters, dashboard_parameters, publication_parameters, or language settings were provided, persist them on table
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == clean_num))
    if tbl:
        if clean_api:
            tbl.api_url = clean_api
        if clean_params:
            tbl.api_parameters = clean_params
        if clean_dash:
            tbl.dashboard_parameters = clean_dash
        if clean_pub_params:
            tbl.publication_parameters = clean_pub_params
        if resolved_target_type:
            tbl.target_type = resolved_target_type
        if req.publication_type:
            tbl.publication_type = PublicationType(req.publication_type)
        if norm_pub == "INTERACTIVE_DASHBOARD":
            tbl.target_type = "DASHBOARD"
        if req.preferred_language:
            tbl.preferred_language = req.preferred_language
        if req.language_handling:
            tbl.language_handling = req.language_handling
        tbl.organization = clean_org
        tbl.website_url = clean_src
        tbl.publication_title = (clean_target or clean_name).strip()
        tbl.publication_keywords = clean_keywords
        db.commit()

    saved_pub_type = normalize_publication_type(tbl.publication_type if tbl else norm_pub) or "AUTO"
    return {
        "success": True,
        "message": msg,
        "table_id": tbl.id if tbl else None,
        "table_number": clean_num,
        "publication_type": saved_pub_type,
        "target_type": tbl.target_type if tbl else resolved_target_type,
        "api_url": (tbl.api_url if tbl else clean_api) or "",
        "api_endpoint": (tbl.api_url if tbl else clean_api) or "",
        "official_api_endpoint": (tbl.api_url if tbl else clean_api) or "",
        "api_base_url": (tbl.api_url if tbl else clean_api) or "",
    }


@router.put("/api/tables/{table_number}", response_model=dict, tags=["Tables"])
def update_table(table_number: str, req: TableUpdateRequest, db: Session = Depends(get_db)) -> dict:
    """Update configuration, endpoints, and publication targeting for an existing table."""
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )

    # 1. Update table_number if modified
    new_num = req.table_number.strip() if req.table_number and req.table_number.strip() else table_number
    if new_num != tbl.table_number:
        existing_dup = db.scalar(select(HBSTable).where(HBSTable.table_number == new_num))
        if existing_dup and existing_dup.id != tbl.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Table identifier '{new_num}' already exists.",
            )
        tbl.table_number = new_num

    clean_name = req.table_name.strip()
    clean_org = req.organization.strip() if req.organization else tbl.organization
    clean_web = (req.website_url or req.source_url or req.monitoring_endpoint_url or tbl.website_url or "").strip()
    clean_pub_name = DashboardService._deduplicate_repeated_title(
        (req.publication_name or req.publication_heading).strip() if (req.publication_name or req.publication_heading) else None
    )
    clean_pub_target = DashboardService._deduplicate_repeated_title(
        (req.publication_target or req.publication_title).strip() if (req.publication_target or req.publication_title) else None
    )
    clean_pub_title = (
        DashboardService._deduplicate_repeated_title(clean_pub_target or clean_pub_name or tbl.publication_title or "") or ""
    ).strip()
    clean_src = req.source_url.strip() if req.source_url is not None else clean_web
    clean_end = req.monitoring_endpoint_url.strip() if req.monitoring_endpoint_url is not None else clean_web
    clean_api = None
    for candidate in (req.api_url, req.api_endpoint, req.official_api_endpoint, req.api_base_url):
        if candidate is not None and str(candidate).strip():
            clean_api = str(candidate).strip()
            break
    clear_api = bool(getattr(req, "clear_api_url", False) or req.api_url == "__CLEAR__")
    clean_params = req.api_parameters.strip() if req.api_parameters is not None else None
    clean_dash = req.dashboard_parameters.strip() if req.dashboard_parameters is not None else None
    clean_pub_params = req.publication_parameters.strip() if req.publication_parameters is not None else None

    norm_pub = normalize_publication_type(req.publication_type) or "AUTO"
    # Strategy resolution
    if "AUTO" in req.access_method:
        resolved_method = "AUTO"
    elif "API" in req.access_method:
        resolved_method = "API"
    elif "BROWSER" in req.access_method or "DASHBOARD" in req.access_method:
        resolved_method = "BROWSER"
    elif "PUBLICATION_LISTING" in req.access_method:
        resolved_method = "PUBLICATION_LISTING"
    else:
        resolved_method = norm_pub if norm_pub in ["HTML", "PDF", "EXCEL", "CSV", "JSON", "DASHBOARD", "PUBLICATION_LISTING", "INTERACTIVE_DASHBOARD"] else "AUTO"

    resolved_target_type = req.target_type
    if norm_pub == "INTERACTIVE_DASHBOARD" and (resolved_target_type is None or resolved_target_type == "PUBLICATION_LISTING"):
        resolved_target_type = "DASHBOARD"

    try:
        ok_tbl = DashboardService.update_table_configuration(
            session=db,
            table_id=tbl.id,
            table_name=clean_name,
            organization=clean_org,
            website_url=clean_web,
            publication_title=clean_pub_title,
            frequency=req.frequency,
            access_method=resolved_method,
            api_url=clean_api,
            expected_release_month=int(req.expected_release_month or 0),
            expected_release_day=int(req.expected_release_day or 0),
            active=req.active,
            publication_type=norm_pub,
            monitoring_endpoint_url=clean_end,
            publication_target=clean_pub_target or clean_pub_title,
            publication_section=req.publication_section.strip() if req.publication_section is not None else None,
            publication_variant=req.publication_variant.strip() if req.publication_variant is not None else None,
            publication_keywords=req.publication_keywords.strip() if req.publication_keywords is not None else None,
            publication_exclude_keywords=req.publication_exclude_keywords.strip() if req.publication_exclude_keywords is not None else None,
            publication_name=clean_pub_name,
            api_parameters=clean_params,
            dashboard_parameters=clean_dash,
            publication_parameters=clean_pub_params,
            target_type=resolved_target_type,
            preferred_language=req.preferred_language,
            language_handling=req.language_handling,
            clear_api_url=clear_api,
        )

        tbl.table_name = clean_name
        tbl.organization = clean_org
        tbl.website_url = clean_web
        tbl.publication_title = clean_pub_title
        if req.publication_keywords is not None:
            tbl.publication_keywords = req.publication_keywords.strip() if req.publication_keywords.strip() else None

        if clear_api:
            tbl.api_url = None
        elif clean_api is not None:
            tbl.api_url = clean_api

        if clean_params is not None:
            tbl.api_parameters = clean_params.strip() if clean_params.strip() else None
        if clean_dash is not None:
            tbl.dashboard_parameters = clean_dash.strip() if clean_dash.strip() else None
        if clean_pub_params is not None:
            tbl.publication_parameters = clean_pub_params.strip() if clean_pub_params.strip() else None
        if resolved_target_type is not None:
            tbl.target_type = resolved_target_type
        if req.publication_type is not None:
            tbl.publication_type = PublicationType(req.publication_type)
        if norm_pub == "INTERACTIVE_DASHBOARD":
            tbl.target_type = "DASHBOARD"
            if not clean_pub_params:
                tbl.publication_parameters = None
        if req.preferred_language is not None:
            tbl.preferred_language = req.preferred_language
        if req.language_handling is not None:
            tbl.language_handling = req.language_handling

        # Update parent source URL / organization only if this Source is not shared with other tables
        if tbl.source_id:
            shared_siblings = db.scalar(
                select(func.count(HBSTable.id)).where(
                    HBSTable.source_id == tbl.source_id,
                    HBSTable.id != tbl.id,
                )
            ) or 0
            if shared_siblings == 0:
                DashboardService.update_source_url(
                    session=db,
                    source_id=tbl.source_id,
                    source_url=clean_web if clean_web else (clean_src if clean_src is not None else tbl.source.source_url),
                    organization=clean_org,
                )

        tbl.updated_at = now_utc()
        db.commit()
        db.refresh(tbl)
    except HTTPException:
        db.rollback()
        raise
    except ValueError as val_err:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err))
    except Exception as upd_exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to update table configuration: {upd_exc}",
        )

    saved_pub_type = normalize_publication_type(tbl.publication_type) or "AUTO"
    return {
        "success": ok_tbl,
        "message": f"Table {tbl.table_number} updated successfully.",
        "table_number": tbl.table_number,
        "publication_type": saved_pub_type,
        "target_type": tbl.target_type,
        "api_url": tbl.api_url or "",
        "api_endpoint": tbl.api_url or "",
        "official_api_endpoint": tbl.api_url or "",
        "api_base_url": tbl.api_url or "",
    }


@router.patch("/api/tables/{table_number}/toggle-active", response_model=dict, tags=["Tables"])
def toggle_table_active(table_number: str, req: ToggleActiveRequest, db: Session = Depends(get_db)) -> dict:
    """Enable or disable monitoring for a table."""
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )

    ok = DashboardService.toggle_table_active(db, tbl.id, req.active)
    return {"success": ok, "table_number": table_number, "active": req.active}


@router.patch("/api/tables/{table_identifier}/toggle-hidden", response_model=dict, tags=["Tables"])
def toggle_table_hidden(table_identifier: str, req: ToggleHiddenRequest, db: Session = Depends(get_db)) -> dict:
    """Hide or unhide a table from the default UI views without altering its monitoring or history."""
    clean_ident = table_identifier.strip()
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == clean_ident))
    if not tbl and clean_ident.isdigit():
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(clean_ident)))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_identifier}' not found",
        )

    ok = DashboardService.toggle_table_hidden(db, tbl.id, req.is_hidden)
    db.commit()
    return {"success": ok, "table_number": tbl.table_number, "id": tbl.id, "is_hidden": req.is_hidden}


@router.delete("/api/tables/{table_identifier}", response_model=dict, tags=["Tables"])
def delete_table(table_identifier: str, db: Session = Depends(get_db)) -> dict:
    """Permanently delete an HBS-IS table and its table-level data.

    Destructive administrative operation:
    - Identifies table by database primary key ID (e.g. 42) or unique table_number (e.g. '042').
    - Safely removes all table-owned dependent records (monitoring history, snapshots, locks, schedules).
    - Preserves shared Source records and other tables intact.
    - Updates scheduler state metrics.
    """
    clean_ident = table_identifier.strip()
    tbl = None

    # 1. Match by primary key integer if numeric and non-zero-prefixed
    if clean_ident.isdigit() and not (clean_ident.startswith("0") and len(clean_ident) > 1):
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(clean_ident)))

    # 2. Match by unique table_number string (e.g. '001', '016', '142')
    if not tbl:
        tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == clean_ident))

    # 3. Fallback: match by integer ID even if zero-prefixed
    if not tbl and clean_ident.isdigit():
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(clean_ident)))

    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_identifier}' not found",
        )

    t_num = tbl.table_number
    t_id = tbl.id

    try:
        ok = DashboardService.delete_table_permanently(db, t_id)
        if not ok:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Table '{table_identifier}' not found",
            )
        return {
            "success": True,
            "message": f"Table {t_num} deleted successfully",
            "table_number": t_num,
            "table_id": t_id,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Error deleting table %s: %s", table_identifier, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Unable to delete Table {t_num}. Please try again.",
        )


@router.get("/api/tables/{table_number}/monitoring-state", response_model=MonitoringStateResponse, tags=["Monitoring State"])
def get_table_monitoring_state(table_number: str, db: Session = Depends(get_db)) -> dict:
    """Get minimal current monitoring state: Table Number | Current SHA-256."""
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )

    m_state = db.scalar(
        select(MonitoringState).where(
            (MonitoringState.table_id == tbl.id) | (MonitoringState.table_number == table_number)
        )
    )

    current_hash = (
        tbl.current_hash.strip().lower()
        if tbl.current_hash and is_valid_sha256(tbl.current_hash)
        else (
            m_state.current_sha256.strip().lower()
            if m_state and m_state.current_sha256 and is_valid_sha256(m_state.current_sha256)
            else None
        )
    )
    return {
        "table_number": table_number,
        "current_sha256": current_hash,
        "current_hash": current_hash,
    }




@router.get("/api/tables/{table_number}/history", response_model=List[dict], tags=["Tables"])
def get_table_history(table_number: str, limit: int = Query(20, ge=1, le=100), db: Session = Depends(get_db)) -> List[dict]:
    """Get recent monitoring history runs for a specific table."""
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )
    return DashboardService.get_table_history(db, table_id=tbl.id, limit=limit)


@router.get("/api/tables/{table_number}/publications", response_model=dict, tags=["Tables"])
def get_table_publications(
    table_number: str,
    date_filter: str = Query("all", pattern="^(all|1y|3y|5y|custom)$"),
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    db: Session = Depends(get_db),
) -> dict:
    """Get accepted publications and rejected candidate diagnostic trace for a specific table."""
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )

    custom_start_dt = None
    custom_end_dt = None
    if date_filter == "custom":
        if start_date:
            try:
                custom_start_dt = datetime.combine(date.fromisoformat(start_date), dtime.min, tzinfo=timezone.utc)
            except Exception:
                pass
        if end_date:
            try:
                custom_end_dt = datetime.combine(date.fromisoformat(end_date), dtime.max, tzinfo=timezone.utc)
            except Exception:
                pass

    return DashboardService.get_table_publication_history(
        session=db,
        table_id=tbl.id,
        date_filter=date_filter,
        custom_start=custom_start_dt,
        custom_end=custom_end_dt,
    )


@router.get("/api/tables/{table_identifier}/changes", response_model=List[WorkbookChangeItem], tags=["Tables"])
def get_table_workbook_changes(
    table_identifier: str,
    limit: int = Query(200, ge=1, le=1000),
    db: Session = Depends(get_db),
) -> List[WorkbookChangeItem]:
    """Retrieve granular workbook and cell-level changes detected for a table."""
    from database.models import WorkbookChangeRecord

    clean_id = table_identifier.strip()
    tbl = None
    if clean_id.isdigit():
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(clean_id)))
    if not tbl:
        tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == clean_id))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_identifier}' not found",
        )

    records = db.scalars(
        select(WorkbookChangeRecord)
        .where(WorkbookChangeRecord.hbs_table_id == tbl.id)
        .order_by(WorkbookChangeRecord.detected_at.desc(), WorkbookChangeRecord.id.desc())
        .limit(limit)
    ).all()

    return [
        WorkbookChangeItem(
            id=r.id,
            hbs_table_id=r.hbs_table_id,
            table_id=r.hbs_table_id,
            from_artifact_id=r.from_artifact_id,
            to_artifact_id=r.to_artifact_id,
            change_type=r.change_type,
            worksheet_name=r.worksheet_name,
            cell_reference=r.cell_reference,
            row_context=r.row_context,
            column_context=r.column_context,
            old_value=r.old_value,
            new_value=r.new_value,
            summary=r.summary,
            detected_at=r.detected_at.isoformat() if r.detected_at else None,
            created_at=r.created_at.isoformat() if r.created_at else None,
        )
        for r in records
    ]


@router.get("/api/tables/{table_identifier}/artifacts", response_model=List[ArtifactVersionItem], tags=["Tables"])
def get_table_artifact_versions(
    table_identifier: str,
    db: Session = Depends(get_db),
) -> List[ArtifactVersionItem]:
    """Retrieve downloaded publication artifact version history for a table."""
    from database.models import PublicationArtifactVersion

    clean_id = table_identifier.strip()
    tbl = None
    if clean_id.isdigit():
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(clean_id)))
    if not tbl:
        tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == clean_id))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_identifier}' not found",
        )

    versions = db.scalars(
        select(PublicationArtifactVersion)
        .where(PublicationArtifactVersion.hbs_table_id == tbl.id)
        .order_by(PublicationArtifactVersion.version_number.desc())
    ).all()

    return [
        ArtifactVersionItem(
            id=v.id,
            hbs_table_id=v.hbs_table_id,
            table_id=v.hbs_table_id,
            version_number=v.version_number,
            sha256=v.sha256,
            file_size=v.file_size,
            document_url=v.document_url,
            content_type=v.content_type,
            storage_path=v.storage_path,
            reporting_period=v.reporting_period,
            source_published_at=v.source_published_at.isoformat() if v.source_published_at else None,
            source_last_updated_at=v.source_last_updated_at.isoformat() if v.source_last_updated_at else None,
            detected_at=v.detected_at.isoformat() if v.detected_at else None,
            change_summary=v.change_summary,
            change_type=v.change_type,
            is_current=v.is_current,
            created_at=v.created_at.isoformat() if v.created_at else None,
        )
        for v in versions
    ]


@router.get("/api/tables/{table_identifier}/artifact-summary", response_model=ArtifactChangeSummaryResponse, tags=["Tables"])
def get_table_artifact_summary(
    table_identifier: str,
    db: Session = Depends(get_db),
) -> ArtifactChangeSummaryResponse:
    """Retrieve consolidated artifact-level change history and baseline summary for a table."""
    from database.models import (
        HBSTable,
        PublicationSnapshot,
        PublicationArtifactVersion,
        MonitoringHistory,
        WorkbookChangeRecord,
    )
    from urllib.parse import urlparse

    clean_id = table_identifier.strip()
    tbl = None
    if clean_id.isdigit():
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(clean_id)))
    if not tbl:
        tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == clean_id))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_identifier}' not found",
        )

    # 1. Baseline artifact
    snap = db.scalar(
        select(PublicationSnapshot)
        .where(PublicationSnapshot.hbs_table_id == tbl.id, PublicationSnapshot.is_current.is_(True))
    )

    baseline_hash = tbl.last_hash or (tbl.monitoring_state.current_sha256 if tbl.monitoring_state else None)
    if snap:
        doc_url = snap.document_url or ""
        fname = os.path.basename(urlparse(doc_url).path) if doc_url else f"table_{tbl.table_number}_baseline"
        if not fname or fname in ("/", "."):
            fname = f"table_{tbl.table_number}_baseline.{snap.document_type.lower() if snap.document_type else 'bin'}"

        art_curr = db.scalar(
            select(PublicationArtifactVersion)
            .where(PublicationArtifactVersion.hbs_table_id == tbl.id, PublicationArtifactVersion.is_current.is_(True))
        )
        dl_avail = bool(art_curr and art_curr.storage_path and os.path.exists(art_curr.storage_path))

        current_baseline = BaselineArtifactDTO(
            publication_title=snap.publication_label or tbl.publication_name or tbl.table_name,
            file_name=fname,
            file_format=snap.document_type or "AUTO",
            reporting_period=snap.publication_period or tbl.reporting_period,
            source_upload_date=snap.source_last_updated_at.isoformat() if snap.source_last_updated_at else (snap.uploaded_date or (tbl.source_last_updated_at.isoformat() if tbl.source_last_updated_at else None)),
            first_detected_at=(snap.first_detected_at or tbl.first_detected_at).isoformat() if (snap.first_detected_at or tbl.first_detected_at) else None,
            last_downloaded_at=(tbl.last_successful_download_at or snap.discovered_at).isoformat() if (tbl.last_successful_download_at or snap.discovered_at) else None,
            sha256=snap.sha256,
            baseline_status="ACTIVE_BASELINE",
            document_url=snap.document_url,
            download_available=dl_avail,
        )
    elif baseline_hash:
        doc_url = tbl.monitoring_endpoint_url or (tbl.source.source_url if tbl.source else "")
        fname = os.path.basename(urlparse(doc_url).path) if doc_url else f"table_{tbl.table_number}_baseline"
        if not fname or fname in ("/", "."):
            fname = f"table_{tbl.table_number}_baseline.bin"

        art_curr = db.scalar(
            select(PublicationArtifactVersion)
            .where(PublicationArtifactVersion.hbs_table_id == tbl.id, PublicationArtifactVersion.is_current.is_(True))
        )
        dl_avail = bool(art_curr and art_curr.storage_path and os.path.exists(art_curr.storage_path))

        current_baseline = BaselineArtifactDTO(
            publication_title=tbl.publication_name or tbl.table_name,
            file_name=fname,
            file_format=tbl.publication_type.value if (tbl.publication_type and hasattr(tbl.publication_type, "value")) else str(tbl.publication_type or "AUTO"),
            reporting_period=tbl.reporting_period,
            source_upload_date=tbl.source_last_updated_at.isoformat() if tbl.source_last_updated_at else None,
            first_detected_at=tbl.first_detected_at.isoformat() if tbl.first_detected_at else None,
            last_downloaded_at=tbl.last_successful_download_at.isoformat() if tbl.last_successful_download_at else None,
            sha256=baseline_hash,
            baseline_status="ACTIVE_BASELINE",
            document_url=doc_url,
            download_available=dl_avail,
        )
    else:
        current_baseline = BaselineArtifactDTO(
            publication_title=tbl.publication_name or tbl.table_name,
            file_name="No baseline artifact",
            file_format="AUTO",
            reporting_period=tbl.reporting_period,
            source_upload_date=None,
            first_detected_at=None,
            last_downloaded_at=None,
            sha256="—",
            baseline_status="NO_BASELINE_ESTABLISHED",
            document_url=tbl.monitoring_endpoint_url,
            download_available=False,
        )

    # 2. Latest comparison result
    hist = db.scalar(
        select(MonitoringHistory)
        .where(MonitoringHistory.hbs_table_id == tbl.id)
        .order_by(MonitoringHistory.detected_at.desc(), MonitoringHistory.id.desc())
    )

    if hist:
        status_raw = hist.status.value if hasattr(hist.status, "value") else str(hist.status)
        if status_raw in ("NO_NEW_DATA", "NO_CHANGE"):
            comp_res = "NO_NEW_ARTIFACT"
        elif status_raw == "NEW_PUBLICATION":
            comp_res = "NEW_ARTIFACT_DETECTED"
        elif status_raw in ("CONTENT_CHANGED", "UPDATED"):
            comp_res = "ARTIFACT_CONTENT_CHANGED"
        elif status_raw == "DOWNLOAD_FAILED":
            comp_res = "DOWNLOAD_FAILED"
        elif status_raw in ("METADATA_VALIDATION_FAILED", "INVALID_ARTIFACT", "DISCOVERY_FAILED", "SECTION_NOT_FOUND"):
            comp_res = "VALIDATION_FAILED"
        else:
            comp_res = status_raw

        is_diff = comp_res in ("NEW_ARTIFACT_DETECTED", "ARTIFACT_CONTENT_CHANGED") or (
            bool(hist.hash_value and current_baseline.sha256 != "—" and hist.hash_value != current_baseline.sha256)
        )
        is_new_art = comp_res in ("NEW_ARTIFACT_DETECTED", "ARTIFACT_CONTENT_CHANGED")

        old_fn = current_baseline.file_name
        new_fn = hist.latest_file_name or (os.path.basename(urlparse(hist.latest_publication_url).path) if hist.latest_publication_url else old_fn)
        old_h = current_baseline.sha256
        new_h = hist.hash_value or old_h

        latest_comp = LatestComparisonDTO(
            comparison_result=comp_res,
            last_compared_at=(hist.detected_at or hist.created_at).isoformat() if (hist.detected_at or hist.created_at) else None,
            new_artifact_discovered=is_new_art,
            is_different_from_baseline=is_diff,
            old_file_name=old_fn if is_diff else None,
            new_file_name=new_fn if is_diff else None,
            old_sha256=old_h if is_diff else None,
            new_sha256=new_h if is_diff else None,
            summary=hist.remarks or ("Artifact unchanged since previous baseline." if not is_diff else "Artifact content changed from previous baseline."),
        )
    else:
        latest_comp = LatestComparisonDTO(
            comparison_result="NO_CHECKS_RECORDED",
            last_compared_at=None,
            new_artifact_discovered=False,
            is_different_from_baseline=False,
            summary="No monitoring runs recorded yet for this table.",
        )

    # 3. Previous artifact versions
    versions = db.scalars(
        select(PublicationArtifactVersion)
        .where(PublicationArtifactVersion.hbs_table_id == tbl.id)
        .order_by(PublicationArtifactVersion.version_number.desc())
    ).all()

    prev_versions = [
        ArtifactVersionDTO(
            id=v.id,
            version_id=f"v{v.version_number}",
            version_number=v.version_number,
            file_name=os.path.basename(v.storage_path or v.document_url or f"artifact_v{v.version_number}"),
            sha256=v.sha256,
            detected_at=v.detected_at.isoformat() if v.detected_at else None,
            acquisition_method=v.change_summary or "AUTOMATED",
            validation_result="VALID" if v.sha256 else "FAILED",
            is_current=v.is_current,
            reporting_period=v.reporting_period,
            file_size=v.file_size,
            change_type=v.change_type,
            change_summary=v.change_summary,
            document_url=v.document_url,
            download_available=bool(v.storage_path and os.path.exists(v.storage_path)),
        )
        for v in versions
    ]

    # 4. Granular workbook changes count
    chg_count = db.scalar(
        select(func.count(WorkbookChangeRecord.id))
        .where(WorkbookChangeRecord.hbs_table_id == tbl.id)
    ) or 0

    return ArtifactChangeSummaryResponse(
        table_number=tbl.table_number,
        table_name=tbl.table_name,
        organization=tbl.source.organization if tbl.source else "",
        current_baseline=current_baseline,
        latest_comparison=latest_comp,
        previous_versions=prev_versions,
        granular_changes_count=chg_count,
    )


@router.get("/api/tables/{table_identifier}/artifacts/{version_number}/download", tags=["Tables"])
def download_table_artifact(
    table_identifier: str,
    version_number: str,
    db: Session = Depends(get_db),
):
    """Download stored artifact file for an authorized user."""
    from database.models import HBSTable, PublicationArtifactVersion
    clean_id = table_identifier.strip()
    tbl = None
    if clean_id.isdigit():
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(clean_id)))
    if not tbl:
        tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == clean_id))
    if not tbl:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Table not found")

    v_clean = version_number.lower().lstrip("v").strip()
    art = None
    if v_clean.isdigit():
        art = db.scalar(
            select(PublicationArtifactVersion)
            .where(PublicationArtifactVersion.hbs_table_id == tbl.id, PublicationArtifactVersion.version_number == int(v_clean))
        )
    if not art:
        art = db.scalar(
            select(PublicationArtifactVersion)
            .where(PublicationArtifactVersion.hbs_table_id == tbl.id, PublicationArtifactVersion.sha256.startswith(version_number))
        )
    if not art or not art.storage_path or not os.path.exists(art.storage_path):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Stored artifact file not available on server disk")

    filename = os.path.basename(art.storage_path)
    return FileResponse(art.storage_path, filename=filename)


@router.get("/api/tables/{table_number}/notifications", response_model=List[dict], tags=["Tables"])
def get_table_notifications(table_number: str, limit: int = Query(10, ge=1, le=100), db: Session = Depends(get_db)) -> List[dict]:
    """Get outbound notifications sent for a specific table."""
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )
    return DashboardService.get_table_notifications(db, table_id=tbl.id, limit=limit)


@router.post("/api/tables/verify-api", response_model=VerifyApiResponse, tags=["Tables"])
@router.post("/api/verify-api", response_model=VerifyApiResponse, tags=["Tables"])
def verify_api_endpoint(req: VerifyApiRequest) -> dict:
    """Perform dry-run test of an official API endpoint without modifying database state."""
    if not req.api_url or not req.api_url.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Official API Endpoint URL is required for verification",
        )

    try:
        validated_url = validate_official_api_url(req.api_url)
    except ValueError as val_err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(val_err),
        )

    if (req.target_type and req.target_type.upper() == "PUBLICATION_LISTING") or (req.publication_parameters and req.publication_parameters.strip()):
        return DashboardService.verify_target(
            target_url=validated_url,
            target_type=req.target_type or "PUBLICATION_LISTING",
            publication_parameters=req.publication_parameters,
            publication_target=req.publication_target,
            publication_section=req.publication_section,
            publication_variant=req.publication_variant,
            publication_keywords=req.publication_keywords,
            publication_exclude_keywords=req.publication_exclude_keywords,
            table_name=req.table_name,
            organization=req.organization,
            api_parameters=req.api_parameters.strip() if req.api_parameters else None,
        )

    res = DashboardService.verify_official_api(
        api_url=validated_url,
        publication_target=req.publication_target,
        publication_section=req.publication_section,
        publication_variant=req.publication_variant,
        publication_keywords=req.publication_keywords,
        publication_exclude_keywords=req.publication_exclude_keywords,
        table_name=req.table_name,
        organization=req.organization,
        api_parameters=req.api_parameters.strip() if req.api_parameters else None,
    )
    return res


@router.post("/api/tables/verify-target", response_model=VerifyTargetResponse, tags=["Tables"])
@router.post("/api/verify-target", response_model=VerifyTargetResponse, tags=["Tables"])
def verify_target_endpoint(req: VerifyTargetRequest) -> dict:
    """Perform target-aware dry-run test (PUBLICATION_LISTING, API, DASHBOARD, DOCUMENT) without modifying database state."""
    target_url = req.target_url or ""
    if not target_url.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target URL is required for verification",
        )

    try:
        validated_url = validate_official_api_url(target_url)
    except ValueError as val_err:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(val_err),
        )

    res = DashboardService.verify_target(
        target_url=validated_url,
        target_type=req.target_type or "AUTO",
        publication_parameters=req.publication_parameters,
        publication_target=req.publication_target,
        publication_section=req.publication_section,
        publication_variant=req.publication_variant,
        publication_keywords=req.publication_keywords,
        publication_exclude_keywords=req.publication_exclude_keywords,
        table_name=req.table_name,
        table_number=req.table_number,
        organization=req.organization,
        api_parameters=req.api_parameters,
        dashboard_parameters=req.dashboard_parameters,
        preferred_language=req.preferred_language,
        language_handling=req.language_handling,
    )
    return res


def _resolve_source_and_targets_for_copy(
    req: Any,
    db: Session,
) -> tuple:
    """Validate and resolve source HBSTable and target HBSTable IDs for copy configuration."""
    # 1. Resolve source table
    if req.source_table_id:
        src_tbl = db.scalar(select(HBSTable).where(HBSTable.id == req.source_table_id))
        if not src_tbl:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Source table with ID {req.source_table_id} not found",
            )
    elif req.source_table_number:
        src_tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == req.source_table_number))
        if not src_tbl:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Source table '{req.source_table_number}' not found",
            )
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Source table ID or table number must be specified",
        )

    # 2. Resolve target tables
    has_ids = bool(req.target_table_ids)
    has_numbers = bool(req.target_table_numbers)

    if not has_ids and not has_numbers:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Target table list cannot be empty",
        )

    if has_ids:
        raw_ids = [tid for tid in req.target_table_ids if tid is not None]
        if not raw_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Target table list cannot be empty",
            )
        if len(raw_ids) == 1 and raw_ids[0] == src_tbl.id:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Source table cannot be copied onto itself",
            )
        unique_ids = list(dict.fromkeys(raw_ids))
        records = db.scalars(select(HBSTable).where(HBSTable.id.in_(unique_ids))).all()
        found_ids = {t.id for t in records}
        missing_ids = [tid for tid in unique_ids if tid not in found_ids]
        if missing_ids:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Target table(s) with ID(s) {missing_ids} not found",
            )
        target_ids = [t.id for t in records if t.id != src_tbl.id]
    else:
        raw_nums = [n for n in req.target_table_numbers if n is not None and str(n).strip()]
        if not raw_nums:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Target table list cannot be empty",
            )
        if len(raw_nums) == 1 and raw_nums[0] == src_tbl.table_number:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Source table cannot be copied onto itself",
            )
        unique_nums = list(dict.fromkeys(raw_nums))
        records = db.scalars(select(HBSTable).where(HBSTable.table_number.in_(unique_nums))).all()
        found_nums = {t.table_number for t in records}
        missing_nums = [n for n in unique_nums if n not in found_nums]
        if missing_nums:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Target table(s) '{missing_nums}' not found",
            )
        target_ids = [t.id for t in records if t.id != src_tbl.id]

    if not target_ids:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Source table cannot be copied onto itself",
        )

    # 3. Determine effective safe fields
    if req.fields:
        fields_to_copy = [
            f for f in req.fields
            if f in DashboardService.SAFE_COPY_FIELD_KEYS and f not in DashboardService.PROTECTED_FIELDS
        ]
    else:
        fields_to_copy = list(DashboardService.SAFE_COPY_FIELD_KEYS)

    return src_tbl, target_ids, fields_to_copy


@router.post("/api/tables/copy-configuration/preview", response_model=dict, tags=["Tables"])
def preview_copy_configuration(req: CopyConfigPreviewRequest, db: Session = Depends(get_db)) -> dict:
    """Preview configuration differences before copying from a source table to target tables."""
    src_tbl, target_ids, fields_to_copy = _resolve_source_and_targets_for_copy(req, db)
    preview = DashboardService.preview_copy_table_configuration(
        session=db,
        source_table_id=src_tbl.id,
        target_table_ids=target_ids,
        fields_to_copy=fields_to_copy,
    )
    return preview


@router.post("/api/tables/copy-configuration/apply", response_model=dict, tags=["Tables"])
def apply_copy_configuration(req: CopyConfigApplyRequest, db: Session = Depends(get_db)) -> dict:
    """Apply safe table-level configuration copy from source table to target tables with atomic persistence."""
    src_tbl, target_ids, fields_to_copy = _resolve_source_and_targets_for_copy(req, db)
    try:
        res = DashboardService.copy_table_configuration(
            session=db,
            source_table_id=src_tbl.id,
            target_table_ids=target_ids,
            fields_to_copy=fields_to_copy,
        )
        db.commit()
    except ValueError as val_err:
        db.rollback()
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(val_err))
    except Exception as exc:
        db.rollback()
        logger.exception("Failed to apply configuration copy from table %s: %s", src_tbl.table_number, exc)
        if isinstance(exc, HTTPException):
            raise exc
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to copy configuration: {str(exc)}",
        )
    return res


@router.post("/api/hbs-tables/{source_table_id}/copy-configuration", response_model=dict, tags=["Tables"])
def copy_hbs_table_configuration(
    source_table_id: int,
    req: CopyConfigApplyRequest,
    db: Session = Depends(get_db),
) -> dict:
    """Conceptual endpoint: apply copy configuration using path source_table_id."""
    req.source_table_id = source_table_id
    return apply_copy_configuration(req, db)


@router.get("/api/tables/{table_number}/copy-configuration", response_model=CopyConfigurationResponse, tags=["Tables"])
def get_table_copy_configuration(table_number: str, db: Session = Depends(get_db)) -> dict:
    """Get clean reusable configuration dictionary for copying into another table without modifying database."""
    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )

    s = tbl.source
    method_val = (
        tbl.access_method.value if tbl.access_method and hasattr(tbl.access_method, "value")
        else str(tbl.access_method or (s.access_method.value if s and hasattr(s.access_method, "value") else str(s.access_method if s else "AUTO")))
    )
    pub_type_val = (
        normalize_publication_type(tbl.publication_type)
        or (normalize_publication_type(s.publication_type) if s else None)
        or "AUTO"
    )
    freq_val = (
        tbl.frequency.value if tbl.frequency and hasattr(tbl.frequency, "value")
        else str(tbl.frequency or (s.frequency.value if s and hasattr(s.frequency, "value") else str(s.frequency if s else "DAILY")))
    )

    return {
        "source_table_number": tbl.table_number,
        "source_table_name": tbl.table_name,
        "organization": tbl.organization or (s.organization if s else ""),
        "source_url": tbl.website_url or (s.source_url if s else ""),
        "website_url": tbl.website_url or (s.source_url if s else ""),
        "monitoring_endpoint_url": tbl.monitoring_endpoint_url or tbl.website_url or (s.source_url if s else ""),
        "access_method": method_val,
        "api_url": tbl.api_url or "",
        "api_parameters": tbl.api_parameters or "",
        "dashboard_parameters": tbl.dashboard_parameters or "",
        "publication_title": tbl.publication_title or tbl.publication_target or tbl.publication_name or "",
        "publication_heading": tbl.publication_name or "",
        "publication_name": tbl.publication_name or "",
        "publication_section": tbl.publication_section or "",
        "publication_target": tbl.publication_target or tbl.publication_title or "",
        "publication_variant": tbl.publication_variant or "",
        "publication_keywords": tbl.publication_keywords or "",
        "publication_exclude_keywords": tbl.publication_exclude_keywords or "",
        "publication_type": pub_type_val,
        "frequency": freq_val,
        "active": tbl.active,
    }


@router.get("/api/tables/{table_ref}/open-source", tags=["Tables"])
def resolve_table_open_source(table_ref: str, resolve: bool = False, db: Session = Depends(get_db)) -> dict:
    """Resolve the authoritative Open Source URL shared with the monitoring pipeline."""
    from services.source_destination_service import SourceDestinationResolver, resolve_authoritative_source_url

    tbl = db.scalar(select(HBSTable).where(HBSTable.table_number == table_ref))
    if not tbl and str(table_ref).isdigit():
        tbl = db.scalar(select(HBSTable).where(HBSTable.id == int(table_ref)))
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_ref}' not found.",
        )
    source = tbl.source
    authoritative_url = resolve_authoritative_source_url(tbl, source)
    payload: dict = {
        "table_id": tbl.id,
        "table_number": tbl.table_number,
        "table_name": tbl.table_name,
        "configured_url": authoritative_url,
        "website_url": tbl.website_url or "",
        "monitoring_endpoint_url": tbl.monitoring_endpoint_url or "",
        "publication_title": tbl.publication_target or tbl.publication_title or tbl.publication_name or "",
    }
    if resolve and authoritative_url:
        resolver = SourceDestinationResolver(resolve_dns=True)
        res = resolver.resolve(
            authoritative_url,
            publication_title=payload["publication_title"] or None,
            table_name=tbl.table_name,
            organization=tbl.organization or (source.organization if source else None),
            allow_browser_fallback=False,
        )
        payload["resolution"] = res.to_dict(include_bytes=False)
    return payload


