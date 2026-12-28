"""Single-table check, acquisition group check, monitoring run lifecycle, and queue routes."""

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


@router.post("/api/tables/{table_number}/check", response_model=CheckTableResponse, tags=["Monitoring"])
def check_table(
    table_number: str,
    check_group: bool = Query(False, description="Execute group-level check for all tables in the shared acquisition group"),
    db: Session = Depends(get_db),
) -> dict:
    """Trigger an on-demand check for a specific table."""
    lookup_val = str(table_number).strip()
    stmt = (
        select(HBSTable, Source)
        .join(Source, HBSTable.source_id == Source.id)
        .where(
            (HBSTable.table_number == lookup_val)
            | (HBSTable.table_number == lookup_val.zfill(3))
            | (HBSTable.id == int(lookup_val) if lookup_val.isdigit() else False)
        )
    )
    record = db.execute(stmt).first()

    if not record:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Table '{table_number}' not found",
        )

    hbs_table, source = record

    prior_state = db.scalar(
        select(MonitoringState).where(
            (MonitoringState.table_id == hbs_table.id) | (MonitoringState.table_number == hbs_table.table_number)
        )
    )
    old_hash = (
        hbs_table.current_hash.strip().lower()
        if hbs_table.current_hash and is_valid_sha256(hbs_table.current_hash)
        else (
            prior_state.current_sha256.strip().lower()
            if prior_state and prior_state.current_sha256 and is_valid_sha256(prior_state.current_sha256)
            else None
        )
    )

    monitor_svc = MonitorService(
        session=db,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )

    group_check_info = None
    from services.shared_acquisition_service import SharedAcquisitionService
    shared_svc = SharedAcquisitionService.get_instance()

    if check_group:
        group_summary = shared_svc.execute_shared_group_check(
            session=db,
            trigger_table=hbs_table,
            monitor_service=monitor_svc,
            force_check=True,
        )
        group_check_info = {
            "group_identity": group_summary["group_identity"],
            "reference_table_number": group_summary["reference_table_number"],
            "tables_checked": group_summary["tables_checked"],
        }
        result = group_summary["results"].get(hbs_table.table_number) or group_summary["results"].get(str(hbs_table.table_number).zfill(3))
        if not result:
            result = monitor_svc.monitor_hbs_table(hbs_table, source, force_check=True)
    else:
        result = monitor_svc.monitor_hbs_table(hbs_table, source, force_check=True)

    try:
        db.commit()
    except Exception as commit_err:
        logger.error(f"Commit error in check_table: {commit_err}")
        db.rollback()

    db.refresh(hbs_table)

    post_state = db.scalar(
        select(MonitoringState).where(
            (MonitoringState.table_id == hbs_table.id) | (MonitoringState.table_number == hbs_table.table_number)
        )
    )
    new_hash = (
        hbs_table.current_hash.strip().lower()
        if hbs_table.current_hash and is_valid_sha256(hbs_table.current_hash)
        else (
            post_state.current_sha256.strip().lower()
            if post_state and post_state.current_sha256 and is_valid_sha256(post_state.current_sha256)
            else old_hash
        )
    )
    if not is_valid_sha256(new_hash):
        new_hash = None

    status_val = (
        hbs_table.last_check_status
        or (result.comparison_result.status.value if getattr(result, "comparison_result", None) and hasattr(result.comparison_result.status, "value") else (str(result.comparison_result.status) if getattr(result, "comparison_result", None) else None))
        or (result.status.value if hasattr(result, "status") and hasattr(result.status, "value") else (str(getattr(result, "status", None)) if getattr(result, "status", None) else None))
        or (getattr(result.monitoring_history, "status", None).value if getattr(result, "monitoring_history", None) and hasattr(getattr(result.monitoring_history, "status", None), "value") else str(getattr(result.monitoring_history, "status", "NO_NEW_DATA")))
    )
    change_detected = bool(status_val in ("UPDATED", "NEW_DATA_DETECTED", "SUCCESS"))

    # Latency & publication
    time_ms_val = (
        result.response_time_ms if hasattr(result, "response_time_ms") and result.response_time_ms is not None
        else (result.monitoring_history.response_time_ms if getattr(result, "monitoring_history", None) and getattr(result.monitoring_history, "response_time_ms", None) else 0)
    )
    title_val = (
        result.latest_publication_title if hasattr(result, "latest_publication_title") and result.latest_publication_title
        else (result.monitoring_history.latest_publication_title if getattr(result, "monitoring_history", None) and getattr(result.monitoring_history, "latest_publication_title", None) else (hbs_table.publication_name or "N/A"))
    )

    return {
        "table_id": hbs_table.id,
        "table_number": hbs_table.table_number,
        "table_name": hbs_table.table_name,
        "status": status_val,
        "change_detected": change_detected,
        "previous_sha256": old_hash,
        "current_sha256": new_hash,
        "current_hash": new_hash,
        "current_content_hash": getattr(hbs_table, "current_content_hash", None),
        "notification_sent": result.notification_sent,
        "notification_status": getattr(result, "notification_status", "NOT REQUIRED"),
        "notification_error": getattr(result, "notification_error", None),
        "summary": result.comparison_result.summary if result.comparison_result else None,
        "checked_at": (hbs_table.last_checked_at.isoformat() if hbs_table.last_checked_at else now_utc().isoformat()),
        "access_method": getattr(result, "access_method_used", None) or (hbs_table.access_method.value if hasattr(hbs_table.access_method, "value") else str(hbs_table.access_method or "AUTO")),
        "detected_acquisition_method": getattr(result, "access_method_used", None) or (getattr(result.monitoring_history, "access_method_used", None) if getattr(result, "monitoring_history", None) else None),
        "diagnostic_reason": (result.metadata.remarks if getattr(result, "metadata", None) and result.metadata.remarks else (result.comparison_result.summary if getattr(result, "comparison_result", None) else getattr(result, "error_message", None))),
        "latency_ms": time_ms_val,
        "latest_publication_title": title_val,
        "stage_status": getattr(result, "stage_status", None) or (getattr(result.monitoring_history, "stage_status", None) if getattr(result, "monitoring_history", None) else None),
        "automated_discovery_status": getattr(result, "automated_discovery_status", None) or (getattr(result.monitoring_history, "automated_discovery_status", None) if getattr(result, "monitoring_history", None) else None),
        "interactive_browser_status": getattr(result, "interactive_browser_status", None) or (getattr(result.monitoring_history, "interactive_browser_status", None) if getattr(result, "monitoring_history", None) else None),
        "reporting_period": getattr(result, "reporting_period", None) or (getattr(result.monitoring_history, "publication_period", None) if getattr(result, "monitoring_history", None) else None),
        "source_upload_date": getattr(result, "source_upload_date", None) or (getattr(result.monitoring_history, "uploaded_date", None) if getattr(result, "monitoring_history", None) else None),
    }


