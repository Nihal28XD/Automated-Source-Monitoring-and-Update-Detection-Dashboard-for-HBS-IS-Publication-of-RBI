"""Centralized, organization-independent Acquisition Orchestrator.

Every acquisition request (Add Table, Save Configuration, Save & Run Check,
Dashboard Check, HBS Tables Check, and Scheduled Monitoring) routes through
this shared orchestrator.

Separates configured mode (e.g. AUTO) from the actual method that succeeded
(e.g. DIRECT_DOWNLOAD, API, STATIC_HTML, ADAPTER, HEADLESS_BROWSER, BROWSER).
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Dict, List, Optional

from scrapers.discovery import is_latest_target
from scrapers.universal_discovery import (
    FailureClassification,
    UniversalDiscoveryEngine,
    UniversalDiscoveryResult,
    build_acquisition_diagnostics,
    classify_failure_code,
)
from services.artifact_validation_service import ArtifactValidationService
from services.publication_matching_service import PublicationMatchingService

logger = logging.getLogger(__name__)


class RecoveryState(str, Enum):
    """Canonical reusable recovery state machine across all table configurations."""

    INITIAL_DISCOVERY = "INITIAL_DISCOVERY"
    DIRECT_DOWNLOAD = "DIRECT_DOWNLOAD"
    API_DISCOVERY = "API_DISCOVERY"
    STATIC_HTML_DISCOVERY = "STATIC_HTML_DISCOVERY"
    JAVASCRIPT_DISCOVERY = "JAVASCRIPT_DISCOVERY"
    HEADLESS_BROWSER = "HEADLESS_BROWSER"
    VISIBLE_BROWSER_REQUIRED = "VISIBLE_BROWSER_REQUIRED"
    VISIBLE_BROWSER_ACTIVE = "VISIBLE_BROWSER_ACTIVE"
    PAGE_INSPECTION = "PAGE_INSPECTION"
    DOCUMENT_ACQUISITION = "DOCUMENT_ACQUISITION"
    ARTIFACT_VALIDATION = "ARTIFACT_VALIDATION"
    HASH_GENERATION = "HASH_GENERATION"
    SAVE_READY = "SAVE_READY"
    COMPLETED = "COMPLETED"
    MANUAL_DOWNLOAD_REQUIRED = "MANUAL_DOWNLOAD_REQUIRED"
    FAILED = "FAILED"


@dataclass
class AcquisitionRequest:
    """Normalized configuration for any acquisition or monitoring execution."""

    source_url: str
    organization: Optional[str] = None
    table_id: Optional[int] = None
    table_number: Optional[str] = None
    table_name: Optional[str] = None
    expected_publication_title: Optional[str] = None
    publication_keywords: Optional[str] = None
    reporting_period: Optional[str] = None
    monitoring_endpoint_url: Optional[str] = None
    execution_id: Optional[str] = None
    configured_mode: str = "AUTO"
    mode: str = "monitor_specific"  # "monitor_specific" or "discover_all"
    timeout_seconds: int = 15
    resolve_dns: bool = True
    allow_browser_fallback: bool = True
    allow_visible_browser: bool = True
    existing_config: Dict[str, Any] = field(default_factory=dict)
    source_metadata: Dict[str, Any] = field(default_factory=dict)
    latest_mode: bool = False

    def __post_init__(self) -> None:
        if is_latest_target(self.expected_publication_title):
            self.latest_mode = True


@dataclass
class AcquisitionResult:
    """Standardized acquisition outcome returned across all entry points."""

    success: bool
    execution_id: str
    configured_mode: str = "AUTO"
    actual_acquisition_method: Optional[str] = None
    matched_publication: Optional[str] = None
    document_url: Optional[str] = None
    reporting_period: Optional[str] = None
    artifact_metadata: Dict[str, Any] = field(default_factory=dict)
    sha256: Optional[str] = None
    raw_bytes: Optional[bytes] = None
    attempted_methods: List[Dict[str, Any]] = field(default_factory=list)
    structured_diagnostics: Dict[str, Any] = field(default_factory=dict)
    failure_classification: Optional[str] = None
    failure_reason: Optional[str] = None
    discovery_result: Optional[UniversalDiscoveryResult] = None


class AcquisitionOrchestrator:
    """One central acquisition orchestrator for onboarding, save-and-check, and monitoring."""

    _instance: Optional[AcquisitionOrchestrator] = None

    @classmethod
    def get_instance(cls) -> AcquisitionOrchestrator:
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    @staticmethod
    def normalize_actual_method(raw_method: Optional[str]) -> str:
        """Map internal discovery/scraper method names to canonical acquisition methods."""
        m = (raw_method or "").strip().upper()
        if not m or m == "AUTO":
            return "STATIC_HTML"
        if "DIRECT" in m:
            return "DIRECT_DOWNLOAD"
        if "INTERACTIVE_BROWSER" in m or m == "VISIBLE_BROWSER":
            return "BROWSER"
        if "PLAYWRIGHT" in m or "HEADLESS" in m or m == "BROWSER" or "DOM" in m:
            return "BROWSER"
        if "API" in m or "JSON" in m or "XHR" in m:
            return "API"
        if "ADAPTER" in m:
            return "ADAPTER"
        if "SHARED" in m:
            return "SHARED_ACQUISITION_REUSE"
        return "STATIC_HTML"

    def acquire_for_onboarding(self, req: AcquisitionRequest) -> AcquisitionResult:
        """Execute full universal discovery + validation + browser fallback for onboarding / Save & Run Check."""
        from services.onboarding_service import OnboardingService

        exec_id = req.execution_id or f"exec_{uuid.uuid4().hex[:10]}"
        disc_res = OnboardingService.inspect_url(
            url=req.source_url,
            target_publication=req.expected_publication_title,
            mode=req.mode,
            timeout_seconds=req.timeout_seconds,
            resolve_dns=req.resolve_dns,
            organization=req.organization,
            table_name=req.table_name,
            publication_keywords=req.publication_keywords,
            table_id=req.table_id,
            table_number=req.table_number,
            monitoring_endpoint_url=req.monitoring_endpoint_url,
            reporting_period=req.reporting_period,
            execution_id=exec_id,
        )
        eff_exec_id = disc_res.execution_id or exec_id
        sel = disc_res.selected_candidate
        actual_method = (
            self.normalize_actual_method(disc_res.successful_acquisition_method or disc_res.acquisition_method)
            if disc_res.status in ("SUCCESS", "PARTIAL") and disc_res.document_validated
            else None
        )
        diag_dict = disc_res.acquisition_diagnostics or {}
        attempted = diag_dict.get("attempted_discovery_methods", [])

        if disc_res.status in ("SUCCESS", "PARTIAL") and sel and sel.sha256:
            return AcquisitionResult(
                success=True,
                execution_id=eff_exec_id,
                configured_mode=req.configured_mode or "AUTO",
                actual_acquisition_method=actual_method,
                matched_publication=sel.title,
                document_url=sel.document_url,
                reporting_period=sel.reporting_period or sel.publication_period or req.reporting_period,
                artifact_metadata={
                    "format": sel.format,
                    "file_size": sel.file_size,
                    "publication_year": sel.publication_year,
                    "validation_status": sel.validation_status,
                },
                sha256=sel.sha256,
                attempted_methods=attempted,
                structured_diagnostics=diag_dict,
                failure_classification=None,
                failure_reason=None,
                discovery_result=disc_res,
            )

        fail_cls = disc_res.failure_classification or classify_failure_code(
            http_status=disc_res.http_status,
            classification=disc_res.final_classification,
            remarks=disc_res.matching_explanation or diag_dict.get("failure_reason"),
            status=disc_res.status,
        )
        return AcquisitionResult(
            success=False,
            execution_id=eff_exec_id,
            configured_mode=req.configured_mode or "AUTO",
            actual_acquisition_method=None,
            matched_publication=sel.title if sel else None,
            document_url=sel.document_url if sel else None,
            reporting_period=(sel.reporting_period if sel else None) or req.reporting_period,
            artifact_metadata={},
            sha256=None,
            attempted_methods=attempted,
            structured_diagnostics=diag_dict,
            failure_classification=fail_cls,
            failure_reason=diag_dict.get("failure_reason") or disc_res.matching_explanation,
            discovery_result=disc_res,
        )

    def acquire_for_monitoring(
        self,
        *,
        table: Any,
        source: Any,
        previous_metadata: Optional[Any],
        source_access_manager: Any,
        source_cache: Optional[Dict[str, Any]] = None,
        force_browser: bool = False,
    ) -> AcquisitionResult:
        """Execute shared monitoring acquisition via TwoStageDiscoveryOrchestrator -> AutoScraper/Universal."""
        from services.two_stage_discovery_orchestrator import TwoStageDiscoveryOrchestrator

        exec_id = f"mon_{uuid.uuid4().hex[:10]}"
        two_stage_orch = TwoStageDiscoveryOrchestrator.get_instance()
        two_stage_res = two_stage_orch.execute_two_stage_discovery(
            table=table,
            source=source,
            previous_metadata=previous_metadata,
            source_access_manager=source_access_manager,
            source_cache=source_cache,
            force_browser=force_browser,
        )
        access_res = two_stage_res.access_result
        meta = access_res.metadata if access_res else None
        raw_bytes = access_res.raw_content if access_res else None
        configured_mode = str(getattr(table, "access_method", None) or "AUTO")
        if hasattr(getattr(table, "access_method", None), "value"):
            configured_mode = table.access_method.value

        succeeded = (
            two_stage_res.stage_status in ("AUTOMATED_ACQUISITION_SUCCESS", "INTERACTIVE_DISCOVERY_SUCCESS", "INTERACTIVE_BROWSER_SUCCESS")
            or (raw_bytes is not None and len(raw_bytes) > 0 and meta is not None and bool(meta.file_hash))
            or (meta is not None and getattr(meta, "http_status", None) == 304)
        )

        raw_meta = getattr(meta, "raw_metadata", None) if meta else None
        strategy_diags = raw_meta.get("strategy_diagnostics", []) if isinstance(raw_meta, dict) else []
        pipeline_summary = raw_meta.get("pipeline_summary") if isinstance(raw_meta, dict) else None
        tbl_target = getattr(table, "publication_target", None)
        latest_mode = is_latest_target(tbl_target)

        if succeeded and meta is not None:
            actual_m = self.normalize_actual_method(
                getattr(access_res, "access_method_used", None) or getattr(meta, "acquisition_mode", None)
            )
            return AcquisitionResult(
                success=True,
                execution_id=exec_id,
                configured_mode=configured_mode,
                actual_acquisition_method=actual_m,
                matched_publication=getattr(meta, "publication_title", None) or (None if latest_mode else tbl_target),
                document_url=getattr(meta, "document_url", None) or getattr(meta, "publication_url", None),
                reporting_period=getattr(meta, "publication_period", None) or getattr(table, "reporting_period", None),
                artifact_metadata={
                    "format": getattr(meta, "artifact_type", None),
                    "file_size": getattr(meta, "file_size", None),
                    "http_status": getattr(meta, "http_status", None),
                },
                sha256=getattr(meta, "file_hash", None),
                raw_bytes=raw_bytes,
                attempted_methods=two_stage_res.diagnostics,
                structured_diagnostics={
                    "execution_id": exec_id,
                    "stage_status": two_stage_res.stage_status,
                    "final_classification": "SUCCESS",
                    "latest_mode": latest_mode,
                    "diagnostics": two_stage_res.diagnostics,
                    "strategy_diagnostics": strategy_diags,
                    "pipeline_summary": pipeline_summary,
                },
                failure_classification=None,
                failure_reason=None,
            )

        fail_reason = (
            (access_res.error_message if access_res else None)
            or (meta.remarks if meta else None)
            or getattr(two_stage_res, "interactive_browser_reason", None)
            or getattr(two_stage_res, "stage2_error", None)
            or getattr(two_stage_res, "automated_discovery_reason", None)
            or getattr(two_stage_res, "stage1_error", None)
            or "Acquisition failed across automated and browser recovery stages."
        )
        fail_cls = classify_failure_code(
            http_status=getattr(meta, "http_status", None) if meta else None,
            remarks=fail_reason,
        )
        return AcquisitionResult(
            success=False,
            execution_id=exec_id,
            configured_mode=configured_mode,
            actual_acquisition_method=None,
            matched_publication=getattr(meta, "publication_title", None) if meta else None,
            document_url=getattr(meta, "document_url", None) if meta else None,
            reporting_period=getattr(table, "reporting_period", None),
            artifact_metadata={},
            sha256=None,
            raw_bytes=None,
            attempted_methods=two_stage_res.diagnostics,
            structured_diagnostics={
                "execution_id": exec_id,
                "stage_status": two_stage_res.stage_status,
                "final_classification": fail_cls,
                "diagnostics": two_stage_res.diagnostics,
                "strategy_diagnostics": strategy_diags,
                "pipeline_summary": pipeline_summary,
            },
            failure_classification=fail_cls,
            failure_reason=fail_reason,
        )


def get_acquisition_orchestrator() -> AcquisitionOrchestrator:
    """Return the singleton AcquisitionOrchestrator instance."""
    return AcquisitionOrchestrator.get_instance()
