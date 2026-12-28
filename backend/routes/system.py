"""Health, settings, dashboard metrics, sources, scheduler, and notification routes."""

from __future__ import annotations

import logging
import os
from datetime import date, datetime, time as dtime, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import desc, func, select, text
from sqlalchemy.orm import Session

from backend.dependencies import get_allowed_origins, get_db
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


# ─── Health & Settings ──────────────────────────────────────────────────────


@router.get("/api/health", response_model=HealthResponse, tags=["Health"])
def health_check(db: Session = Depends(get_db)) -> dict:
    """Check application health and PostgreSQL database connectivity."""
    try:
        db.execute(text("SELECT 1"))
        db_status = "connected"
    except Exception as exc:
        logger.error("Health check database error: %s", exc)
        db_status = f"error: {exc}"

    engine = get_engine()
    dialect_name = engine.dialect.name

    total_tables = db.scalar(select(func.count(HBSTable.id))) or 0
    active_tables = db.scalar(select(func.count(HBSTable.id)).where(HBSTable.active.is_(True))) or 0

    configured_15 = db.scalar(
        select(func.count(HBSTable.id)).where(
            HBSTable.table_number.in_([f"{i:03d}" for i in range(1, 16)])
        )
    ) or 0

    return {
        "status": "healthy" if db_status == "connected" else "degraded",
        "database": db_status,
        "database_type": dialect_name,
        "database_url_masked": getattr(settings, "database_url_masked", "postgresql://***@localhost:5432/rbi_monitor"),
        "tables_total": total_tables,
        "active_tables": active_tables,
        "configured_15_tables": configured_15,
        "timestamp": now_utc(),
    }


@router.get("/api/settings", response_model=SettingsResponse, tags=["Settings"])
def get_settings_summary() -> dict:
    """Get sanitized non-secret environment configuration."""
    smtp_user = getattr(settings, "smtp_username", "") or ""
    masked_user = (
        smtp_user[:3] + "***" + smtp_user[smtp_user.find("@"):]
        if "@" in smtp_user and len(smtp_user) > 5
        else ("configured" if smtp_user else "not configured")
    )
    return {
        "app_name": settings.app_name,
        "app_version": settings.app_version,
        "database_type": get_engine().dialect.name,
        "database_url_masked": getattr(settings, "database_url_masked", "postgresql://***@localhost:5432/rbi_monitor"),
        "monitoring_window": "24/7 On-Demand (No Restrictions)",
        "check_interval_minutes": settings.check_interval_minutes,
        "scheduler_timezone": settings.scheduler_timezone,
        "smtp_host": settings.smtp_server,
        "smtp_port": settings.smtp_port,
        "smtp_user_masked": masked_user,
        "notification_recipient": getattr(settings, "notification_recipient", "") or getattr(settings, "email_address", "") or "Not configured",
        "log_level": settings.log_level,
        "cors_allowed_origins": get_allowed_origins(),
    }


# ─── Dashboard Endpoints ────────────────────────────────────────────────────


@router.get("/api/dashboard/stats", response_model=DashboardStatsResponse, tags=["Dashboard"])
def get_dashboard_stats(db: Session = Depends(get_db)) -> dict:
    """Aggregate statistics for the dashboard overview."""
    stats = DashboardService.get_overview_statistics(db)
    all_tables = DashboardService.get_all_tables(db)

    # Compute status distribution
    distribution: Dict[str, int] = {}
    for t in all_tables:
        st_val = t.get("status", "UNKNOWN")
        distribution[st_val] = distribution.get(st_val, 0) + 1

    return {
        "total_tables": stats.get("total_tables", 0),
        "active_tables": stats.get("active_tables", 0),
        "inactive_tables": stats.get("total_tables", 0) - stats.get("active_tables", 0),
        "checked_today": stats.get("checked_today", 0),
        "pending_today": stats.get("due_tables", 0),
        "updated_today": stats.get("updated_today", stats.get("updated_tables", 0)),
        "no_new_data_today": stats.get("no_new_data_today", stats.get("no_new_data_tables", 0)),
        "unavailable_today": stats.get("unavailable_today", stats.get("unavailable_tables", 0)),
        "errors_today": stats.get("errors_today", stats.get("error_tables", 0)),
        "emails_sent_today": stats.get("emails_sent_today", stats.get("emails_sent", 0)),
        "emails_failed_today": stats.get("emails_failed_today", stats.get("emails_failed", 0)),
        "last_monitoring_run": stats.get("last_monitoring_run", "Never"),
        "due_tables": stats.get("due_tables", 0),
        "status_distribution": distribution,
    }