@router.post("/api/acquisition-groups/check", response_model=dict, tags=["Monitoring"])
def check_shared_acquisition_group(
    table_number: str = Query("019", description="Reference table number in the shared acquisition group"),
    db: Session = Depends(get_db),
) -> dict:
    """Execute one shared acquisition and validation for all tables in a Shared Publication Acquisition Group."""
    clean_val = table_number.strip()
    tbl = db.scalar(
        select(HBSTable).where(
            (HBSTable.table_number == clean_val)
            | (HBSTable.table_number == clean_val.zfill(3))
        )
    )
    if not tbl:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Reference table '{table_number}' not found",
        )
    monitor_svc = MonitorService(
        session=db,
        comparison_service=ComparisonService(),
        notification_service=NotificationService(),
    )
    from services.shared_acquisition_service import SharedAcquisitionService
    shared_svc = SharedAcquisitionService.get_instance()
    summary = shared_svc.execute_shared_group_check(
        session=db,
        trigger_table=tbl,
        monitor_service=monitor_svc,
        force_check=True,
    )
    return {
        "status": "SUCCESS",
        "group_identity": summary["group_identity"],
        "reference_table_number": summary["reference_table_number"],
        "sha256": summary["sha256"],
        "tables_checked": summary["tables_checked"],
        "message": f"Successfully executed shared publication check for {len(summary['tables_checked'])} tables. Checksum: {summary['sha256']}",
    }




# ─── Monitoring History Endpoints ───────────────────────────────────────────


