"""URL-driven discovery, onboarding, manual upload, and interactive browser routes."""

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


# -------------------------------------------------------------------------
# URL-Driven Discovery and Table Onboarding Endpoints
# -------------------------------------------------------------------------

@router.post("/api/onboarding/inspect", response_model=UrlInspectResponse, tags=["Onboarding"])
def inspect_url_endpoint(req: UrlInspectRequest) -> UrlInspectResponse:
    """Inspect a user-supplied URL via the central AcquisitionOrchestrator."""
    from services.acquisition_orchestrator import AcquisitionRequest, get_acquisition_orchestrator

    orch = get_acquisition_orchestrator()
    acq_res = orch.acquire_for_onboarding(
        AcquisitionRequest(
            source_url=req.url,
            organization=req.organization,
            table_id=req.table_id,
            table_number=req.table_number,
            table_name=req.table_name,
            expected_publication_title=req.target_publication,
            publication_keywords=req.publication_keywords,
            reporting_period=req.reporting_period,
            configured_mode=req.access_method or "AUTO",
            monitoring_endpoint_url=req.monitoring_endpoint_url,
            execution_id=req.execution_id,
            mode=req.mode or "discover_all",
            timeout_seconds=req.timeout_seconds or 15,
            resolve_dns=True,
        )
    )
    return UrlInspectResponse(**acq_res.discovery_result.to_dict())


@router.post("/api/onboarding/validate-candidate", response_model=ValidateCandidateResponse, tags=["Onboarding"])
def validate_candidate_endpoint(req: ValidateCandidateRequest) -> ValidateCandidateResponse:
    """Download and validate a specific candidate document artifact."""
    from services.onboarding_service import OnboardingService

    res = OnboardingService.validate_candidate_document(
        candidate_url=req.candidate_url,
        candidate_title=req.candidate_title,
        timeout_seconds=15,
        resolve_dns=True,
        allow_browser_fallback=True,
    )
    res.pop("content_bytes", None)
    return ValidateCandidateResponse(**res)


@router.post("/api/onboarding/upload-document", response_model=ValidateCandidateResponse, tags=["Onboarding"])
def upload_manual_document_endpoint(req: ManualDocumentUploadRequest) -> ValidateCandidateResponse:
    """Validate a user-uploaded document artifact and compute SHA-256 without overwriting baseline DB."""
    import base64
    from services.onboarding_service import OnboardingService

    raw_b64 = (req.content_base64 or "").strip()
    if "," in raw_b64 and raw_b64.startswith("data:"):
        raw_b64 = raw_b64.split(",", 1)[1]
    try:
        content_bytes = base64.b64decode(raw_b64, validate=True)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid base64 document payload: {exc}",
        )

    res = OnboardingService.validate_uploaded_document(
        filename=req.filename,
        content_bytes=content_bytes,
        content_type=req.content_type,
        publication_title=req.publication_title,
        website_url=req.website_url,
        reporting_period=req.reporting_period,
    )
    if not res.get("valid"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=res.get("error") or "Uploaded document failed artifact validation.",
        )
    return ValidateCandidateResponse(**res)


@router.post("/api/onboarding/save", response_model=OnboardingSaveResponse, status_code=status.HTTP_201_CREATED, tags=["Onboarding"])
def save_onboarded_table_endpoint(req: OnboardingSaveRequest, db: Session = Depends(get_db)) -> OnboardingSaveResponse:
    """Save the confirmed table and source configuration and establish initial monitoring baseline."""
    from services.onboarding_service import OnboardingService

    config = {
        "table_id": req.table_id,
        "is_reconfiguration": req.is_reconfiguration,
        "table_number": req.table_number,
        "table_name": req.table_name,
        "organization": req.organization,
        "source_url": req.source_url,
        "website_url": req.website_url or req.source_url,
        "monitoring_endpoint_url": req.monitoring_endpoint_url,
        "publication_target": req.publication_target,
        "publication_title": req.publication_title or req.publication_target,
        "publication_section": req.publication_section,
        "publication_keywords": req.publication_keywords,
        "publication_type": req.publication_type,
        "access_method": req.access_method or "AUTO",
        "frequency": req.frequency,
        "active": req.active if req.active is not None else True,
        "reporting_period": req.reporting_period,
        "dashboard_parameters": req.dashboard_parameters,
        "execution_id": req.execution_id,
    }

    try:
        ok, message, data = OnboardingService.save_onboarded_table(
            session=db,
            config=config,
            initial_snapshot=req.selected_candidate,
        )
    except Exception as exc:
        db.rollback()
        logger.exception("Database error while saving configuration: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Database error while saving configuration: {str(exc)}",
        )

    if not ok:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=message)

    return OnboardingSaveResponse(success=True, message=message, data=data)


@router.post("/api/onboarding/test-run", response_model=OnboardingTestRunResponse, tags=["Onboarding"])
def run_immediate_test_monitoring_endpoint(req: OnboardingTestRunRequest, db: Session = Depends(get_db)) -> OnboardingTestRunResponse:
    """Run an immediate test monitoring check on a newly onboarded table."""
    from services.onboarding_service import OnboardingService

    res = OnboardingService.run_immediate_test_monitoring(
        session=db,
        table_number=req.table_number,
    )

    if not res.get("success") and res.get("error"):
        return OnboardingTestRunResponse(
            success=False,
            table_number=req.table_number,
            error=res.get("error"),
            remarks=res.get("remarks"),
        )

    return OnboardingTestRunResponse(**res)