@router.get("/api/dashboard/trend", response_model=List[TrendItem], tags=["Dashboard"])
def get_dashboard_trend(db: Session = Depends(get_db)) -> List[dict]:
    """Get 7-day monitoring activity trend."""
    df_trend = DashboardService.get_7day_activity_trend(db)
    if df_trend.empty:
        return []
    return df_trend.to_dict(orient="records")


@router.get("/api/dashboard/org-stats", response_model=List[OrgStatItem], tags=["Dashboard"])
def get_dashboard_org_stats(db: Session = Depends(get_db)) -> List[dict]:
    """Get count of tables grouped by parent organization."""
    all_tables = DashboardService.get_all_tables(db)
    counts: Dict[str, int] = {}
    for t in all_tables:
        org = t.get("organization") or "Unknown"
        counts[org] = counts.get(org, 0) + 1

    sorted_orgs = sorted(counts.items(), key=lambda x: x[1], reverse=True)
    return [{"organization": k, "count": v} for k, v in sorted_orgs]




# ─── Sources Endpoints ──────────────────────────────────────────────────────


@router.get("/api/sources", response_model=SourcesPageResponse, tags=["Sources"])
def list_sources(db: Session = Depends(get_db)) -> dict:
    """List all official government data sources with health metrics."""
    sources_records = db.scalars(select(Source).order_by(Source.source_name.asc())).all()
    all_tables = DashboardService.get_all_tables(db)

    tables_per_source: Dict[int, List[str]] = {}
    for t in all_tables:
        tables_per_source.setdefault(t["source_id"], []).append(t["table_number"])

    sources_data = []
    healthy_cnt = 0
    degraded_cnt = 0
    unav_cnt = 0
    api_ver_cnt = 0
    scrap_cnt = 0

    for s in sources_records:
        linked = tables_per_source.get(s.id, [])
        method_str = s.access_method.value if hasattr(s.access_method, "value") else str(s.access_method)
        api_stat_str = s.api_status.value if hasattr(s.api_status, "value") else str(s.api_status)
        freq_str = s.frequency.value if hasattr(s.frequency, "value") else str(s.frequency)

        if s.failure_count == 0:
            healthy_cnt += 1
        elif s.failure_count < 3:
            degraded_cnt += 1
        else:
            unav_cnt += 1

        if api_stat_str == "VERIFIED":
            api_ver_cnt += 1
        if method_str != "API":
            scrap_cnt += 1

        sources_data.append({
            "source_id": s.id,
            "source_name": s.source_name,
            "organization": s.organization,
            "publication_name": s.publication_name,
            "access_method": method_str,
            "frequency": freq_str,
            "active": s.active,
            "source_url": s.source_url,
            "api_url": s.api_url or "",
            "api_status": api_stat_str,
            "failure_count": s.failure_count,
            "last_successful_check": format_short_dt(s.last_successful_check),
            "last_failed_check": format_short_dt(s.last_failed_check),
            "table_count": len(linked),
            "table_numbers": ", ".join(sorted(linked)),
        })

    return {
        "sources": sources_data,
        "healthy_count": healthy_cnt,
        "degraded_count": degraded_cnt,
        "unavailable_count": unav_cnt,
        "api_verified_count": api_ver_cnt,
        "scraper_count": scrap_cnt,
    }




# ─── Scheduler Endpoints ────────────────────────────────────────────────────