@router.get("/api/monitoring/history", response_model=PaginatedHistoryResponse, tags=["Monitoring"])
def get_monitoring_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(25, ge=1, le=100),
    search: Optional[str] = Query(None),
    status_filter: Optional[str] = Query(None, alias="status"),
    organization: Optional[str] = Query(None),
    table_number: Optional[str] = Query(None),
    db: Session = Depends(get_db),
) -> dict:
    """Get paginated monitoring history with filters."""
    query = (
        select(MonitoringHistory, Source, HBSTable)
        .join(Source, MonitoringHistory.source_id == Source.id)
        .outerjoin(HBSTable, MonitoringHistory.hbs_table_id == HBSTable.id)
    )

    if table_number and table_number.strip():
        query = query.where(HBSTable.table_number == table_number.strip())

    if status_filter and status_filter != "All":
        query = query.where(MonitoringHistory.status == status_filter)

    if organization and organization != "All":
        query = query.where(Source.organization == organization)

    if search and search.strip():
        s_term = f"%{search.strip().lower()}%"
        query = query.where(
            func.lower(Source.source_name).like(s_term)
            | func.lower(Source.organization).like(s_term)
            | func.lower(func.coalesce(MonitoringHistory.latest_publication_title, Source.publication_name)).like(s_term)
            | func.lower(func.coalesce(HBSTable.table_number, "")).like(s_term)
            | func.lower(func.coalesce(HBSTable.table_name, "")).like(s_term)
        )

    # Count total
    count_stmt = select(func.count()).select_from(query.subquery())
    total = db.scalar(count_stmt) or 0

    total_pages = max(1, (total + page_size - 1) // page_size)
    clamped_page = max(1, min(page, total_pages)) if total > 0 else 1

    records = db.execute(
        query.order_by(MonitoringHistory.detected_at.desc())
        .offset((clamped_page - 1) * page_size)
        .limit(page_size)
    ).all()

    items = []
    for h, s, t in records:
        det_utc = normalize_to_utc(h.detected_at)
        pub_utc = normalize_to_utc(h.publication_date)
        items.append({
            "history_id": h.id,
            "table_number": t.table_number if t else None,
            "table_name": t.table_name if t else None,
            "source_id": s.id,
            "source_name": s.source_name,
            "organization": s.organization,
            "publication_name": h.latest_publication_title or s.publication_name,
            "access_method_used": h.access_method_used,
            "configuration_mode": getattr(h, "configuration_mode", None) or (t.access_method.value if t and hasattr(t.access_method, "value") else str(t.access_method if t else (s.access_method.value if hasattr(s.access_method, "value") else str(s.access_method or "AUTO")))),
            "attempted_methods": getattr(h, "attempted_methods", None),
            "status": h.status.value if hasattr(h.status, "value") else str(h.status),
            "detected_at": det_utc.strftime("%Y-%m-%d %H:%M:%S") if det_utc else "N/A",
            "publication_date": pub_utc.strftime("%Y-%m-%d") if pub_utc else "N/A",
            "response_time_ms": h.response_time_ms or 0,
            "source_url": h.latest_publication_url or s.source_url,
            "document_url": h.latest_publication_url,
            "publication_period": h.publication_period,
            "uploaded_date": h.uploaded_date,
            "source_published_at": h.source_published_at.isoformat() if getattr(h, "source_published_at", None) else None,
            "source_last_updated_at": h.source_last_updated_at.isoformat() if getattr(h, "source_last_updated_at", None) else None,
            "source_date_type": getattr(h, "source_date_type", None),
            "source_date_confidence": getattr(h, "source_date_confidence", None),
            "source_date_evidence": getattr(h, "source_date_evidence", None),
            "change_type": getattr(h, "change_type", None),
            "change_details": getattr(h, "change_details", None),
            "remarks": h.remarks or "—",
            "hash_value": h.hash_value,
            "file_hash": h.hash_value,
        })

    return {
        "items": items,
        "total": total,
        "page": clamped_page,
        "page_size": page_size,
        "total_pages": total_pages,
    }


@router.post("/api/monitoring/run", response_model=MonitoringRunResponse, tags=["Monitoring"])
def trigger_monitoring_run(req: MonitoringRunRequest, db: Session = Depends(get_db)) -> dict:
    """Trigger an on-demand monitoring run across tables."""
    # Validation: if force_all is False, table_ids must be provided and non-empty
    if not req.force_all:
        if req.table_ids is None or len(req.table_ids) == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="table_ids must be provided when force_all is False. Please specify at least one table to monitor.",
            )

    # Reconcile any stale/interrupted locks; block only if a real run is genuinely active
    from services.monitoring_job_manager import MonitoringJobConflictError, MonitoringJobManager

    active_run_id = MonitoringJobManager.reconcile_stale_lock(db)
    if active_run_id:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": f"A monitoring run ({active_run_id}) is already in progress. Open it to view live progress.",
                "active_run_id": active_run_id,
            },
        )

    schedule_type = "MANUAL_SELECTIVE" if req.table_ids else "MANUAL_ALL"
    if req.background:
        try:
            return MonitoringJobManager.start_background_run(
                db,
                force_all=req.force_all,
                table_ids=req.table_ids,
                schedule_type=schedule_type,
            )
        except MonitoringJobConflictError as conf_err:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail={"message": str(conf_err), "active_run_id": None},
            )

    from application import initialize_services
    from utils.security import classify_failure_category, sanitize_failure_reason

    svc = initialize_services(db)
    results = svc.run(force_all=req.force_all, table_ids=req.table_ids, schedule_type=schedule_type)

    table_results = []
    changed_cnt = 0
    failed_cnt = 0
    for r in results:
        st_obj = r.status or (r.comparison_result.status if r.comparison_result else MonitoringStatus.NO_NEW_DATA)
        st_val = st_obj.value if hasattr(st_obj, "value") else str(st_obj)
        is_changed = bool(
            st_val in ("UPDATED", "NEW_DATA_DETECTED", "NEW_PUBLICATION", "CONTENT_CHANGED")
            or (r.comparison_result and r.comparison_result.status in (MonitoringStatus.UPDATED, MonitoringStatus.NEW_DATA_DETECTED))
        )
        is_baseline = bool(st_val == "BASELINE_ESTABLISHED" and not r.error_message)
        is_nnd = bool((st_val in ("NO_NEW_DATA", "NO_CHANGE") or is_baseline) and not r.error_message and not is_changed)
        is_failed = not is_changed and not is_nnd
        if is_changed:
            changed_cnt += 1
        elif is_failed:
            failed_cnt += 1

        t_num = r.table_number or (r.source.source_name if r.source else "Unknown")
        t_name = r.table_name or (r.source.publication_name if r.source else "")
        hist = getattr(r, "monitoring_history", None)
        raw_diag = getattr(r.metadata, "remarks", None) if getattr(r, "metadata", None) else getattr(r, "remarks", None)
        safe_err = sanitize_failure_reason(r.error_message or raw_diag, st_val) if is_failed else None
        fail_cat = classify_failure_category(st_val, r.error_message, raw_diag) if is_failed else None
        disp_status = (
            "New Data Detected" if is_changed
            else ("Baseline Established" if is_baseline
            else ("No New Data" if is_nnd else "FAILED"))
        )
        summary_text = (
            "Data changed" if is_changed
            else ("Baseline established" if is_baseline
            else ("No change" if is_nnd else (safe_err or "Check failed")))
        )
        safe_diag = sanitize_failure_reason(raw_diag or r.error_message, st_val) if is_failed else raw_diag

        table_results.append({
            "table_id": r.table_id,
            "table_number": t_num,
            "table_name": t_name,
            "status": st_val,
            "display_status": disp_status,
            "failure_category": fail_cat,
            "change_detected": is_changed,
            "summary": summary_text,
            "notification_sent": bool(r.notification_sent),
            "error_message": safe_err,
            "detected_acquisition_method": getattr(r, "access_method_used", None),
            "diagnostic_reason": safe_diag,
            "stage_status": getattr(r, "stage_status", None) or getattr(hist, "stage_status", None),
            "automated_discovery_status": getattr(r, "automated_discovery_status", None) or getattr(hist, "automated_discovery_status", None),
            "interactive_browser_status": getattr(r, "interactive_browser_status", None) or getattr(hist, "interactive_browser_status", None),
            "candidates_discovered_count": getattr(r, "candidates_discovered_count", 0),
            "selected_publication": getattr(r, "latest_publication_title", None) or getattr(hist, "latest_publication_title", None),
            "reporting_period": getattr(r, "reporting_period", None) or getattr(hist, "publication_period", None),
            "source_upload_date": getattr(r, "source_upload_date", None) or getattr(hist, "uploaded_date", None),
            "sha256": getattr(r, "hash_value", None) or getattr(hist, "hash_value", None),
            "previous_checked_at": getattr(r, "previous_checked_at", None),
            "current_checked_at": getattr(r, "current_checked_at", None),
        })

    eval_cnt = len(results)
    succ_cnt = eval_cnt - failed_cnt
    sel_cnt = len(req.table_ids) if req.table_ids else eval_cnt
    run_sum = getattr(svc, "last_run_summary", None) or {}
    run_id = run_sum.get("run_id")

    m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id)) if run_id else None

    return {
        "evaluated_count": eval_cnt,
        "message": f"Evaluated {eval_cnt} tables successfully.",
        "timestamp": now_utc().isoformat(),
        "run_id": run_id,
        "status": m_run.status if m_run else "COMPLETED",
        "started_at": normalize_to_utc(m_run.started_at).isoformat() if m_run and m_run.started_at else None,
        "completed_at": normalize_to_utc(m_run.completed_at).isoformat() if m_run and m_run.completed_at else now_utc().isoformat(),
        "duration_seconds": m_run.duration_seconds if m_run else None,
        "total_configured_tables": run_sum.get("total_configured_tables", eval_cnt),
        "successfully_checked_tables": run_sum.get("successfully_checked_tables", succ_cnt),
        "new_data_detected_count": run_sum.get("new_data_detected_count", changed_cnt),
        "no_new_data_count": run_sum.get("no_new_data_count", max(0, succ_cnt - changed_cnt)),
        "failed_checks_count": run_sum.get("failed_checks_count", failed_cnt),
        "notification_delivery_status": run_sum.get("notification_delivery_status", "NOT_REQUIRED"),
        "selected_count": sel_cnt,
        "successful_count": succ_cnt,
        "changed_count": changed_cnt,
        "failed_count": failed_cnt,
        "results": table_results,
    }