# ---------------------------------------------------------------------------
# Interactive Browser Acquisition Mode Endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/api/onboarding/interactive-browser/start",
    response_model=InteractiveBrowserStartResponse,
    tags=["Onboarding"],
)
def start_interactive_browser_session_endpoint(
    req: InteractiveBrowserStartRequest,
) -> InteractiveBrowserStartResponse:
    """Launch a visible interactive browser session to discover publications."""
    from services.interactive_browser_service import (
        InteractiveSessionError,
        get_interactive_browser_manager,
    )

    mgr = get_interactive_browser_manager()
    try:
        session = mgr.start_session(
            url=req.url,
            target_publication=req.target_publication,
            mode=req.mode or "discover_all",
            headless=req.headless,
            resolve_dns=True,
            force_new=bool(req.force_new),
            table_id=req.table_id,
            table_number=req.table_number,
            table_name=req.table_name,
            organization=req.organization,
            monitoring_endpoint_url=req.monitoring_endpoint_url,
            publication_keywords=req.publication_keywords,
            reporting_period=req.reporting_period,
            execution_id=req.execution_id,
            auto_inspect_initial=bool(req.auto_inspect_initial if req.auto_inspect_initial is not None else True),
        )
        return InteractiveBrowserStartResponse(
            session_id=session.session_id,
            status=session.status,
            initial_url=session.initial_url,
            current_url=session.current_url,
            page_title=session.page_title,
            http_status=session.http_status,
            message="Visible browser session started." if session.status == "ACTIVE" else session.last_error,
            error=session.last_error,
            failure_reason=session.failure_reason,
            last_activity_at=session.last_activity_at.isoformat(),
            workflow_stage=session.workflow_stage,
        )
    except InteractiveSessionError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.message)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.get(
    "/api/onboarding/interactive-browser/{session_id}/status",
    response_model=InteractiveBrowserSessionStatusResponse,
    tags=["Onboarding"],
)
def get_interactive_browser_status_endpoint(
    session_id: str,
) -> InteractiveBrowserSessionStatusResponse:
    """Retrieve live status and current URL of an active interactive browser session."""
    from services.interactive_browser_service import get_interactive_browser_manager

    mgr = get_interactive_browser_manager()
    status_data = mgr.get_session_status(session_id)
    if status_data.get("status") == "NOT_FOUND":
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=status_data.get("error", f"Session '{session_id}' not found."),
        )
    return InteractiveBrowserSessionStatusResponse(**status_data)


@router.post(
    "/api/onboarding/interactive-browser/{session_id}/inspect",
    response_model=InteractiveBrowserInspectResponse,
    tags=["Onboarding"],
)
def inspect_interactive_browser_page_endpoint(
    session_id: str,
    req: Optional[InteractiveBrowserInspectRequest] = Body(default=None),
) -> InteractiveBrowserInspectResponse:
    """Inspect the current page of the visible browser and discover publication candidates."""
    from services.interactive_browser_service import (
        InteractiveSessionError,
        get_interactive_browser_manager,
    )

    mgr = get_interactive_browser_manager()
    try:
        inspect_data = mgr.inspect_current_page(
            session_id,
            target_publication=req.target_publication if req else None,
            publication_keywords=req.publication_keywords if req else None,
            table_name=req.table_name if req else None,
            reporting_period=req.reporting_period if req else None,
        )
        return InteractiveBrowserInspectResponse(**inspect_data)
    except HTTPException:
        raise
    except InteractiveSessionError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.message)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post(
    "/api/onboarding/interactive-browser/{session_id}/validate-candidate",
    response_model=InteractiveBrowserValidateResponse,
    tags=["Onboarding"],
)
def validate_interactive_candidate_endpoint(
    session_id: str,
    req: InteractiveBrowserValidateRequest,
) -> InteractiveBrowserValidateResponse:
    """Validate a candidate document artifact within an interactive browser session."""
    from services.interactive_browser_service import (
        InteractiveSessionError,
        get_interactive_browser_manager,
    )

    mgr = get_interactive_browser_manager()
    try:
        res = mgr.validate_candidate(
            session_id=session_id,
            candidate_url=req.candidate_url,
            candidate_title=req.candidate_title,
        )
        res.pop("content_bytes", None)
        return InteractiveBrowserValidateResponse(**res)
    except HTTPException:
        raise
    except InteractiveSessionError as exc:
        raise HTTPException(status_code=exc.http_status, detail=exc.message)
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))


@router.post(
    "/api/onboarding/interactive-browser/{session_id}/close",
    response_model=InteractiveBrowserCloseResponse,
    tags=["Onboarding"],
)
def close_interactive_browser_session_endpoint(
    session_id: str,
) -> InteractiveBrowserCloseResponse:
    """Terminate and clean up an interactive browser session."""
    from services.interactive_browser_service import get_interactive_browser_manager

    mgr = get_interactive_browser_manager()
    success = mgr.close_session(session_id)
    if not success:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Interactive browser session '{session_id}' not found.",
        )
    status_data = mgr.get_session_status(session_id)
    return InteractiveBrowserCloseResponse(
        session_id=session_id,
        success=True,
        status=status_data.get("status", "CLOSED"),
        message=f"Session '{session_id}' closed cleanly.",
    )