@router.get("/api/scheduler/status", response_model=SchedulerInfoResponse, tags=["Scheduler"])
def get_scheduler_status(db: Session = Depends(get_db)) -> dict:
    """Get real-time scheduler state and observability diagnostics."""
    sched_info = DashboardService.get_scheduler_info(db)
    return {
        "scheduler_status": sched_info.get("scheduler_status", "ON_DEMAND"),
        "is_live_run": sched_info.get("is_live_run", False),
        "current_run_status": sched_info.get("current_run_status", "IDLE"),
        "monitoring_window": sched_info.get("monitoring_window", "24/7 On-Demand (No Restrictions)"),
        "last_run_time": sched_info.get("last_run_time") or sched_info.get("last_run_completed_at"),
        "next_run_at": sched_info.get("next_run_at"),
        "current_table_number": sched_info.get("current_table_number"),
        "current_table_name": sched_info.get("current_table_name"),
        "current_source": sched_info.get("current_source"),
        "current_endpoint": sched_info.get("current_endpoint"),
        "tables_total": sched_info.get("tables_total", 0),
        "tables_checked": sched_info.get("tables_checked", 0),
        "tables_due": sched_info.get("tables_due", 0),
        "tables_scheduled_today": sched_info.get("tables_scheduled_today", 0),
        "tables_pending": sched_info.get("tables_pending", 0),
        "tables_updated": sched_info.get("tables_updated", 0),
        "tables_no_new_data": sched_info.get("tables_no_new_data", 0),
        "tables_unavailable": sched_info.get("tables_unavailable", 0),
        "tables_failed": sched_info.get("tables_failed", 0),
        "schedule_mode": sched_info.get("schedule_mode", "ON_DEMAND"),
        "jitter": sched_info.get("jitter", "None"),
        "min_source_interval": sched_info.get("min_source_interval", "30 seconds"),
        "max_concurrency": sched_info.get("max_concurrency", 5),
        "max_concurrent_requests_per_source": sched_info.get("max_concurrent_requests_per_source", 1),
        "last_table_checked_str": sched_info.get("last_table_checked_str"),
        "next_table_str": sched_info.get("next_table_str"),
        "last_run_tables_checked": sched_info.get("last_run_tables_checked", 0),
        "last_run_tables_updated": sched_info.get("last_run_tables_updated", 0),
        "last_run_tables_no_new_data": sched_info.get("last_run_tables_no_new_data", 0),
        "last_run_tables_unavailable": sched_info.get("last_run_tables_unavailable", 0),
        "last_run_tables_failed": sched_info.get("last_run_tables_failed", 0),
        "latest_run_duration": sched_info.get("latest_run_duration"),
        "last_error": sched_info.get("last_error"),
    }


# ─── Notifications Endpoints ────────────────────────────────────────────────


@router.get("/api/notifications/stats", response_model=NotificationStatsResponse, tags=["Notifications"])
def get_notification_stats(db: Session = Depends(get_db)) -> dict:
    """Get aggregate notification delivery metrics."""
    sent = db.scalar(select(func.count(NotificationLog.id)).where(NotificationLog.delivery_status == "SENT")) or 0
    failed = db.scalar(select(func.count(NotificationLog.id)).where(NotificationLog.delivery_status == "FAILED")) or 0
    pending = db.scalar(select(func.count(NotificationLog.id)).where(NotificationLog.delivery_status == "PENDING")) or 0
    total = db.scalar(select(func.count(NotificationLog.id))) or 0
    delivery_rate = (sent / max(total, 1)) * 100.0

    return {
        "sent": sent,
        "failed": failed,
        "pending": pending,
        "total": total,
        "delivery_rate": round(delivery_rate, 1),
    }


@router.get("/api/notifications", response_model=PaginatedNotificationsResponse, tags=["Notifications"])
def list_notifications(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    delivery_status: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    db: Session = Depends(get_db),
) -> dict:
    """Get paginated outbound notification log entries."""
    query = (
        select(NotificationLog, Source, HBSTable)
        .join(Source, NotificationLog.source_id == Source.id)
        .outerjoin(HBSTable, NotificationLog.hbs_table_id == HBSTable.id)
    )

    if delivery_status and delivery_status != "All":
        query = query.where(NotificationLog.delivery_status == delivery_status)

    if search and search.strip():
        s_term = f"%{search.strip().lower()}%"
        query = query.where(
            func.lower(NotificationLog.recipient).like(s_term)
            | func.lower(NotificationLog.subject).like(s_term)
            | func.lower(Source.source_name).like(s_term)
            | func.lower(func.coalesce(HBSTable.table_number, "")).like(s_term)
        )

    total = db.scalar(select(func.count()).select_from(query.subquery())) or 0
    total_pages = max(1, (total + page_size - 1) // page_size)
    clamped_page = max(1, min(page, total_pages)) if total > 0 else 1

    records = db.execute(
        query.order_by(NotificationLog.sent_at.desc())
        .offset((clamped_page - 1) * page_size)
        .limit(page_size)
    ).all()

    items = []
    for n, s, t in records:
        sent_utc = normalize_to_utc(n.sent_at)
        items.append({
            "id": n.id,
            "source_name": s.source_name,
            "table_number": t.table_number if t else None,
            "table_name": t.table_name if t else None,
            "notification_type": n.notification_type.value if hasattr(n.notification_type, "value") else str(n.notification_type),
            "recipient": n.recipient,
            "subject": n.subject,
            "sent_at": sent_utc.strftime("%Y-%m-%d %H:%M:%S") if sent_utc else "N/A",
            "delivery_status": n.delivery_status.value if hasattr(n.delivery_status, "value") else str(n.delivery_status),
            "error_message": n.error_message,
        })

    return {
        "items": items,
        "total": total,
        "page": clamped_page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