def _format_monitoring_run_detail(m_run: MonitoringRun, db: Session) -> dict:
    """Build a persisted MonitoringRunResponse from MonitoringRun, NotificationOutbox, and MonitoringHistory."""
    import json as _json
    from utils.security import classify_failure_category, sanitize_failure_reason

    outbox = db.scalar(
        select(NotificationOutbox).where(NotificationOutbox.monitoring_run_id == m_run.run_id)
    )
    notif_status = outbox.status if outbox else "NOT_REQUIRED"

    results_list: list[dict] = []
    if getattr(m_run, "results_summary_json", None):
        try:
            parsed = _json.loads(m_run.results_summary_json)
            if isinstance(parsed, list):
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    safe_item = dict(item)
                    safe_item.pop("sha256", None)
                    safe_item.pop("hash_value", None)
                    safe_item.setdefault("change_detected", False)
                    st_val = str(safe_item.get("status") or "")
                    if st_val in ("PENDING", "NOT_RUN", "RUNNING", "CHECKING", "PROCESSING", "DEFERRED", "SKIPPED", "CANCELLED", "TIMED_OUT"):
                        if not safe_item.get("display_status"):
                            safe_item["display_status"] = "NOT RUN" if st_val == "NOT_RUN" else st_val
                        q_stage = str(safe_item.get("queue_stage") or ("FINAL_PASS" if st_val == "DEFERRED" else "FIRST_PASS")).upper()
                        safe_item["queue_stage"] = q_stage
                        safe_item.setdefault("task_id", f"{m_run.run_id}:{safe_item.get('table_id')}")
                        if q_stage == "FINAL_PASS":
                            # Stage 2 (FINAL_PASS) has NO fixed 2-minute countdown
                            safe_item["timeout_seconds"] = None
                            safe_item["deadline_at"] = None
                            safe_item["remaining_seconds"] = None
                        else:
                            _t_sec = int(safe_item.get("timeout_seconds") or getattr(settings, "table_first_pass_timeout_seconds", getattr(settings, "table_execution_timeout_seconds", 60)))
                            safe_item["timeout_seconds"] = _t_sec
                        if st_val in ("PROCESSING", "RUNNING", "CHECKING") and safe_item.get("started_at"):
                            try:
                                from datetime import datetime as _dt_el, timedelta as _td_el
                                from services.monitoring_job_manager import MonitoringJobManager as _MJM
                                _st_dt = normalize_to_utc(_dt_el.fromisoformat(str(safe_item["started_at"])))
                                _el_sec = round(max(0.0, (now_utc() - _st_dt).total_seconds()), 1)
                                safe_item["elapsed_seconds"] = _el_sec
                                if q_stage == "FINAL_PASS":
                                    safe_item["estimated_remaining_seconds"] = _MJM.estimate_remaining_seconds(
                                        stage_name=safe_item.get("last_discovery_stage") or safe_item.get("current_stage"),
                                        elapsed_seconds=_el_sec,
                                        stage_timings_history=safe_item.get("stage_timings_history"),
                                        queue_stage="FINAL_PASS",
                                    )
                                else:
                                    _t_sec_fp = int(safe_item["timeout_seconds"])
                                    safe_item["remaining_seconds"] = round(max(0.0, _t_sec_fp - _el_sec), 1)
                                    safe_item["estimated_remaining_seconds"] = safe_item["remaining_seconds"]
                                    if not safe_item.get("deadline_at"):
                                        safe_item["deadline_at"] = (_st_dt + _td_el(seconds=_t_sec_fp)).isoformat()
                            except Exception:
                                pass
                        elif st_val in ("TIMED_OUT", "SKIPPED", "CANCELLED"):
                            safe_item["remaining_seconds"] = 0.0
                            safe_item["estimated_remaining_seconds"] = 0.0
                        results_list.append(safe_item)
                        continue
                    is_chg = bool(safe_item.get("change_detected") or st_val in ("UPDATED", "NEW_PUBLICATION", "CONTENT_CHANGED"))
                    is_nnd = bool(st_val in ("NO_NEW_DATA", "NO_CHANGE") and not safe_item.get("error_message") and not is_chg)
                    is_fail = not is_chg and not is_nnd
                    if is_fail:
                        raw_err = safe_item.get("error_message") or safe_item.get("summary")
                        safe_item["error_message"] = sanitize_failure_reason(raw_err, st_val)
                        if not safe_item.get("failure_category"):
                            safe_item["failure_category"] = classify_failure_category(st_val, raw_err)
                    if not safe_item.get("display_status"):
                        safe_item["display_status"] = "New Data Detected" if is_chg else ("No New Data" if is_nnd else "FAILED")
                    results_list.append(safe_item)
        except (ValueError, TypeError):
            results_list = []

    if not results_list and m_run.started_at:
        start_dt = normalize_to_utc(m_run.started_at)
        end_dt = normalize_to_utc(m_run.completed_at) if m_run.completed_at else now_utc()
        hist_rows = db.execute(
            select(MonitoringHistory, HBSTable)
            .outerjoin(HBSTable, MonitoringHistory.hbs_table_id == HBSTable.id)
            .where(
                MonitoringHistory.last_checked >= start_dt,
                MonitoringHistory.last_checked <= end_dt,
            )
            .order_by(MonitoringHistory.last_checked.asc())
        ).all()
        for h, tbl in hist_rows:
            st_val = h.status.value if hasattr(h.status, "value") else str(h.status)
            is_chg = st_val in ("UPDATED", "NEW_PUBLICATION", "CONTENT_CHANGED")
            is_nnd = st_val in ("NO_NEW_DATA", "NO_CHANGE")
            is_fail = not is_chg and not is_nnd
            safe_err = sanitize_failure_reason(h.remarks, st_val) if is_fail else None
            fail_cat = classify_failure_category(st_val, h.remarks) if is_fail else None
            disp_status = "New Data Detected" if is_chg else ("No New Data" if is_nnd else "FAILED")
            results_list.append({
                "table_id": tbl.id if tbl else h.hbs_table_id,
                "table_number": tbl.table_number if tbl else "Unknown",
                "table_name": tbl.table_name if tbl else "",
                "status": st_val,
                "display_status": disp_status,
                "failure_category": fail_cat,
                "change_detected": is_chg,
                "summary": "Data changed" if is_chg else ("No change" if is_nnd else (safe_err or "Check failed")),
                "notification_sent": notif_status == "SENT" and is_chg,
                "error_message": safe_err,
                "detected_acquisition_method": h.access_method_used,
                "selected_publication": h.latest_publication_title,
                "reporting_period": h.publication_period,
                "source_upload_date": h.uploaded_date,
                "previous_checked_at": None,
                "current_checked_at": normalize_to_utc(h.last_checked).isoformat() if h.last_checked else None,
            })

    if results_list:
        new_data_cnt = sum(
            1
            for item in results_list
            if item.get("status") not in ("NOT_RUN", "CANCELLED", "SKIPPED", "PENDING", "PROCESSING", "RUNNING", "CHECKING", "DEFERRED")
            and (item.get("change_detected") or item.get("status") in ("UPDATED", "NEW_PUBLICATION", "CONTENT_CHANGED"))
        )
        no_new_data_cnt = sum(
            1
            for item in results_list
            if item.get("status") in ("NO_NEW_DATA", "NO_CHANGE")
            and not item.get("error_message")
            and not item.get("change_detected")
        )
        skipped_cnt = sum(1 for item in results_list if item.get("status") == "SKIPPED")
        failed_cnt = sum(
            1
            for item in results_list
            if item.get("status") not in ("NOT_RUN", "CANCELLED", "SKIPPED", "PENDING", "PROCESSING", "RUNNING", "CHECKING", "DEFERRED")
            and not (item.get("change_detected") or item.get("status") in ("UPDATED", "NEW_PUBLICATION", "CONTENT_CHANGED"))
            and not (item.get("status") in ("NO_NEW_DATA", "NO_CHANGE") and not item.get("error_message"))
        )
        succ_cnt = new_data_cnt + no_new_data_cnt
    else:
        new_data_cnt = int(m_run.tables_updated or 0)
        no_new_data_cnt = int(m_run.tables_no_new_data or 0)
        skipped_cnt = 0
        succ_cnt = new_data_cnt + no_new_data_cnt
        failed_cnt = int(m_run.tables_unavailable or 0) + int(m_run.tables_failed or 0)
    total_cnt = len(results_list) if results_list else int(m_run.tables_total or m_run.tables_checked or 0)
    normal_pending_cnt = sum(1 for item in results_list if item.get("status") == "PENDING")
    deferred_cnt = sum(1 for item in results_list if item.get("status") == "DEFERRED")
    not_run_cnt = sum(1 for item in results_list if item.get("status") in ("NOT_RUN", "CANCELLED", "PENDING", "PROCESSING", "RUNNING", "CHECKING", "DEFERRED"))
    if not results_list and m_run.status in ("RUNNING", "CANCELLED"):
        not_run_cnt = max(0, total_cnt - int(m_run.tables_checked or 0))
    completed_cnt = succ_cnt + failed_cnt
    remaining_cnt = max(0, total_cnt - completed_cnt - skipped_cnt) if m_run.status in ("RUNNING", "CANCELLING", "STALLED", "WAITING") else not_run_cnt
    run_elapsed_secs = m_run.duration_seconds
    if run_elapsed_secs is None and m_run.started_at:
        end_ref = normalize_to_utc(m_run.completed_at) if m_run.completed_at else now_utc()
        run_elapsed_secs = round(max(0.0, (end_ref - normalize_to_utc(m_run.started_at)).total_seconds()), 1)

    proc_item = next(
        (item for item in results_list if item.get("status") in ("PROCESSING", "RUNNING", "CHECKING")),
        None,
    )
    sched_state = db.scalar(select(SchedulerState).where(SchedulerState.id == 1)) if m_run.status in ("RUNNING", "CANCELLING") else None
    curr_tbl_num = (
        proc_item.get("table_number")
        if proc_item
        else (sched_state.current_table_number if sched_state and sched_state.current_run_id == m_run.run_id else None)
    )
    curr_tbl_name = (
        proc_item.get("table_name")
        if proc_item
        else (sched_state.current_table_name if sched_state and sched_state.current_run_id == m_run.run_id else None)
    )
    curr_org = (
        proc_item.get("organization")
        if proc_item
        else (sched_state.current_source if sched_state and sched_state.current_run_id == m_run.run_id else None)
    )
    curr_stage = (
        proc_item.get("current_stage")
        if proc_item and proc_item.get("current_stage")
        else (getattr(m_run, "current_stage", None) or m_run.status or None)
    )

    return {
        "evaluated_count": completed_cnt,
        "message": f"Run {m_run.run_id} ({m_run.status}): evaluated {completed_cnt} of {total_cnt} tables.",
        "timestamp": (normalize_to_utc(m_run.completed_at or m_run.started_at)).isoformat(),
        "run_id": m_run.run_id,
        "status": m_run.status,
        "started_at": normalize_to_utc(m_run.started_at).isoformat() if m_run.started_at else None,
        "completed_at": normalize_to_utc(m_run.completed_at).isoformat() if m_run.completed_at else None,
        "duration_seconds": m_run.duration_seconds,
        "total_configured_tables": total_cnt,
        "successfully_checked_tables": succ_cnt,
        "new_data_detected_count": new_data_cnt,
        "no_new_data_count": no_new_data_cnt,
        "failed_checks_count": failed_cnt,
        "skipped_count": skipped_cnt,
        "not_run_count": not_run_cnt,
        "remaining_count": remaining_cnt,
        "normal_pending_count": normal_pending_cnt,
        "deferred_count": deferred_cnt,
        "elapsed_seconds": run_elapsed_secs,
        "current_table_number": getattr(m_run, "current_table_number", None) or curr_tbl_num,
        "current_table_name": curr_tbl_name,
        "current_organization": curr_org,
        "current_stage": curr_stage,
        "current_queue_stage": proc_item.get("queue_stage") if proc_item else None,
        "current_operation": getattr(m_run, "current_operation", None),
        "current_estimated_remaining_seconds": proc_item.get("estimated_remaining_seconds") if proc_item else None,
        "last_heartbeat_at": normalize_to_utc(m_run.last_heartbeat_at).isoformat() if getattr(m_run, "last_heartbeat_at", None) else None,
        "last_progress_at": normalize_to_utc(m_run.last_progress_at).isoformat() if getattr(m_run, "last_progress_at", None) else None,
        "stage_started_at": normalize_to_utc(m_run.stage_started_at).isoformat() if getattr(m_run, "stage_started_at", None) else None,
        "retry_count": int(getattr(m_run, "retry_count", 0) or 0),
        "stalled_reason": getattr(m_run, "stalled_reason", None),
        "cancel_requested": bool(getattr(m_run, "cancel_requested", False)),
        "notification_delivery_status": notif_status,
        "selected_count": total_cnt,
        "successful_count": succ_cnt,
        "changed_count": int(m_run.tables_updated or 0),
        "failed_count": failed_cnt,
        "results": results_list,
    }


@router.get("/api/monitoring/runs", response_model=MonitoringRunListResponse, tags=["Monitoring"])
def list_monitoring_runs(
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
) -> dict:
    """List persisted monitoring runs ordered by most recent first."""
    total = db.scalar(select(func.count(MonitoringRun.id))) or 0
    runs = db.scalars(
        select(MonitoringRun)
        .order_by(MonitoringRun.started_at.desc())
        .offset(offset)
        .limit(limit)
    ).all()

    run_ids = [r.run_id for r in runs]
    outbox_map: dict[str, str] = {}
    if run_ids:
        outbox_rows = db.scalars(
            select(NotificationOutbox).where(NotificationOutbox.monitoring_run_id.in_(run_ids))
        ).all()
        outbox_map = {ob.monitoring_run_id: ob.status for ob in outbox_rows}

    items = []
    for r in runs:
        items.append({
            "run_id": r.run_id,
            "status": r.status,
            "schedule_type": r.schedule_type,
            "started_at": normalize_to_utc(r.started_at).isoformat() if r.started_at else None,
            "completed_at": normalize_to_utc(r.completed_at).isoformat() if r.completed_at else None,
            "duration_seconds": r.duration_seconds,
            "tables_total": r.tables_total,
            "tables_checked": r.tables_checked,
            "tables_updated": r.tables_updated,
            "tables_no_new_data": r.tables_no_new_data,
            "tables_unavailable": r.tables_unavailable,
            "tables_failed": r.tables_failed,
            "emails_sent": r.emails_sent,
            "emails_failed": r.emails_failed,
            "notification_delivery_status": outbox_map.get(r.run_id, "NOT_REQUIRED"),
        })

    return {"items": items, "total": total}


@router.get("/api/monitoring/runs/active", response_model=Optional[MonitoringRunResponse], tags=["Monitoring"])
def get_active_monitoring_run(db: Session = Depends(get_db)) -> Optional[dict]:
    """Return the currently active RUNNING/WAITING/STALLED monitoring run, reconciling dead locks."""
    from services.monitoring_job_manager import MonitoringJobManager

    active_run = db.scalar(
        select(MonitoringRun)
        .where(MonitoringRun.status.in_(["RUNNING", "WAITING", "STALLED", "CANCELLING"]))
        .order_by(MonitoringRun.started_at.desc())
        .limit(1)
    )
    if not active_run:
        return None
    active_run = MonitoringJobManager.inspect_and_reconcile_run(db, active_run.run_id) or active_run
    if active_run.status in ("COMPLETED", "FAILED", "CANCELLED"):
        return None
    return _format_monitoring_run_detail(active_run, db)


@router.get("/api/monitoring/runs/{run_id}", response_model=MonitoringRunResponse, tags=["Monitoring"])
def get_monitoring_run_detail(run_id: str, db: Session = Depends(get_db)) -> dict:
    """Retrieve persisted summary and per-table results for a specific monitoring run."""
    from services.monitoring_job_manager import MonitoringJobManager

    m_run = MonitoringJobManager.inspect_and_reconcile_run(db, run_id)
    if not m_run:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Monitoring run '{run_id}' not found.")
    return _format_monitoring_run_detail(m_run, db)


@router.get(
    "/api/monitoring/runs/{run_id}/tables/{table_number}/validation-evidence",
    tags=["Monitoring"],
)
def get_table_validation_evidence(
    run_id: str,
    table_number: str,
    db: Session = Depends(get_db),
) -> dict:
    """Retrieve persisted auditable validation evidence for a table in a monitoring run."""
    import json as _json
    from database.models import ValidationEvidence

    ev = db.scalar(
        select(ValidationEvidence)
        .where(
            ValidationEvidence.monitoring_run_id == run_id,
            ValidationEvidence.table_number == str(table_number),
        )
        .order_by(ValidationEvidence.id.desc())
    )
    if not ev:
        ev = db.scalar(
            select(ValidationEvidence)
            .where(ValidationEvidence.table_number == str(table_number))
            .order_by(ValidationEvidence.id.desc())
        )
    if not ev:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"No validation evidence recorded for Table {table_number} in run '{run_id}'.",
        )

    def _safe_json(raw: Optional[str], default: Any) -> Any:
        try:
            return _json.loads(raw) if raw else default
        except Exception:
            return default

    timings = _safe_json(ev.stage_timings_ms_json, {})
    return {
        "id": ev.id,
        "hbs_table_id": ev.hbs_table_id,
        "table_number": ev.table_number,
        "monitoring_run_id": ev.monitoring_run_id,
        "final_decision": ev.final_decision,
        "created_at": ev.created_at.isoformat() if ev.created_at else None,
        "website_discovery": {
            "source_url": ev.configured_source_url,
            "final_page_url": ev.final_page_url,
            "navigation_path": ev.selected_report_hierarchy,
            "selected_section": ev.parent_section,
            "dropdown_selections": _safe_json(ev.selected_dropdown_values_json, {}),
            "pagination_info": _safe_json(ev.pagination_info_json, {}),
            "discovery_duration_ms": timings.get("discovery_ms"),
        },
        "acquisition": {
            "selected_publication": ev.selected_publication_title,
            "listing_title": ev.listing_title,
            "filename": ev.filename,
            "format": ev.detected_format,
            "file_size": ev.file_size,
            "download_mechanism": ev.download_mechanism,
            "http_status": ev.http_status,
            "content_type": ev.content_type,
            "content_disposition": ev.content_disposition,
            "acquisition_duration_ms": timings.get("download_completion_ms"),
        },
        "data_verification": {
            "extracted_document_title": ev.extracted_document_title,
            "reporting_period": ev.extracted_reporting_period,
            "worksheet_or_page_info": _safe_json(ev.worksheet_names_or_page_info_json, {}),
            "relevant_headers": _safe_json(ev.relevant_headers_json, []),
            "representative_rows": _safe_json(ev.representative_rows_json, []),
        },
        "integrity": {
            "sha256": ev.sha256,
            "independent_sha256": ev.independent_sha256,
            "hash_match": ev.hash_match,
            "format_validation": ev.detected_format != "UNKNOWN" and ev.file_size > 0,
        },
        "baseline_comparison": {
            "previous_baseline_hash": ev.previous_baseline_hash,
            "current_acquired_hash": ev.sha256,
            "current_baseline_hash": ev.current_baseline_hash,
            "had_previous_baseline": ev.had_previous_baseline,
            "hash_comparison_result": ev.hash_comparison_result,
            "final_decision": ev.final_decision,
        },
        "validation_checks": _safe_json(ev.validation_checks_json, []),
        "stage_timings_ms": timings,
        "diagnostics_redacted": ev.diagnostics_redacted or "",
    }


@router.post("/api/monitoring/runs/{run_id}/cancel", response_model=MonitoringRunCancelResponse, tags=["Monitoring"])
def cancel_monitoring_run(run_id: str, db: Session = Depends(get_db)) -> dict:
    """Cooperatively cancel an active monitoring run without losing completed results."""
    from services.monitoring_job_manager import MonitoringJobManager
    res = MonitoringJobManager.request_cancellation(db, run_id)
    if res is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Monitoring run '{run_id}' not found.")
    return res


@router.post("/api/monitoring/runs/{run_id}/queue/add", response_model=MonitoringRunQueueModifyResponse, tags=["Monitoring"])
def add_tables_to_monitoring_run(
    run_id: str,
    req: MonitoringRunQueueModifyRequest,
    db: Session = Depends(get_db),
) -> dict:
    """Add unique configured tables to an active monitoring run queue without restarting it."""
    from services.monitoring_job_manager import MonitoringJobManager
    try:
        res = MonitoringJobManager.add_tables_to_run(db, run_id, req.table_ids)
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ve))
    except RuntimeError as re_err:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(re_err))
    m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    return {**res, "run": _format_monitoring_run_detail(m_run, db) if m_run else None}


@router.post("/api/monitoring/runs/{run_id}/queue/remove", response_model=MonitoringRunQueueModifyResponse, tags=["Monitoring"])
def remove_tables_from_monitoring_run(
    run_id: str,
    req: MonitoringRunQueueModifyRequest,
    db: Session = Depends(get_db),
) -> dict:
    """Remove pending tables from an active monitoring run queue without cancelling the run."""
    from services.monitoring_job_manager import MonitoringJobManager
    try:
        res = MonitoringJobManager.remove_tables_from_run(db, run_id, req.table_ids)
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ve))
    except RuntimeError as re_err:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(re_err))
    m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    return {**res, "run": _format_monitoring_run_detail(m_run, db) if m_run else None}


@router.get("/api/monitoring/runs/{run_id}/tables/{table_id}/status", tags=["Monitoring"])
def get_table_execution_status_in_run(
    run_id: str,
    table_id: str,
    db: Session = Depends(get_db),
) -> dict:
    """Retrieve a specific table's execution deadline, remaining time, and cancellation status within a run."""
    m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    if m_run is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Monitoring run '{run_id}' not found.")
    detail = _format_monitoring_run_detail(m_run, db)
    tid_str = str(table_id).strip()
    for ent in detail.get("results", []):
        if str(ent.get("table_id")) == tid_str or str(ent.get("table_number") or "").strip() == tid_str:
            return {
                "run_id": run_id,
                "task_id": ent.get("task_id") or f"{run_id}:{ent.get('table_id')}",
                "table_id": ent.get("table_id"),
                "table_number": ent.get("table_number"),
                "status": ent.get("status"),
                "queue_stage": ent.get("queue_stage"),
                "attempt_number": ent.get("attempt_number"),
                "deferral_reason": ent.get("deferral_reason"),
                "current_stage": ent.get("current_stage"),
                "started_at": ent.get("started_at"),
                "deadline_at": ent.get("deadline_at"),
                "timeout_seconds": ent.get("timeout_seconds"),
                "safety_ceiling_seconds": ent.get("safety_ceiling_seconds"),
                "stall_timeout_seconds": ent.get("stall_timeout_seconds"),
                "elapsed_seconds": ent.get("elapsed_seconds"),
                "remaining_seconds": ent.get("remaining_seconds"),
                "estimated_remaining_seconds": ent.get("estimated_remaining_seconds"),
                "progress_percent": ent.get("progress_percent"),
                "is_stalled": bool(ent.get("is_stalled")),
                "stalled_reason": ent.get("stalled_reason"),
                "cancellation_requested": bool(ent.get("cancellation_requested")),
                "cancellation_reason": ent.get("cancellation_reason"),
            }
    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail=f"Table '{table_id}' does not belong to monitoring run '{run_id}'.",
    )


@router.post("/api/monitoring/runs/{run_id}/cancel-table", response_model=MonitoringRunQueueModifyResponse, tags=["Monitoring"])
def cancel_current_table_in_run(
    run_id: str,
    req: Optional[MonitoringRunTableCancelRequest] = None,
    db: Session = Depends(get_db),
) -> dict:
    """Cooperatively cancel/skip only the currently running table and continue the run."""
    from services.monitoring_job_manager import MonitoringJobManager
    try:
        res = MonitoringJobManager.cancel_current_table(db, run_id, table_id=req.table_id if req else None)
    except ValueError as ve:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(ve))
    except RuntimeError as re_err:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(re_err))
    m_run = db.scalar(select(MonitoringRun).where(MonitoringRun.run_id == run_id))
    return {**res, "run": _format_monitoring_run_detail(m_run, db) if m_run else None}


