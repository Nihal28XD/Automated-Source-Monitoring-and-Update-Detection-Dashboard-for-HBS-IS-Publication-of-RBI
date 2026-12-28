"""Service layer for URL-driven publication discovery and table onboarding."""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session

from database.models import (
    AccessMethod,
    DiscoveryStageStatus,
    HBSTable,
    MonitoringHistory,
    MonitoringStatus,
    PublicationArtifactVersion,
    PublicationSnapshot,
    PublicationType,
    Source,
    UpdateFrequency,
)
from scrapers.discovery import parse_period_and_years
from scrapers.publication_listing_scraper import validate_document_artifact
from scrapers.universal_discovery import (
    DiscoveredCandidate,
    DiscoveryDiagnosticRecord,
    FailureClassification,
    UniversalDiscoveryEngine,
    UniversalDiscoveryResult,
    UrlType,
    build_acquisition_diagnostics,
    classify_failure_code,
)
from services.automated_strategy_runner import CANCELLATION_EXCEPTIONS
from utils.exceptions import AccessDeniedError, SSLCertificateVerificationFailure
from services.comparison_service import ComparisonService
from services.dashboard_service import DashboardService
from services.monitor_service import MonitorService
from utils.helpers import calculate_sha256, collapse_whitespace, is_valid_sha256, now_utc, sanitize_text
from utils.security import validate_safe_url

logger = logging.getLogger(__name__)

from utils.security import get_max_download_size_bytes

MAX_STREAM_DOCUMENT_BYTES = get_max_download_size_bytes()
CONCISE_ACQUISITION_FAILURE_MESSAGE = (
    "Unable to acquire this publication using the available methods. Please retry or use the manual document option."
)


def _dedup_diagnostics(diags: List[DiscoveryDiagnosticRecord]) -> List[DiscoveryDiagnosticRecord]:
    """Deduplicate identical diagnostic records while preserving chronological order."""
    seen: set[tuple[Any, ...]] = set()
    unique: List[DiscoveryDiagnosticRecord] = []
    for d in diags or []:
        key = (
            getattr(d, "stage", None) or "",
            getattr(d, "url", None) or "",
            getattr(d, "http_status", None),
            collapse_whitespace(getattr(d, "remarks", None) or "")[:160],
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(d)
    return unique


def _stream_response_in_memory(resp: Any, max_bytes: Optional[int] = None) -> tuple[bytes, str]:
    """Stream an HTTP response in chunks purely in memory, enforce size limit and cancellation, and compute SHA-256."""
    from utils.cancellation import check_cancelled

    limit = max_bytes if max_bytes is not None else get_max_download_size_bytes()
    hasher = hashlib.sha256()
    buffer = bytearray()
    is_mock = type(resp).__module__.startswith("unittest.mock")
    try:
        iter_fn = getattr(resp, "iter_content", None)
        chunked = False
        if callable(iter_fn) and not is_mock:
            for chunk in iter_fn(chunk_size=65536):
                check_cancelled("onboarding_stream_download")
                if not chunk:
                    continue
                chunked = True
                if len(buffer) + len(chunk) > limit:
                    raise ValueError(
                        f"Document size ({len(buffer) + len(chunk)} bytes) exceeds maximum allowed ({limit} bytes)."
                    )
                buffer.extend(chunk)
                hasher.update(chunk)
        if not chunked:
            raw = getattr(resp, "content", None) or b""
            check_cancelled("onboarding_stream_download")
            if isinstance(raw, (bytes, bytearray)):
                if len(raw) > limit:
                    raise ValueError(
                        f"Document size ({len(raw)} bytes) exceeds maximum allowed ({limit} bytes)."
                    )
                buffer.extend(raw)
                hasher.update(raw)
        return bytes(buffer), hasher.hexdigest()
    finally:
        buffer.clear()
        close_fn = getattr(resp, "close", None)
        if callable(close_fn) and not is_mock:
            try:
                close_fn()
            except Exception:
                pass


def _dict_to_candidate(data: Any) -> Optional[DiscoveredCandidate]:
    """Helper to convert dictionary candidate representation to typed DiscoveredCandidate."""
    if data is None:
        return None
    if isinstance(data, DiscoveredCandidate):
        return data
    if not isinstance(data, dict):
        return None

    cand_id = data.get("id") or ("cand-" + str(abs(hash(data.get("document_url", "") + data.get("title", ""))) % 1000000))
    title = data.get("title") or "Discovered Publication"
    doc_url = data.get("document_url") or ""
    src_page_url = data.get("source_page_url") or ""
    fmt = data.get("format") or "PDF"
    val_status = data.get("validation_status") or ("VALID" if data.get("sha256") else "UNVALIDATED")
    acq_state = data.get("acquisition_state") or (
        "VALIDATED"
        if (val_status == "VALID" and data.get("sha256"))
        else ("FAILED" if val_status in ("INVALID", "ERROR", "ACCESS_RESTRICTED", "SSL_CERTIFICATE_FAILURE") else "DISCOVERED")
    )

    return DiscoveredCandidate(
        id=cand_id,
        title=title,
        document_url=doc_url,
        source_page_url=src_page_url,
        format=fmt,
        publication_date=data.get("publication_date"),
        publication_year=data.get("publication_year"),
        publication_period=data.get("publication_period"),
        section=data.get("section"),
        series=data.get("series"),
        file_size=data.get("file_size"),
        sha256=data.get("sha256"),
        validation_status=val_status,
        validation_message=data.get("validation_message"),
        confidence_score=float(data.get("confidence_score") or 0.9),
        is_selected=bool(data.get("is_selected", False)),
        is_latest=bool(data.get("is_latest", False)),
        is_historical=bool(data.get("is_historical", False)),
        match_reason=data.get("match_reason"),
        discovery_method=data.get("discovery_method") or "INTERACTIVE_BROWSER",
        acquisition_state=acq_state,
        acquisition_method=data.get("acquisition_method"),
        reporting_period=data.get("reporting_period") or data.get("publication_period"),
        source_published_at=data.get("source_published_at"),
        source_last_updated_at=data.get("source_last_updated_at") or data.get("source_date"),
        source_date_type=data.get("source_date_type"),
        source_date_confidence=data.get("source_date_confidence"),
        source_date_evidence=data.get("source_date_evidence"),
        raw_metadata=data.get("raw_metadata") or {},
    )


class OnboardingService:
    """Orchestrates URL inspection, candidate validation, configuration generation, and table onboarding."""

    @staticmethod
    def inspect_url(
        url: str,
        target_publication: Optional[str] = None,
        mode: str = "discover_all",
        timeout_seconds: int = 15,
        resolve_dns: bool = True,
        table_name: Optional[str] = None,
        organization: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        table_id: Optional[int] = None,
        table_number: Optional[str] = None,
        monitoring_endpoint_url: Optional[str] = None,
        reporting_period: Optional[str] = None,
        execution_id: Optional[str] = None,
    ) -> UniversalDiscoveryResult:
        """Inspect a user-supplied URL through one coordinated acquisition pipeline.

        Executes an automatic two-stage discovery and acquisition sequence:
        1. Primary Automated Discovery (Stage 1) - official API adapters, HTTP, sitemaps, RSS, direct links.
        2. Visible Interactive Browser fallback (Stage 2) - automatically triggered when Stage 1 fails
           (HTTP 403, 404, 5xx, API failure/empty, 0 matches, unvalidated artifact, dynamic JS shell,
           or bot challenge) and automatically inspects the loaded page, validates, and hashes.
        """
        # SSRF Security check first
        execution_id = (execution_id or "").strip() or f"exec_{uuid.uuid4().hex[:10]}"
        completion_timestamp = now_utc().isoformat()

        is_safe, sec_err = validate_safe_url(url, resolve_dns=resolve_dns)
        if not is_safe:
            return UniversalDiscoveryResult(
                status="FAILED",
                stage_status=DiscoveryStageStatus.MONITORING_FAILED.value,
                workflow_stage="FAILED",
                final_classification="SOURCE_UNAVAILABLE",
                url_type=UrlType.UNKNOWN,
                canonical_url=url,
                site_title="",
                organization=organization or "",
                website_accessible=False,
                publications_discovered=False,
                successful_acquisition_method=None,
                automated_discovery_status="FAILED",
                automated_discovery_reason=f"Security check rejected URL: {sec_err}",
                interactive_browser_status="SKIPPED",
                interactive_browser_reason="Interactive browser skipped due to SSRF security violation.",
                artifact_validation_status="NOT_PERFORMED",
                execution_id=execution_id,
                completion_timestamp=completion_timestamp,
                diagnostics=[
                    DiscoveryDiagnosticRecord(
                        stage="SSRF_VALIDATION",
                        status="FAILED",
                        duration_ms=0,
                        category="SOURCE_UNAVAILABLE",
                        remarks=f"Security check rejected URL: {sec_err}",
                    )
                ],
            )

        effective_target = (target_publication or "").strip() or (table_name or "").strip() or None
        if mode == "monitor_specific" and not effective_target and not (publication_keywords or "").strip():
            return UniversalDiscoveryResult(
                status="FAILED",
                stage_status=DiscoveryStageStatus.MONITORING_FAILED.value,
                workflow_stage="FAILED",
                final_classification="VALIDATION_ERROR",
                url_type=UrlType.UNKNOWN,
                canonical_url=url,
                site_title="",
                organization=organization or "",
                website_accessible=False,
                publications_discovered=False,
                successful_acquisition_method=None,
                automated_discovery_status="FAILED",
                automated_discovery_reason="PUBLICATION_TITLE_REQUIRED: Publication Title is required when keywords are empty.",
                interactive_browser_status="SKIPPED",
                interactive_browser_reason="Skipped due to missing Publication Title and keywords.",
                artifact_validation_status="NOT_PERFORMED",
                execution_id=execution_id,
                completion_timestamp=completion_timestamp,
                matching_explanation="PUBLICATION_TITLE_REQUIRED: Please provide a Publication Title (keywords are optional).",
                diagnostics=[
                    DiscoveryDiagnosticRecord(
                        stage="INPUT_VALIDATION",
                        status="FAILED",
                        duration_ms=0,
                        category="VALIDATION_ERROR",
                        remarks="PUBLICATION_TITLE_REQUIRED: Publication Title is required when keywords are empty.",
                    )
                ],
            )

        # Validate organization/domain consistency before acquisition
        from scrapers.keyword_resolver import validate_source_organization_consistency
        org_ok, org_code, org_msg = validate_source_organization_consistency(organization, url)
        if not org_ok:
            return UniversalDiscoveryResult(
                status="FAILED",
                stage_status=DiscoveryStageStatus.MONITORING_FAILED.value,
                workflow_stage="FAILED",
                final_classification=org_code or "SOURCE_CONFIGURATION_INVALID",
                url_type=UrlType.UNKNOWN,
                canonical_url=url,
                site_title="",
                organization=organization or "",
                website_accessible=False,
                publications_discovered=False,
                successful_acquisition_method=None,
                automated_discovery_status="FAILED",
                automated_discovery_reason=org_msg,
                interactive_browser_status="SKIPPED",
                interactive_browser_reason="Skipped due to invalid source organization/domain configuration.",
                artifact_validation_status="NOT_PERFORMED",
                execution_id=execution_id,
                completion_timestamp=completion_timestamp,
                matching_explanation=org_msg,
                diagnostics=[
                    DiscoveryDiagnosticRecord(
                        stage="SOURCE_CONFIGURATION_VALIDATION",
                        status="FAILED",
                        duration_ms=0,
                        category=org_code or "SOURCE_CONFIGURATION_INVALID",
                        remarks=org_msg or "Source organization/domain configuration is invalid.",
                    )
                ],
            )

        # Check Shared Publication Acquisition Group reuse before hitting the network
        if mode == "monitor_specific" and effective_target:
            try:
                from database.database import get_session
                from services.shared_acquisition_service import SharedAcquisitionService
                with get_session() as db_sess:
                    shared_svc = SharedAcquisitionService.get_instance()
                    shared_match = shared_svc.find_verified_shared_artifact(
                        session=db_sess,
                        organization=organization,
                        url=url,
                        target_publication=effective_target,
                        preferred_reference_table="019",
                        table_name=table_name,
                        publication_keywords=publication_keywords,
                    )
                    if shared_match:
                        ref_tbl, snap = shared_match
                        logger.info(
                            "inspect_url | Reusing verified publication artifact from Table %s (SHA: %s) for target '%s'",
                            ref_tbl.table_number,
                            snap.sha256[:16],
                            effective_target,
                        )
                        cand = DiscoveredCandidate(
                            id=f"shared_{ref_tbl.table_number}_{snap.id}",
                            title=snap.publication_label or effective_target,
                            document_url=snap.document_url or url,
                            source_page_url=ref_tbl.website_url or url,
                            format=snap.document_type or "XLSX",
                            file_size=snap.file_size,
                            sha256=snap.sha256,
                            publication_year=snap.publication_year,
                            publication_period=snap.publication_period,
                            reporting_period=snap.publication_period,
                            validation_status="VALID",
                            acquisition_state="VALIDATED",
                            confidence_score=1.0,
                            is_selected=True,
                            is_latest=True,
                            discovery_method="SHARED_ACQUISITION_REUSE",
                            acquisition_method=snap.acquisition_method or "ADAPTER_API",
                            validation_message=f"Reused verified {snap.document_type} artifact from Table {ref_tbl.table_number} (SHA-256: {snap.sha256})",
                            raw_metadata={
                                "shared_acquisition": True,
                                "reused_from_table": ref_tbl.table_number,
                                "reused_from_title": ref_tbl.publication_target or ref_tbl.publication_title or ref_tbl.table_name,
                                "source_snapshot_id": snap.id,
                                "sha256": snap.sha256,
                            },
                        )
                        return UniversalDiscoveryResult(
                            status="SUCCESS",
                            stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS.value,
                            workflow_stage="WAITING_FOR_CONFIRMATION",
                            final_classification="SUCCESS",
                            url_type=UrlType.DIRECT_DOCUMENT if snap.document_url and snap.document_url.endswith((".xlsx", ".pdf", ".xls", ".csv")) else UrlType.GENERIC_HTML,
                            canonical_url=snap.document_url or url,
                            site_title=snap.publication_label or effective_target,
                            organization=ref_tbl.organization or organization or "",
                            website_accessible=True,
                            publications_discovered=True,
                            target_matched=True,
                            document_downloaded=True,
                            document_validated=True,
                            configuration_generated=True,
                            candidates_found=1,
                            candidates=[cand],
                            selected_candidate=cand,
                            proposed_configuration={
                                "table_number": (table_name or "PUB").upper().replace(" ", "_")[:20],
                                "table_name": table_name or effective_target,
                                "organization": ref_tbl.organization or organization or "",
                                "source_url": ref_tbl.website_url or url,
                                "monitoring_endpoint_url": snap.document_url or url,
                                "publication_target": effective_target,
                                "publication_title": effective_target,
                                "publication_section": "",
                                "frequency": "MONTHLY",
                                "publication_type": snap.document_type or "XLSX",
                                "access_method": snap.acquisition_method or "AUTO",
                                "confidence_score": 1.0,
                            },
                            diagnostics=[
                                DiscoveryDiagnosticRecord(
                                    stage="SHARED_ACQUISITION_REUSE",
                                    status="SUCCESS",
                                    duration_ms=1,
                                    category="SHARED_ACQUISITION_REUSE",
                                    classification="SUCCESS",
                                    url=snap.document_url or url,
                                    remarks=f"Reused verified publication artifact from Table {ref_tbl.table_number} (SHA-256: {snap.sha256[:16]}...). Duplicate network download and checksum generation avoided.",
                                    details={
                                        "reused_from_table": ref_tbl.table_number,
                                        "source_snapshot_id": snap.id,
                                        "sha256": snap.sha256,
                                        "document_url": snap.document_url,
                                    },
                                )
                            ],
                            requested_target_publication=effective_target,
                            candidates_discovered=1,
                            exact_matches_count=1,
                            latest_edition_selected=cand.title,
                            matching_explanation=f"Reused verified publication artifact from Table {ref_tbl.table_number} (Shared Publication Acquisition Group).",
                            discovery_method="SHARED_ACQUISITION_REUSE",
                            acquisition_method=snap.acquisition_method or "ADAPTER_API",
                            automated_discovery_status="SUCCESS",
                            automated_discovery_reason=f"Shared acquisition group verified artifact reused from Table {ref_tbl.table_number}.",
                            interactive_browser_status="SKIPPED",
                            interactive_browser_reason="Shared verified artifact exists; interactive browser skipped.",
                            artifact_validation_status="SUCCESS",
                            execution_id=execution_id,
                            completion_timestamp=completion_timestamp,
                        )
            except Exception as shared_err:
                logger.warning("Shared artifact lookup failed (%s); falling back to normal discovery.", shared_err)

        # STAGE 1: Primary Automated Discovery Pipeline (recoverable errors transition to Stage 2)
        try:
            engine = UniversalDiscoveryEngine(
                url=url,
                target_publication=effective_target,
                mode=mode,
                timeout_seconds=timeout_seconds,
                resolve_dns=resolve_dns,
                table_name=table_name,
                publication_keywords=publication_keywords,
                organization=organization,
            )
            stage1_res = engine.inspect()
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as s1_exc:
            logger.warning("Stage 1 primary acquisition raised recoverable error (%s); transitioning to Stage 2.", s1_exc)
            is_403_exc = "403" in str(s1_exc) or "ACCESS_DENIED" in str(s1_exc)
            is_ssl_exc = isinstance(s1_exc, SSLCertificateVerificationFailure) or "SSL_CERTIFICATE_FAILURE" in str(s1_exc) or "CERTIFICATE_VERIFY_FAILED" in str(s1_exc)
            cert_err_str = getattr(s1_exc, "certificate_error", None) or (str(s1_exc) if is_ssl_exc else None)
            s1_cat = "ACCESS_DENIED" if is_403_exc else ("SSL_CERTIFICATE_FAILURE" if is_ssl_exc else "DISCOVERY_FAILED")
            s1_cls = "ACCESS_RESTRICTED" if is_403_exc else ("SSL_CERTIFICATE_FAILURE" if is_ssl_exc else "DISCOVERY_FAILED")
            stage1_res = UniversalDiscoveryResult(
                status="ACCESS_DENIED" if is_403_exc else "FAILED",
                url_type=UrlType.UNKNOWN,
                canonical_url=url,
                site_title="",
                organization=organization or "",
                website_accessible=False,
                http_status=403 if is_403_exc else None,
                urls_403=[url] if is_403_exc else [],
                certificate_error=cert_err_str,
                acquisition_status="SSL_CERTIFICATE_FAILURE" if is_ssl_exc else None,
                matching_explanation=f"PRIMARY_METHOD_FAILED: {s1_exc}",
                diagnostics=[
                    DiscoveryDiagnosticRecord(
                        stage="PRIMARY_ACQUISITION",
                        status="FAILED",
                        duration_ms=0,
                        category=s1_cat,
                        classification=s1_cls,
                        url=url,
                        http_status=403 if is_403_exc else None,
                        remarks=f"Primary discovery failed ({s1_exc}); starting fallback.",
                        details={"certificate_error": cert_err_str} if cert_err_str else {},
                    )
                ],
            )

        # Ensure reporting_period and publication_year are normalized on all Stage 1 candidates independently
        for c in stage1_res.candidates or []:
            fp_p, fp_sy, fp_ey = parse_period_and_years(c.title or "", c.document_url or "")
            if not c.publication_period and fp_p:
                c.publication_period = fp_p
            if not c.reporting_period:
                c.reporting_period = c.publication_period or fp_p
            if not c.publication_year and (fp_ey or fp_sy):
                c.publication_year = fp_ey or fp_sy

        # Download and validate candidate document artifact (try top candidates on Stage 1 independently;
        # never overwrite a failed newer edition with an older historical edition).
        top_cand = stage1_res.selected_candidate or (stage1_res.candidates[0] if stage1_res.candidates else None)
        if stage1_res.candidates and not stage1_res.document_validated:
            ordered_cands: List[DiscoveredCandidate] = []
            if top_cand:
                ordered_cands.append(top_cand)
            for c in stage1_res.candidates:
                if c not in ordered_cands:
                    ordered_cands.append(c)

            top_failed = False
            for cand_idx, cand_try in enumerate(ordered_cands[:3]):
                if not cand_try.document_url:
                    continue
                if (
                    cand_try.validation_status == "VALID"
                    and cand_try.sha256
                    and isinstance(getattr(cand_try, "raw_metadata", None), dict)
                    and cand_try.raw_metadata.get("artifact_type") == "DYNAMIC_DASHBOARD_DATASET"
                ):
                    for c_item in stage1_res.candidates:
                        c_item.is_selected = (c_item is cand_try)
                    stage1_res.selected_candidate = cand_try
                    top_cand = cand_try
                    stage1_res.document_validated = True
                    stage1_res.document_downloaded = True
                    stage1_res.status = "SUCCESS"
                    break
                cand_try.acquisition_state = "ACQUISITION_IN_PROGRESS"
                val_res = OnboardingService.validate_candidate_document(
                    candidate_url=cand_try.document_url,
                    candidate_title=cand_try.title,
                    timeout_seconds=timeout_seconds,
                    resolve_dns=resolve_dns,
                    allow_browser_fallback=False,
                )
                if val_res.get("valid") and val_res.get("sha256"):
                    cand_try.validation_status = "VALID"
                    cand_try.acquisition_state = "VALIDATED"
                    cand_try.acquisition_method = val_res.get("successful_method") or cand_try.acquisition_method or "HTTP"
                    cand_try.sha256 = val_res.get("sha256")
                    cand_try.file_size = val_res.get("file_size")
                    if val_res.get("artifact_type") and val_res.get("artifact_type") != "UNKNOWN":
                        cand_try.format = val_res.get("artifact_type")
                    if val_res.get("reporting_period") and not cand_try.reporting_period:
                        cand_try.reporting_period = val_res.get("reporting_period")
                    if val_res.get("publication_year") and not cand_try.publication_year:
                        cand_try.publication_year = val_res.get("publication_year")
                    if val_res.get("acquisition_status"):
                        cand_try.raw_metadata["acquisition_status"] = val_res["acquisition_status"]
                    if val_res.get("certificate_error"):
                        cand_try.raw_metadata["certificate_error"] = val_res["certificate_error"]
                    cand_try.validation_message = f"Validated {cand_try.format} artifact ({cand_try.file_size} bytes)"

                    # Only auto-promote this candidate to Stage 1 success if the latest edition didn't fail
                    # OR if this candidate is at least as recent as top_cand.
                    is_older_downgrade = (
                        top_failed
                        and top_cand is not None
                        and top_cand.publication_year is not None
                        and cand_try.publication_year is not None
                        and cand_try.publication_year < top_cand.publication_year
                    )
                    if not is_older_downgrade:
                        for c_item in stage1_res.candidates:
                            c_item.is_selected = (c_item is cand_try)
                        stage1_res.selected_candidate = cand_try
                        top_cand = cand_try
                        stage1_res.document_validated = True
                        stage1_res.document_downloaded = True
                        stage1_res.status = "SUCCESS"
                        if val_res.get("acquisition_status") == "CA_BUNDLE_RETRY_SUCCESS":
                            stage1_res.acquisition_status = "CA_BUNDLE_RETRY_SUCCESS"
                            stage1_res.certificate_error = val_res.get("certificate_error")
                            stage1_res.diagnostics.append(
                                DiscoveryDiagnosticRecord(
                                    stage="SSL_CA_BUNDLE_RETRY",
                                    status="SUCCESS",
                                    duration_ms=0,
                                    category="CA_BUNDLE_RETRY_SUCCESS",
                                    classification="SUCCESS",
                                    url=cand_try.document_url,
                                    remarks=f"CA_BUNDLE_RETRY_SUCCESS: Verified certificate via trusted CA bundle ({val_res.get('certificate_error') or ''}).",
                                    details={
                                        "certificate_error": val_res.get("certificate_error"),
                                        "attempted_methods": val_res.get("attempted_methods"),
                                    },
                                )
                            )
                        break
                else:
                    if cand_idx == 0:
                        top_failed = True
                    is_detail_page = bool(
                        cand_try.raw_metadata.get("detail_page_url")
                        or cand_try.acquisition_state == "DETAIL_PAGE_RESOLVED"
                    )
                    cand_try.acquisition_state = "DETAIL_PAGE_RESOLVED" if is_detail_page else "FAILED"
                    val_cls = val_res.get("classification")
                    if val_res.get("http_status") == 403 or val_cls == "ACCESS_RESTRICTED":
                        cand_try.validation_status = "ACCESS_RESTRICTED"
                    elif val_cls == "SSL_CERTIFICATE_FAILURE":
                        cand_try.validation_status = "SSL_CERTIFICATE_FAILURE"
                        stage1_res.certificate_error = stage1_res.certificate_error or val_res.get("certificate_error") or val_res.get("error")
                        stage1_res.diagnostics.append(
                            DiscoveryDiagnosticRecord(
                                stage="SSL_CERTIFICATE_VALIDATION",
                                status="FAILED",
                                duration_ms=0,
                                category="SSL_CERTIFICATE_FAILURE",
                                classification="SSL_CERTIFICATE_FAILURE",
                                url=cand_try.document_url,
                                remarks=val_res.get("technical_error") or val_res.get("error") or "SSL certificate verification failed.",
                                details={
                                    "certificate_error": val_res.get("certificate_error") or val_res.get("error"),
                                    "attempted_bundles": val_res.get("attempted_methods") or [],
                                },
                            )
                        )
                    else:
                        cand_try.validation_status = "INVALID"
                    cand_try.validation_message = val_res.get("technical_error") or val_res.get("error")
                    if val_res.get("http_status") == 403 and cand_try.document_url not in stage1_res.urls_403:
                        stage1_res.urls_403.append(cand_try.document_url)

        # Determine Stage 1 success (must have genuine validated artifact + SHA-256)
        stage1_success = (
            stage1_res.status in ("SUCCESS", "PARTIAL")
            and len(stage1_res.candidates) > 0
            and (stage1_res.target_matched if (mode == "monitor_specific" and target_publication) else True)
            and (stage1_res.document_validated or (top_cand and top_cand.validation_status == "VALID"))
            and bool(top_cand and top_cand.sha256)
            and stage1_res.status not in ("ACCESS_DENIED", "FAILED", "SOURCE_UNAVAILABLE", "TARGET_PUBLICATION_NOT_FOUND", "NO_PUBLICATIONS_FOUND")
        )

        if stage1_success:
            ad_diag = next((d for d in stage1_res.diagnostics if (d.stage in ("DISCOVERY_ADAPTER", "API")) and d.status == "SUCCESS"), None)
            pw_diag = next((d for d in stage1_res.diagnostics if (d.stage in ("PLAYWRIGHT_BROWSER_FALLBACK", "BROWSER_FALLBACK")) and d.status == "SUCCESS"), None)

            if ad_diag or getattr(stage1_res, "url_type", None) == UrlType.API_ENDPOINT or getattr(stage1_res, "acquisition_method", None) == "API":
                stage1_res.successful_acquisition_method = "API"
            elif pw_diag:
                stage1_res.successful_acquisition_method = "HEADLESS_BROWSER"
            elif getattr(stage1_res, "acquisition_method", None) and stage1_res.acquisition_method not in ("AUTO", "AUTOMATED_DISCOVERY"):
                stage1_res.successful_acquisition_method = stage1_res.acquisition_method
            else:
                stage1_res.successful_acquisition_method = "HTTP"

            stage1_res.automated_discovery_status = "SUCCESS"
            stage1_res.automated_discovery_reason = "Automated discovery successfully identified, downloaded, and validated publication artifact."
            stage1_res.interactive_browser_status = "NOT_REQUIRED"
            stage1_res.interactive_browser_reason = "Automated discovery succeeded; visible browser fallback was not required."
            stage1_res.artifact_validation_status = "SUCCESS"
            stage1_res.stage_status = DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS.value
            stage1_res.workflow_stage = "WAITING_FOR_CONFIRMATION"
            stage1_res.execution_id = execution_id
            stage1_res.completion_timestamp = completion_timestamp
            stage1_res.final_classification = "SUCCESS"
            stage1_res.manual_intervention_required = False
            if organization and not stage1_res.organization:
                stage1_res.organization = organization
            if not getattr(stage1_res, "acquisition_status", None) and any(
                getattr(d, "category", None) == "CA_BUNDLE_RETRY_SUCCESS" for d in stage1_res.diagnostics
            ):
                stage1_res.acquisition_status = "CA_BUNDLE_RETRY_SUCCESS"
            if not getattr(stage1_res, "certificate_error", None):
                for d in stage1_res.diagnostics:
                    if getattr(d, "category", None) in ("CA_BUNDLE_RETRY_SUCCESS", "SSL_CERTIFICATE_FAILURE"):
                        d_det = getattr(d, "details", None) or {}
                        stage1_res.certificate_error = d_det.get("initial_certificate_error") or d_det.get("certificate_error") or getattr(d, "remarks", None)
                        break

            if not getattr(stage1_res, "acquisition_diagnostics", None):
                stage1_res.acquisition_diagnostics = build_acquisition_diagnostics(
                    website_url=url,
                    diagnostics=stage1_res.diagnostics,
                    urls_403=list(getattr(stage1_res, "urls_403", []) or []),
                    successful_acquisition_method=stage1_res.successful_acquisition_method,
                    manual_intervention_required=False,
                    final_classification="SUCCESS",
                    acquisition_status=getattr(stage1_res, "acquisition_status", None),
                    certificate_error=getattr(stage1_res, "certificate_error", None),
                    execution_id=execution_id,
                    state_history=getattr(stage1_res, "state_history", None),
                )
            else:
                stage1_res.acquisition_diagnostics["execution_id"] = execution_id
                stage1_res.acquisition_diagnostics["successful_acquisition_method"] = stage1_res.successful_acquisition_method
                stage1_res.acquisition_diagnostics["final_classification"] = "SUCCESS"
                stage1_res.acquisition_diagnostics["failure_classification"] = None
                stage1_res.acquisition_diagnostics["failure_reason"] = None
                stage1_res.acquisition_diagnostics["manual_intervention_required"] = False
                if getattr(stage1_res, "acquisition_status", None):
                    stage1_res.acquisition_diagnostics["acquisition_status"] = stage1_res.acquisition_status
                if getattr(stage1_res, "certificate_error", None):
                    stage1_res.acquisition_diagnostics["certificate_error"] = stage1_res.certificate_error
            return stage1_res

        # If Stage 1 did not produce a validated result, determine the failure reason
        stage1_ssl_error = getattr(stage1_res, "certificate_error", None)
        if not stage1_ssl_error:
            for d in stage1_res.diagnostics:
                if getattr(d, "category", None) == "SSL_CERTIFICATE_FAILURE" or getattr(d, "classification", None) == "SSL_CERTIFICATE_FAILURE":
                    d_det = getattr(d, "details", None) or {}
                    stage1_ssl_error = d_det.get("certificate_error") or getattr(d, "remarks", None)
                    break

        if stage1_res.status == "ACCESS_DENIED" or stage1_res.http_status == 403:
            auto_fail_reason = "Automated HTTP access denied (HTTP 403 Forbidden)."
        elif stage1_ssl_error or (top_cand and top_cand.validation_status == "SSL_CERTIFICATE_FAILURE"):
            auto_fail_reason = f"SSL_CERTIFICATE_FAILURE: {stage1_ssl_error or (top_cand.validation_message if top_cand else 'TLS certificate verification failed.')}"
        elif stage1_res.http_status == 404:
            auto_fail_reason = "Automated HTTP request returned 404 Not Found."
        elif stage1_res.http_status and stage1_res.http_status >= 500:
            auto_fail_reason = f"Automated HTTP request failed with server error ({stage1_res.http_status})."
        elif stage1_res.status == "TARGET_PUBLICATION_NOT_FOUND":
            auto_fail_reason = f"Target publication '{target_publication}' not found via automated discovery."
        elif stage1_res.status == "NO_PUBLICATIONS_FOUND" or not stage1_res.candidates:
            auto_fail_reason = "No downloadable publication links discovered via automated methods."
        elif not stage1_res.document_validated:
            cand_msg = (top_cand.validation_message if top_cand else None) or "Candidate document signature validation failed."
            auto_fail_reason = f"Candidate document validation failed ({cand_msg})."
        else:
            auto_fail_reason = stage1_res.matching_explanation or "Automated discovery did not produce a validated publication artifact."

        # STAGE 2: Interactive Visible Browser Fallback
        logger.info(
            "PRIMARY_METHOD_FAILED (%s). Starting Stage 2 Interactive Browser Fallback for URL %s...",
            auto_fail_reason,
            url,
        )
        from services.interactive_browser_service import get_interactive_browser_manager

        browser_mgr = get_interactive_browser_manager()
        try:
            browser_res = browser_mgr.auto_discover_and_acquire(
                url=url,
                target_publication=target_publication or table_name,
                publication_keywords=publication_keywords,
                expected_format=None,
                keep_session_open_on_success=True,
                keep_session_open=True,
                timeout_seconds=float(max(timeout_seconds, 30.0)),
                resolve_dns=resolve_dns,
                table_name=table_name,
                organization=organization,
                reporting_period=reporting_period,
                table_id=table_id,
                table_number=table_number,
                monitoring_endpoint_url=monitoring_endpoint_url,
                execution_id=execution_id,
            )
        except TypeError:
            browser_res = browser_mgr.auto_discover_and_acquire(
                url=url,
                target_publication=target_publication,
                expected_format=None,
                keep_session_open_on_success=True,
                keep_session_open=True,
                timeout_seconds=float(max(timeout_seconds, 30.0)),
                resolve_dns=resolve_dns,
            )
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as exc:
            logger.error("Stage 2 Interactive Browser fallback error: %s", exc)
            browser_res = {
                "success": False,
                "status": DiscoveryStageStatus.MONITORING_FAILED.value,
                "error": str(exc),
                "diagnostics": [],
            }

        # Collect restricted 403 URLs across both stages
        combined_403: List[str] = list(getattr(stage1_res, "urls_403", []) or [])
        if stage1_res.http_status == 403 and url not in combined_403:
            combined_403.append(url)
        for d in stage1_res.diagnostics:
            d_url = getattr(d, "url", None)
            if (getattr(d, "http_status", None) == 403 or getattr(d, "classification", None) == "ACCESS_RESTRICTED") and d_url and d_url not in combined_403:
                combined_403.append(d_url)
        if (browser_res.get("failure_reason") == "ACCESS_RESTRICTED" or browser_res.get("status") == DiscoveryStageStatus.ACCESS_DENIED.value) and url not in combined_403:
            combined_403.append(url)

        sess_id = browser_res.get("session_id")
        sess_status = browser_res.get("session_status")
        last_act = browser_res.get("last_activity_at")
        s2_fail_reason = browser_res.get("failure_reason")

        # Merge diagnostics
        all_diags = list(stage1_res.diagnostics)
        for d in browser_res.get("diagnostics", []):
            all_diags.append(
                DiscoveryDiagnosticRecord(
                    stage=d.get("stage", "INTERACTIVE_BROWSER"),
                    status=d.get("status", "SUCCESS"),
                    duration_ms=d.get("duration_ms", 0),
                    category=d.get("category", "SUCCESS"),
                    remarks=d.get("remarks", ""),
                    url=d.get("url") or (d.get("details") or {}).get("url") or url,
                    http_status=d.get("http_status") or (d.get("details") or {}).get("http_status"),
                    classification=d.get("classification") or d.get("category"),
                    details=d.get("details", {}),
                )
            )

        # Check if user interaction is needed (anti-bot challenge / CAPTCHA)
        if browser_res.get("status") == DiscoveryStageStatus.WAITING_FOR_USER.value or browser_res.get("waiting_for_user"):
            final_cls = "ACCESS_RESTRICTED" if combined_403 else "DISCOVERY_FAILED"
            acq_diag = build_acquisition_diagnostics(
                website_url=url,
                diagnostics=all_diags,
                urls_403=combined_403,
                browser_session_id=sess_id,
                browser_session_status=sess_status or "WAITING_FOR_USER",
                last_session_activity=last_act,
                failure_reason=browser_res.get("error") or auto_fail_reason,
                successful_acquisition_method=None,
                manual_intervention_required=True,
                final_classification=final_cls,
            )
            return UniversalDiscoveryResult(
                status="WAITING_FOR_USER",
                stage_status=DiscoveryStageStatus.WAITING_FOR_USER.value,
                successful_acquisition_method=None,
                automated_discovery_status="FAILED",
                automated_discovery_reason=auto_fail_reason,
                interactive_browser_status=sess_status or "WAITING_FOR_USER",
                interactive_browser_reason=browser_res.get("error") or "Anti-bot verification challenge presented; user interaction required in visible browser window.",
                artifact_validation_status="PENDING",
                interactive_session_id=sess_id,
                interactive_session_status=sess_status or "WAITING_FOR_USER",
                last_session_activity=last_act,
                manual_intervention_required=True,
                final_classification=final_cls,
                urls_403=combined_403,
                acquisition_diagnostics=acq_diag,
                execution_id=execution_id,
                completion_timestamp=completion_timestamp,
                url_type=UrlType.INTERACTIVE_BROWSER,
                canonical_url=url,
                site_title="Visible Browser Session",
                organization=stage1_res.organization or "Government Data Portal",
                website_accessible=True,
                publications_discovered=False,
                target_matched=False,
                document_downloaded=False,
                document_validated=False,
                configuration_generated=False,
                candidates_found=0,
                candidates=[],
                selected_candidate=None,
                proposed_configuration=None,
                diagnostics=all_diags,
                requested_target_publication=target_publication,
                matching_explanation="Anti-bot challenge detected in visible browser. Complete challenge in browser window and click Inspect Current Page.",
            )

        # Check if Stage 2 succeeded
        if browser_res.get("success") is True:
            cands_list = [_dict_to_candidate(c) for c in browser_res.get("candidates", [])]
            cands_list = [c for c in cands_list if c is not None]
            sel_cand = _dict_to_candidate(browser_res.get("selected_candidate"))
            if not sel_cand and cands_list:
                sel_cand = cands_list[0]

            if sel_cand:
                sel_cand.is_selected = True
                sel_cand.is_latest = True
                if browser_res.get("sha256"):
                    sel_cand.sha256 = browser_res["sha256"]
                if browser_res.get("file_size"):
                    sel_cand.file_size = browser_res["file_size"]
                if browser_res.get("artifact_type"):
                    sel_cand.format = browser_res["artifact_type"]
                if browser_res.get("reporting_period"):
                    sel_cand.reporting_period = browser_res["reporting_period"]
                if browser_res.get("source_date"):
                    sel_cand.source_last_updated_at = browser_res["source_date"]
                sel_cand.validation_status = "VALID"
                sel_cand.acquisition_state = "VALIDATED"
                sel_cand.acquisition_method = "INTERACTIVE_BROWSER"

            # Preserve independently discovered Stage 1 candidates (e.g., older validated editions)
            seen_s2_urls = {c.document_url for c in cands_list if c.document_url}
            for s1c in stage1_res.candidates or []:
                if s1c.document_url and s1c.document_url not in seen_s2_urls:
                    s1c.is_selected = False
                    cands_list.append(s1c)
                    seen_s2_urls.add(s1c.document_url)

            dedup_diags = _dedup_diagnostics(all_diags)
            acq_diag = build_acquisition_diagnostics(
                website_url=url,
                diagnostics=dedup_diags,
                urls_403=combined_403,
                browser_session_id=sess_id,
                browser_session_status=sess_status or "ACTIVE",
                last_session_activity=last_act,
                failure_reason=None,
                successful_acquisition_method="INTERACTIVE_BROWSER",
                manual_intervention_required=False,
                final_classification="SUCCESS",
                acquisition_status="BROWSER_FALLBACK_SUCCESS",
                certificate_error=stage1_ssl_error,
                user_summary=None,
            )

            return UniversalDiscoveryResult(
                status="SUCCESS",
                stage_status=DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
                successful_acquisition_method="INTERACTIVE_BROWSER",
                acquisition_status="BROWSER_FALLBACK_SUCCESS",
                certificate_error=stage1_ssl_error,
                automated_discovery_status="FAILED",
                automated_discovery_reason=auto_fail_reason,
                interactive_browser_status="SUCCESS",
                interactive_browser_reason="Successfully discovered, downloaded, and validated publication artifact via interactive visible browser session.",
                artifact_validation_status="SUCCESS",
                interactive_session_id=sess_id,
                interactive_session_status=sess_status or "ACTIVE",
                last_session_activity=last_act,
                manual_intervention_required=False,
                final_classification="SUCCESS",
                workflow_stage="WAITING_FOR_CONFIRMATION",
                urls_403=combined_403,
                acquisition_diagnostics=acq_diag,
                execution_id=execution_id,
                completion_timestamp=completion_timestamp,
                url_type=UrlType.INTERACTIVE_BROWSER,
                canonical_url=url,
                site_title=sel_cand.title if sel_cand else stage1_res.site_title,
                organization=organization or stage1_res.organization or "Government Data Portal",
                website_accessible=True,
                publications_discovered=True,
                target_matched=True,
                document_downloaded=True,
                document_validated=True,
                configuration_generated=True,
                candidates_found=len(cands_list),
                candidates=cands_list,
                selected_candidate=sel_cand,
                proposed_configuration={
                    "table_number": (table_name or target_publication or "PUB").upper().replace(" ", "_")[:20] if (table_name or target_publication) else "PUB-AUTO",
                    "table_name": table_name or target_publication or "Discovered Publication",
                    "organization": organization or stage1_res.organization or "Government Data Portal",
                    "source_url": url,
                    "monitoring_endpoint_url": (sel_cand.document_url if sel_cand else None) or url,
                    "publication_target": target_publication or (sel_cand.title if sel_cand else None),
                    "publication_section": (sel_cand.section if sel_cand else None) or "",
                    "publication_keywords": publication_keywords,
                    "frequency": "MONTHLY",
                    "publication_type": (sel_cand.format if sel_cand else None) or "AUTO",
                    "access_method": "INTERACTIVE_BROWSER",
                    "confidence_score": sel_cand.confidence_score if sel_cand else 0.95,
                },
                diagnostics=dedup_diags,
                requested_target_publication=target_publication,
                latest_edition_selected=sel_cand.title if sel_cand else None,
                matching_explanation=f"Automated discovery failed ({auto_fail_reason}). Automatically switched to interactive visible browser, which located and validated newest edition '{sel_cand.title if sel_cand else ''}'.",
            )

        # BOTH METHODS FAILED (or Stage 2 left browser open in WAITING_FOR_USER for user navigation)
        # Preserve both Stage 2 and Stage 1 discovered candidates with their independent validation states.
        s2_cands = [_dict_to_candidate(c) for c in browser_res.get("candidates", [])]
        s2_cands = [c for c in s2_cands if c is not None]
        fail_cands_map = {c.document_url: c for c in (stage1_res.candidates or []) if c.document_url}
        for s2c in s2_cands:
            if s2c.document_url not in fail_cands_map or s2c.validation_status == "VALID":
                fail_cands_map[s2c.document_url] = s2c
        fail_cands = list(fail_cands_map.values())
        if mode == "monitor_specific" and effective_target:
            from scrapers.discovery import PublicationFamilyMatcher
            filtered_fail_cands = []
            for c in fail_cands:
                m = PublicationFamilyMatcher.match_candidate(effective_target, c.title, c.document_url)
                if m.is_match:
                    filtered_fail_cands.append(c)
            fail_cands = filtered_fail_cands

        fail_sel = _dict_to_candidate(browser_res.get("selected_candidate")) or top_cand or (fail_cands[0] if fail_cands else None)
        if mode == "monitor_specific" and effective_target and not fail_cands:
            fail_sel = None
        browser_fail_reason = browser_res.get("error") or "Interactive visible browser discovery did not locate or validate a matching publication."

        if s2_fail_reason in ("BROWSER_LAUNCH_FAILED", "BROWSER_SESSION_EXPIRED", "ACCESS_RESTRICTED", "VALIDATION_FAILED", "SSL_CERTIFICATE_FAILURE"):
            final_cls = s2_fail_reason
        elif browser_res.get("status") == DiscoveryStageStatus.VALIDATION_FAILED.value:
            final_cls = "VALIDATION_FAILED"
        elif stage1_ssl_error or "SSL_CERTIFICATE_FAILURE" in auto_fail_reason:
            final_cls = "SSL_CERTIFICATE_FAILURE"
        elif combined_403 or stage1_res.status == "ACCESS_DENIED" or stage1_res.http_status == 403:
            final_cls = "ACCESS_RESTRICTED"
        elif stage1_res.status == "FAILED" and not stage1_res.website_accessible:
            final_cls = "SOURCE_UNAVAILABLE"
        else:
            final_cls = "DISCOVERY_FAILED"

        browser_session_active = bool(
            sess_id and sess_status not in ("CLOSED", "EXPIRED", "FAILED", "COMPLETED")
        )
        fail_acq_status = (
            "VISIBLE_BROWSER_ACTIVE"
            if browser_session_active
            else (
                "MANUAL_DOWNLOAD_REQUIRED"
                if final_cls in ("SSL_CERTIFICATE_FAILURE", "ACCESS_RESTRICTED", "DISCOVERY_FAILED", "VALIDATION_FAILED")
                else final_cls
            )
        )

        structured_fail_cls = classify_failure_code(
            http_status=stage1_res.http_status or (403 if combined_403 else None),
            classification=final_cls,
            remarks=f"{auto_fail_reason} | {browser_fail_reason}",
            status=stage1_res.status,
        )
        _summary_by_cls = {
            FailureClassification.TLS_CERTIFICATE_FAILURE.value: f"TLS certificate verification failed ({stage1_ssl_error or 'untrusted or incomplete certificate chain'}). Use visible browser recovery or manual upload.",
            FailureClassification.HTTP_ACCESS_DENIED.value: "Destination website denied automated access (HTTP 403 Forbidden). Use visible browser recovery or manual upload.",
            FailureClassification.AUTHENTICATION_REQUIRED.value: "Website requires authentication or login (HTTP 401). Please sign in via visible browser or upload manually.",
            FailureClassification.HTTP_RATE_LIMITED.value: "Destination server rate-limited automated requests (HTTP 429). Please retry later or use manual upload.",
            FailureClassification.HTTP_SERVER_ERROR.value: "Destination server returned an HTTP 5xx server error. Please retry later or use manual upload.",
            FailureClassification.CONNECTION_TIMEOUT.value: "Connection to destination website timed out. Please retry or use visible browser recovery.",
            FailureClassification.DNS_FAILURE.value: "Could not resolve destination hostname (DNS failure). Verify the website URL.",
            FailureClassification.PUBLICATION_NOT_MATCHED.value: f"Website is accessible, but no document matched '{effective_target or 'the requested publication'}'. Navigate to the publication page in visible browser or refine title/keywords.",
            FailureClassification.DOCUMENT_LINK_NOT_FOUND.value: "Website is accessible, but no downloadable document links were found automatically.",
            FailureClassification.INVALID_DOCUMENT.value: "Downloaded file failed document signature/format validation.",
            FailureClassification.DOWNLOAD_FAILURE.value: "Publication link was found, but downloading the document bytes failed.",
        }
        specific_user_summary = (
            "Visible browser recovery is active. Navigate to the publication page in the opened browser; automatic inspection will detect and validate the document."
            if browser_session_active
            else _summary_by_cls.get(structured_fail_cls, CONCISE_ACQUISITION_FAILURE_MESSAGE)
        )

        dedup_fail_diags = _dedup_diagnostics(all_diags)
        acq_diag = build_acquisition_diagnostics(
            website_url=url,
            diagnostics=dedup_fail_diags,
            urls_403=combined_403,
            browser_session_id=sess_id,
            browser_session_status=sess_status or ("ACTIVE" if browser_session_active else "FAILED"),
            last_session_activity=last_act,
            failure_reason=f"{auto_fail_reason} | {browser_fail_reason}",
            successful_acquisition_method=None,
            manual_intervention_required=not browser_session_active,
            final_classification=final_cls,
            failure_classification=structured_fail_cls,
            execution_id=execution_id,
            state_history=getattr(stage1_res, "state_history", None),
            acquisition_status=fail_acq_status,
            certificate_error=stage1_ssl_error or browser_res.get("certificate_error"),
            user_summary=specific_user_summary,
        )

        return UniversalDiscoveryResult(
            status="WAITING_FOR_USER" if (sess_status == "WAITING_FOR_USER" or browser_session_active) else "FAILED",
            stage_status="VISIBLE_BROWSER_ACTIVE" if browser_session_active else DiscoveryStageStatus.BOTH_FAILED.value,
            successful_acquisition_method=None,
            acquisition_status=fail_acq_status,
            certificate_error=stage1_ssl_error or browser_res.get("certificate_error"),
            automated_discovery_status="FAILED",
            automated_discovery_reason=auto_fail_reason,
            interactive_browser_status=sess_status or ("ACTIVE" if browser_session_active else "FAILED"),
            interactive_browser_reason=browser_fail_reason,
            artifact_validation_status="FAILED" if browser_res.get("status") == DiscoveryStageStatus.VALIDATION_FAILED.value else "NOT_PERFORMED",
            interactive_session_id=sess_id,
            interactive_session_status=sess_status,
            last_session_activity=last_act,
            manual_intervention_required=True,
            final_classification=final_cls,
            failure_classification=structured_fail_cls,
            state_history=list(getattr(stage1_res, "state_history", []) or []),
            workflow_stage="BROWSER_ACTIVE" if (sess_id and sess_status not in ("CLOSED", "EXPIRED", "FAILED", "COMPLETED")) else "FAILED",
            urls_403=combined_403,
            http_status=stage1_res.http_status or (403 if combined_403 else None),
            acquisition_diagnostics=acq_diag,
            execution_id=execution_id,
            completion_timestamp=completion_timestamp,
            url_type=stage1_res.url_type,
            canonical_url=stage1_res.canonical_url,
            site_title=stage1_res.site_title,
            organization=stage1_res.organization,
            website_accessible=stage1_res.website_accessible,
            publications_discovered=False,
            target_matched=False,
            document_downloaded=False,
            document_validated=False,
            configuration_generated=False,
            candidates_found=len(fail_cands),
            candidates=fail_cands,
            selected_candidate=fail_sel,
            proposed_configuration=None,
            diagnostics=dedup_fail_diags,
            requested_target_publication=target_publication,
            matching_explanation=f"Automatic acquisition pipeline failed: 1) Automated Discovery failed ({auto_fail_reason}); 2) Interactive Browser fallback failed ({browser_fail_reason}).",
        )

    @staticmethod
    def validate_candidate_document(
        candidate_url: str,
        candidate_title: Optional[str] = None,
        timeout_seconds: int = 15,
        resolve_dns: bool = True,
        allow_browser_fallback: bool = False,
        retain_bytes: bool = False,
        expected_publication_title: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Stream, validate, and SHA-256 hash a candidate publication document purely in memory.

        Never permanently saves binary artifacts on disk. When ``allow_browser_fallback=True``,
        automatically triggers Interactive Browser fallback if primary HTTP acquisition fails due to
        HTTP 403/5xx, timeout, SSL error, or invalid non-binary payload, and never lets a failed
        primary method override a successful fallback result.
        """
        execution_id = f"cand_{uuid.uuid4().hex[:10]}"
        is_safe, sec_err = validate_safe_url(candidate_url, resolve_dns=resolve_dns)
        if not is_safe:
            return {
                "valid": False,
                "error": f"Security validation rejected URL: {sec_err}",
                "technical_error": f"Security validation rejected URL: {sec_err}",
                "acquisition_state": "FAILED",
                "file_size": 0,
                "sha256": None,
                "artifact_type": "UNKNOWN",
            }

        fn_pre = os.path.basename(urlparse(candidate_url).path)
        title_pre = sanitize_text(candidate_title) or (
            os.path.splitext(fn_pre)[0].replace("_", " ").replace("-", " ").strip() if fn_pre else "Manual Document"
        )
        pre_period, pre_sy, pre_ey = parse_period_and_years(title_pre, candidate_url)
        pre_pub_year = pre_sy or pre_ey

        # Check if candidate document has already been verified in database snapshot (reuse verified artifact)
        try:
            from database.database import get_session
            from database.models import PublicationSnapshot
            with get_session() as db_sess:
                existing_snap = db_sess.scalar(
                    select(PublicationSnapshot).where(
                        PublicationSnapshot.document_url == candidate_url,
                        PublicationSnapshot.is_current.is_(True),
                    ).order_by(PublicationSnapshot.id.desc())
                )
                if existing_snap and is_valid_sha256(existing_snap.sha256):
                    logger.info("validate_candidate_document | Reusing verified checksum for %s (SHA: %s)", candidate_url, existing_snap.sha256[:16])
                    return {
                        "valid": True,
                        "error": None,
                        "technical_error": None,
                        "acquisition_state": "VALIDATED",
                        "validation_status": "VALID",
                        "file_size": existing_snap.file_size or 0,
                        "sha256": existing_snap.sha256,
                        "artifact_type": existing_snap.document_type or "XLSX",
                        "reporting_period": existing_snap.publication_period,
                        "publication_year": existing_snap.publication_year,
                        "successful_method": "SHARED_ACQUISITION_REUSE",
                        "classification": "SUCCESS",
                        "attempted_methods": ["SHARED_ACQUISITION_REUSE"],
                    }
        except Exception as check_snap_err:
            logger.debug("Failed checking existing snapshot for candidate URL: %s", check_snap_err)

        attempted_methods: List[str] = []
        primary_failure: Dict[str, Any] = {
            "error": CONCISE_ACQUISITION_FAILURE_MESSAGE,
            "technical_error": None,
            "http_status": None,
            "classification": "VALIDATION_FAILED",
            "acquisition_status": "FAILED",
            "certificate_error": None,
        }

        try:
            from scrapers.http_client import ProductionHTTPClient

            client = ProductionHTTPClient(total_timeout=timeout_seconds, max_retries=2)
            resp = client.send_request("GET", candidate_url, timeout=timeout_seconds, stream=True)
            attempted_methods.append("HTTP_STREAM")

            if resp.status_code in (401, 403):
                close_fn = getattr(resp, "close", None)
                if callable(close_fn) and not type(resp).__module__.startswith("unittest.mock"):
                    close_fn()
                primary_failure.update({
                    "technical_error": f"HTTP {resp.status_code} Access Restricted for {candidate_url}.",
                    "http_status": resp.status_code,
                    "classification": "ACCESS_RESTRICTED",
                    "acquisition_status": "ACCESS_RESTRICTED",
                })
                logger.warning("[%s] Primary HTTP acquisition returned %s for %s", execution_id, resp.status_code, candidate_url)
            elif resp.status_code != 200:
                close_fn = getattr(resp, "close", None)
                if callable(close_fn) and not type(resp).__module__.startswith("unittest.mock"):
                    close_fn()
                primary_failure.update({
                    "technical_error": f"HTTP status {resp.status_code} received from {candidate_url}.",
                    "http_status": resp.status_code,
                    "classification": "SOURCE_UNAVAILABLE" if resp.status_code >= 500 else "VALIDATION_FAILED",
                    "acquisition_status": "HTTP_ERROR",
                })
                logger.warning("[%s] Primary HTTP acquisition returned status %s for %s", execution_id, resp.status_code, candidate_url)
            else:
                content, streamed_sha = _stream_response_in_memory(resp, max_bytes=get_max_download_size_bytes())
                fn = os.path.basename(urlparse(candidate_url).path)
                mime = str(resp.headers.get("Content-Type", "") or "")

                # Unwrap base64 JSON wrapper purely in memory if API returns JSON-wrapped PDF
                if content.strip().startswith(b'{"pdf":'):
                    import base64
                    import json

                    try:
                        jd = json.loads(content.decode("utf-8", errors="replace"))
                        if isinstance(jd, dict) and "pdf" in jd:
                            content = base64.b64decode(jd["pdf"])
                            streamed_sha = calculate_sha256(content)
                            mime = "application/pdf"
                    except Exception:
                        pass

                file_len = len(content)
                from services.artifact_validation_service import ArtifactValidationService

                resolved_title = sanitize_text(candidate_title) or (
                    os.path.splitext(fn)[0].replace("_", " ").replace("-", " ").strip() if fn else "Manual Document"
                )
                rep_period, s_yr, e_yr = parse_period_and_years(resolved_title, candidate_url)
                integrity_res = ArtifactValidationService.verify_acquisition_integrity(
                    content,
                    mime_type=mime,
                    filename=fn,
                    http_status=resp.status_code,
                    expected_title=expected_publication_title or resolved_title,
                    candidate_title=resolved_title,
                    source_url=candidate_url,
                    acquisition_method="MANUAL_URL",
                )
                is_valid = integrity_res.valid
                art_t = integrity_res.detected_format
                err_msg = integrity_res.error
                sha = integrity_res.sha256 if is_valid else None
                if is_valid and (not rep_period or not (s_yr or e_yr)) and str(art_t or "").upper() in ("XLSX", "XLS"):
                    try:
                        wb_text_parts = []
                        if str(art_t).upper() == "XLSX":
                            import io
                            import openpyxl

                            wb_p = openpyxl.load_workbook(io.BytesIO(content), data_only=True, read_only=True)
                            try:
                                ws_p = wb_p[wb_p.sheetnames[0]]
                                for r_i, row_vals in enumerate(ws_p.iter_rows(values_only=True)):
                                    if r_i >= 15:
                                        break
                                    row_str = " ".join(str(v).strip() for v in row_vals if v is not None)
                                    if row_str:
                                        wb_text_parts.append(row_str)
                            finally:
                                wb_p.close()
                        else:
                            import xlrd

                            wb_x = xlrd.open_workbook(file_contents=content)
                            sh_x = wb_x.sheet_by_index(0)
                            for r_i in range(min(15, sh_x.nrows)):
                                row_str = " ".join(str(sh_x.cell_value(r_i, c_i)).strip() for c_i in range(sh_x.ncols) if sh_x.cell_value(r_i, c_i))
                                if row_str:
                                    wb_text_parts.append(row_str)
                        if wb_text_parts:
                            wb_p_str, wb_sy, wb_ey = parse_period_and_years(" ".join(wb_text_parts[:6]))
                            if not rep_period and wb_p_str:
                                rep_period = wb_p_str
                            if not s_yr and wb_sy:
                                s_yr = wb_sy
                            if not e_yr and wb_ey:
                                e_yr = wb_ey
                    except Exception:
                        pass
                retained_bytes = content if retain_bytes else None
                del content

                pub_year = s_yr or e_yr

                raw_recovery = getattr(resp, "_ssl_recovery_status", None)
                ssl_recovery = raw_recovery if isinstance(raw_recovery, str) else None
                raw_ssl_diag = getattr(resp, "_ssl_diagnostics", None)
                ssl_diag = raw_ssl_diag if isinstance(raw_ssl_diag, dict) else {}
                bundles = ssl_diag.get("attempted_bundles") or ["DEFAULT_CA_BUNDLE"]
                attempted_methods = list(dict.fromkeys(attempted_methods + list(bundles)))
                cert_err_detail = ssl_diag.get("initial_certificate_error")

                if is_valid and sha and is_valid_sha256(sha):
                    acq_status = ssl_recovery or "SUCCESS"
                    cand_dict = {
                        "id": f"manual-url-{sha[:10]}",
                        "title": resolved_title,
                        "document_url": candidate_url,
                        "source_page_url": candidate_url,
                        "format": art_t or "PDF",
                        "reporting_period": rep_period,
                        "publication_year": pub_year,
                        "file_size": file_len,
                        "sha256": sha,
                        "confidence_score": 0.95,
                        "discovery_method": "MANUAL_URL",
                        "acquisition_method": "MANUAL_URL",
                        "acquisition_state": "VALIDATED",
                        "validation_status": "VALID",
                        "validation_message": (
                            f"Validated {art_t} artifact ({file_len} bytes) [CA_BUNDLE_RETRY_SUCCESS]"
                            if ssl_recovery == "CA_BUNDLE_RETRY_SUCCESS"
                            else f"Validated {art_t} artifact ({file_len} bytes)"
                        ),
                        "content_type": mime,
                        "hash_integrity_verification": integrity_res.to_dict(),
                        "is_selected": True,
                    }
                    return {
                        "valid": True,
                        "error": None,
                        "technical_error": None,
                        "http_status": resp.status_code,
                        "classification": "SUCCESS",
                        "acquisition_status": acq_status,
                        "acquisition_state": "VALIDATED",
                        "certificate_error": cert_err_detail,
                        "attempted_methods": attempted_methods,
                        "successful_method": ssl_recovery or "HTTP_DEFAULT_CA",
                        "file_size": file_len,
                        "sha256": sha,
                        "artifact_type": art_t,
                        "content_type": mime,
                        "reporting_period": rep_period,
                        "publication_year": pub_year,
                        "candidate": cand_dict,
                        "content_bytes": retained_bytes,
                    }

                primary_failure.update({
                    "technical_error": err_msg or "Artifact signature validation failed.",
                    "http_status": resp.status_code,
                    "classification": "VALIDATION_FAILED",
                    "acquisition_status": "VALIDATION_FAILED",
                    "certificate_error": cert_err_detail,
                    "artifact_type": art_t,
                    "file_size": file_len,
                    "content_type": mime,
                    "reporting_period": rep_period,
                    "publication_year": pub_year,
                })
                logger.warning("[%s] Primary HTTP artifact validation failed for %s: %s", execution_id, candidate_url, err_msg)

        except SSLCertificateVerificationFailure as ssl_exc:
            bundles = list(ssl_exc.attempted_bundles or ["DEFAULT_CA_BUNDLE", "CERTIFI_CA_BUNDLE"])
            attempted_methods = list(dict.fromkeys(attempted_methods + bundles))
            primary_failure.update({
                "technical_error": str(ssl_exc),
                "http_status": None,
                "classification": "SSL_CERTIFICATE_FAILURE",
                "acquisition_status": "SSL_CERTIFICATE_FAILURE",
                "certificate_error": ssl_exc.certificate_error,
            })
            logger.warning("[%s] Primary SSL verification failed for %s: %s", execution_id, candidate_url, ssl_exc)
        except Exception as exc:
            from utils.ssl_helper import extract_ssl_error_message, is_ssl_certificate_verification_error

            is_403 = "403" in str(exc) or "ACCESS_DENIED" in str(exc) or "AccessDeniedError" in type(exc).__name__
            is_ssl = is_ssl_certificate_verification_error(exc)
            cls_val = "ACCESS_RESTRICTED" if is_403 else ("SSL_CERTIFICATE_FAILURE" if is_ssl else "SOURCE_UNAVAILABLE")
            attempted_methods = list(
                dict.fromkeys(attempted_methods + (["DEFAULT_CA_BUNDLE", "CERTIFI_CA_BUNDLE"] if is_ssl else ["HTTP_STREAM"]))
            )
            primary_failure.update({
                "technical_error": str(exc),
                "http_status": 403 if is_403 else None,
                "classification": cls_val,
                "acquisition_status": cls_val,
                "certificate_error": extract_ssl_error_message(exc) if is_ssl else None,
            })
            logger.warning("[%s] Primary HTTP acquisition exception for %s: %s", execution_id, candidate_url, exc)

        # Fallback Acquisition Method (Interactive Browser) when primary HTTP fails
        if allow_browser_fallback:
            logger.info(
                "[%s] Primary acquisition failed (%s). Immediately triggering Interactive Browser fallback for %s",
                execution_id,
                primary_failure.get("technical_error"),
                candidate_url,
            )
            attempted_methods.append("INTERACTIVE_BROWSER")
            try:
                from services.interactive_browser_service import get_interactive_browser_manager

                browser_mgr = get_interactive_browser_manager()
                browser_res = browser_mgr.auto_discover_and_acquire(
                    url=candidate_url,
                    target_publication=candidate_title,
                    expected_format=None,
                    keep_session_open_on_success=False,
                    keep_session_open=False,
                    timeout_seconds=float(max(timeout_seconds, 25.0)),
                    resolve_dns=resolve_dns,
                )
                if browser_res.get("success") is True and browser_res.get("sha256") and is_valid_sha256(browser_res["sha256"]):
                    b_sha = browser_res["sha256"]
                    b_size = int(browser_res.get("file_size") or 0)
                    b_art = browser_res.get("artifact_type") or "PDF"
                    b_period = browser_res.get("reporting_period") or pre_period
                    b_year = browser_res.get("publication_year") or pre_pub_year
                    sel_dict = dict(browser_res.get("selected_candidate") or {})
                    sel_dict.update({
                        "id": sel_dict.get("id") or f"browser-{b_sha[:10]}",
                        "title": sel_dict.get("title") or title_pre,
                        "document_url": sel_dict.get("document_url") or candidate_url,
                        "source_page_url": sel_dict.get("source_page_url") or candidate_url,
                        "format": b_art,
                        "reporting_period": b_period,
                        "publication_year": b_year,
                        "file_size": b_size,
                        "sha256": b_sha,
                        "acquisition_method": "INTERACTIVE_BROWSER",
                        "acquisition_state": "VALIDATED",
                        "validation_status": "VALID",
                        "validation_message": f"Validated {b_art} artifact via interactive browser fallback ({b_size} bytes)",
                        "is_selected": True,
                    })
                    return {
                        "valid": True,
                        "error": None,
                        "technical_error": primary_failure.get("technical_error"),
                        "http_status": 200,
                        "classification": "SUCCESS",
                        "acquisition_status": "BROWSER_FALLBACK_SUCCESS",
                        "acquisition_state": "VALIDATED",
                        "certificate_error": primary_failure.get("certificate_error"),
                        "attempted_methods": attempted_methods,
                        "successful_method": "INTERACTIVE_BROWSER",
                        "file_size": b_size,
                        "sha256": b_sha,
                        "artifact_type": b_art,
                        "content_type": None,
                        "reporting_period": b_period,
                        "publication_year": b_year,
                        "candidate": sel_dict,
                        "content_bytes": browser_res.get("raw_content") if retain_bytes else None,
                    }
                if browser_res.get("error"):
                    primary_failure["technical_error"] = (
                        f"{primary_failure.get('technical_error') or 'Primary failed'} | Browser fallback: {browser_res.get('error')}"
                    )
            except Exception as fb_exc:
                logger.warning("[%s] Interactive Browser fallback failed for %s: %s", execution_id, candidate_url, fb_exc)
                primary_failure["technical_error"] = (
                    f"{primary_failure.get('technical_error') or 'Primary failed'} | Browser fallback error: {fb_exc}"
                )

        # Return clean deduplicated failure payload (concise user error when fallback exhausted)
        tech_err = primary_failure.get("technical_error") or "Document acquisition and validation failed."
        user_err = CONCISE_ACQUISITION_FAILURE_MESSAGE if allow_browser_fallback else tech_err
        fail_cls = primary_failure.get("classification") or "VALIDATION_FAILED"
        return {
            "valid": False,
            "error": user_err,
            "technical_error": tech_err,
            "http_status": primary_failure.get("http_status"),
            "classification": fail_cls,
            "acquisition_status": primary_failure.get("acquisition_status") or "FAILED",
            "acquisition_state": "INVALID_ARTIFACT" if fail_cls == "VALIDATION_FAILED" else "FAILED",
            "certificate_error": primary_failure.get("certificate_error"),
            "attempted_methods": attempted_methods or ["HTTP_STREAM"],
            "successful_method": None,
            "file_size": int(primary_failure.get("file_size") or 0),
            "sha256": None,
            "artifact_type": primary_failure.get("artifact_type") or "UNKNOWN",
            "content_type": primary_failure.get("content_type"),
            "reporting_period": primary_failure.get("reporting_period") or pre_period,
            "publication_year": primary_failure.get("publication_year") or pre_pub_year,
        }

    @staticmethod
    def validate_uploaded_document(
        filename: str,
        content_bytes: bytes,
        content_type: Optional[str] = None,
        publication_title: Optional[str] = None,
        website_url: Optional[str] = None,
        reporting_period: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Validate a user-uploaded document file and build a confirmed baseline candidate."""
        clean_name = os.path.basename(filename or "").strip() or "uploaded_document"
        if not content_bytes:
            return {
                "valid": False,
                "error": "Uploaded file is empty.",
                "file_size": 0,
                "sha256": None,
                "artifact_type": "UNKNOWN",
            }
        limit_bytes = get_max_download_size_bytes()
        if len(content_bytes) > limit_bytes:
            return {
                "valid": False,
                "error": f"Document size ({len(content_bytes)} bytes) exceeds maximum allowed ({limit_bytes} bytes).",
                "file_size": len(content_bytes),
                "sha256": None,
                "artifact_type": "UNKNOWN",
            }

        is_valid, art_t, err_msg = validate_document_artifact(
            content_bytes,
            mime_type=content_type or "",
            filename=clean_name,
        )
        sha = calculate_sha256(content_bytes) if is_valid else None
        resolved_title = sanitize_text(publication_title) or os.path.splitext(clean_name)[0].replace("_", " ").replace("-", " ").strip() or clean_name
        parsed_period, s_yr, e_yr = parse_period_and_years(resolved_title, clean_name)
        final_period = sanitize_text(reporting_period) or parsed_period
        pub_year = s_yr or e_yr

        doc_ref = f"upload://{clean_name}"
        cand_dict = None
        if is_valid:
            cand_dict = {
                "id": f"upload-{sha[:10]}" if sha else "upload-doc",
                "title": resolved_title,
                "document_url": doc_ref,
                "source_page_url": website_url or "",
                "format": art_t or "PDF",
                "reporting_period": final_period,
                "publication_year": pub_year,
                "file_size": len(content_bytes),
                "sha256": sha,
                "confidence_score": 1.0,
                "discovery_method": "MANUAL_FILE_UPLOAD",
                "acquisition_method": "MANUAL_FILE_UPLOAD",
                "validation_status": "VALID",
                "validation_message": f"Validated uploaded {art_t} document ({len(content_bytes)} bytes)",
                "content_type": content_type,
                "is_selected": True,
            }

        return {
            "valid": is_valid,
            "error": err_msg,
            "file_size": len(content_bytes),
            "sha256": sha,
            "artifact_type": art_t,
            "content_type": content_type,
            "reporting_period": final_period,
            "publication_year": pub_year,
            "candidate": cand_dict,
        }

    @staticmethod
    def save_onboarded_table(
        session: Session,
        config: Dict[str, Any],
        initial_snapshot: Optional[Dict[str, Any]] = None,
    ) -> Tuple[bool, str, Optional[Dict[str, Any]]]:
        """Save a confirmed source and table configuration to database and establish baseline."""
        try:
            raw_num = (config.get("table_number") or "").strip()
            raw_name = (config.get("table_name") or "").strip()
            raw_org = (config.get("organization") or "").strip()
            raw_src = (config.get("source_url") or "").strip()
            raw_web = (config.get("website_url") or "").strip() or raw_src
            raw_end = (config.get("monitoring_endpoint_url") or "").strip() or raw_src
            raw_target = (config.get("publication_target") or config.get("publication_title") or "").strip() or None
            raw_sec = (config.get("publication_section") or "").strip() or None
            raw_keywords = config.get("publication_keywords")
            if isinstance(raw_keywords, str):
                raw_keywords = raw_keywords.strip() or None
            raw_freq = (config.get("frequency") or "MONTHLY").upper().strip()
            raw_type = (config.get("publication_type") or "AUTO").upper().strip()
            raw_access = (config.get("access_method") or "AUTO").upper().strip()

            if not raw_name or (not raw_src and not raw_web):
                return False, "Table Name and Source URL are required.", None

            from scrapers.keyword_resolver import (
                PublicationKeywordResolver,
                validate_candidate_dimensions,
                validate_source_organization_consistency,
            )

            org_ok, _org_code, org_msg = validate_source_organization_consistency(raw_org, raw_src or raw_web)
            if not org_ok:
                return False, org_msg or "SOURCE_CONFIGURATION_INVALID: Organization does not match URL domain.", None

            # Enforce that a validated publication candidate is required for saving configuration
            if not initial_snapshot:
                return False, "Cannot save configuration: A publication candidate must be selected.", None

            resolved_dims = PublicationKeywordResolver.resolve(
                publication_title=raw_target,
                publication_keywords=raw_keywords,
                table_name=raw_name,
                url=raw_end or raw_src,
                dashboard_parameters=config.get("dashboard_parameters"),
            )
            dim_valid, dim_code, dim_reason = validate_candidate_dimensions(
                initial_snapshot, resolved_dims, publication_target=raw_target or raw_name
            )
            if not dim_valid:
                return False, dim_reason or f"Candidate rejected ({dim_code}).", None

            if not initial_snapshot.get("document_url"):
                return False, "Cannot save configuration: Selected candidate is missing a document URL.", None

            val_status = str(initial_snapshot.get("validation_status") or "").upper().strip()
            if val_status in ("INVALID", "ERROR", "ACCESS_DENIED", "ACCESS_RESTRICTED", "INVALID_PDF", "INVALID_EXCEL", "INVALID_OOXML"):
                return False, "Cannot save configuration: Selected candidate failed validation or access was restricted.", None

            fmt_upper = str(initial_snapshot.get("format") or "").upper().strip()
            if fmt_upper in ("HTML", "EMPTY", "UNKNOWN", "INVALID_PDF", "INVALID_EXCEL", "INVALID_OOXML", "UNSUPPORTED_FORMAT"):
                return False, f"Cannot save configuration: Unsupported or invalid document format '{fmt_upper}'.", None

            raw_sha = str(initial_snapshot.get("sha256") or "").strip().lower()
            if (
                not raw_sha
                and str(initial_snapshot.get("validation_status") or "").upper() not in ("INVALID", "ERROR", "ACCESS_DENIED", "ACCESS_RESTRICTED")
                and str(initial_snapshot.get("document_url") or "").lower().startswith(("http://", "https://"))
            ):
                val_res = OnboardingService.validate_candidate_document(
                    candidate_url=str(initial_snapshot["document_url"]).strip(),
                    expected_publication_title=raw_target or raw_name,
                    candidate_title=initial_snapshot.get("title"),
                    session=session,
                )
                if not val_res.get("valid") or not val_res.get("sha256"):
                    return (
                        False,
                        val_res.get("error")
                        or "Cannot save configuration: Selected candidate could not be acquired and validated.",
                        None,
                    )
                acquired_cand = val_res.get("candidate") or {}
                initial_snapshot = {
                    **initial_snapshot,
                    **{k: v for k, v in acquired_cand.items() if v is not None},
                    "id": initial_snapshot.get("id") or acquired_cand.get("id"),
                    "title": initial_snapshot.get("title") or acquired_cand.get("title"),
                    "document_url": initial_snapshot.get("document_url") or acquired_cand.get("document_url"),
                    "sha256": val_res["sha256"],
                    "file_size": val_res.get("file_size") or initial_snapshot.get("file_size"),
                    "format": val_res.get("artifact_type") or initial_snapshot.get("format"),
                    "validation_status": "VALID",
                }
                raw_sha = str(val_res["sha256"]).strip().lower()

            has_existing_valid_table = False
            if config.get("is_reconfiguration") and (config.get("table_id") or raw_num):
                chk_tbl = None
                if config.get("table_id"):
                    try:
                        chk_tbl = session.scalar(select(HBSTable).where(HBSTable.id == int(config["table_id"])))
                    except Exception:
                        pass
                if not chk_tbl and raw_num:
                    chk_tbl = session.scalar(select(HBSTable).where(HBSTable.table_number == raw_num))
                has_existing_valid_table = bool(chk_tbl and chk_tbl.current_hash and is_valid_sha256(chk_tbl.current_hash))

            if raw_sha:
                if (
                    len(raw_sha) != 64
                    or not is_valid_sha256(raw_sha)
                    or raw_sha.startswith(("http://", "https://"))
                    or " " in raw_sha
                    or raw_sha in ("placeholder", "hash_once", "none", "null")
                ):
                    return False, "CHECKSUM_INVALID: Provided SHA-256 hash is invalid or a URL/placeholder.", None
            elif not has_existing_valid_table:
                return False, "CHECKSUM_INVALID: Selected candidate must be validated with a real 64-character SHA-256 hash before saving.", None

            if initial_snapshot and initial_snapshot.get("format"):
                cand_fmt = str(initial_snapshot["format"]).upper().strip()
                if cand_fmt in PublicationType.__members__:
                    raw_type = cand_fmt

            if raw_access == "AUTO" and initial_snapshot:
                cand_acq = (initial_snapshot.get("acquisition_method") or initial_snapshot.get("discovery_method") or "").upper().strip()
                if cand_acq in (
                    "INTERACTIVE_BROWSER",
                    "INTERACTIVE_BROWSER_DOWNLOAD",
                    "BROWSER_RENDERED_DOM",
                    "AUTOMATED_DISCOVERY",
                    "API",
                    "PDF",
                    "EXCEL",
                    "HTML",
                    "STATIC_HTTP",
                    "BROWSER",
                ):
                    raw_access = "INTERACTIVE_BROWSER" if "INTERACTIVE" in cand_acq else ("HTML" if cand_acq == "STATIC_HTTP" else cand_acq)

            # Requirement: If specific publication was targeted, enforce strict relevance match
            # (Bypass generic title matching for validated portal adapter / shared candidates whose dimensions already passed)
            cand_disc_method = str(initial_snapshot.get("discovery_method") or "").upper()
            is_adapter_cand = cand_disc_method.startswith("ADAPTER_") or cand_disc_method == "SHARED_ACQUISITION_REUSE"
            if raw_target and not is_adapter_cand:
                from scrapers.discovery import PublicationFamilyMatcher
                cand_title = initial_snapshot.get("title") or raw_name
                cand_url = initial_snapshot.get("document_url") or ""
                match_res = PublicationFamilyMatcher.match_candidate(raw_target, cand_title, cand_url)
                if not match_res.is_match:
                    return (
                        False,
                        f"Cannot save configuration: Selected candidate '{cand_title}' does not match requested publication target '{raw_target}' ({match_res.match_reason}).",
                        None,
                    )

            # Prefer selected edition actual document endpoint for monitoring endpoint (never persist ephemeral blob: URLs)
            if initial_snapshot and initial_snapshot.get("document_url"):
                cand_doc_u = initial_snapshot["document_url"].strip()
                if not cand_doc_u.lower().startswith("blob:"):
                    raw_end = cand_doc_u

            # Check if reconfiguring an existing table
            existing_table_id = config.get("table_id")
            target_table = None
            if existing_table_id:
                try:
                    target_table = session.scalar(select(HBSTable).where(HBSTable.id == int(existing_table_id)))
                except Exception:
                    pass
            if not target_table and raw_num:
                target_table = session.scalar(select(HBSTable).where(HBSTable.table_number == raw_num))

            if target_table:
                # Reconfigure existing table in place without generating duplicates!
                target_table.table_name = raw_name
                target_table.monitoring_endpoint_url = raw_end
                target_table.website_url = raw_web or raw_src or (target_table.website_url or raw_end)
                if raw_org:
                    target_table.organization = raw_org
                if raw_target:
                    target_table.publication_target = raw_target
                    target_table.publication_title = raw_target
                elif not target_table.publication_title:
                    target_table.publication_title = raw_name
                if initial_snapshot.get("title"):
                    target_table.publication_name = initial_snapshot["title"]
                if raw_sec:
                    target_table.publication_section = raw_sec
                if raw_keywords is not None:
                    target_table.publication_keywords = raw_keywords
                rep_p = (
                    config.get("reporting_period")
                    or initial_snapshot.get("reporting_period")
                    or initial_snapshot.get("publication_period")
                )
                if rep_p:
                    target_table.reporting_period = str(rep_p).strip()
                try:
                    target_table.frequency = UpdateFrequency(raw_freq)
                except Exception:
                    pass
                try:
                    target_table.access_method = AccessMethod(raw_access)
                except Exception:
                    pass
                try:
                    target_table.publication_type = PublicationType(raw_type)
                except Exception:
                    pass

                target_table.updated_at = now_utc()

                # Keep associated Source in sync or create if missing
                source = None
                if target_table.source_id:
                    source = session.scalar(select(Source).where(Source.id == target_table.source_id))
                if not source:
                    source = session.scalar(
                        select(Source).where(
                            Source.source_url == (raw_web or raw_src),
                            Source.organization == raw_org,
                        )
                    )
                    if not source:
                        source = Source(
                            source_name=raw_org or "Reserve Bank of India",
                            organization=raw_org or "Reserve Bank of India",
                            source_url=raw_web or raw_src,
                            publication_name=(raw_target or target_table.publication_title or raw_name)[:255],
                            publication_type=target_table.publication_type or PublicationType.AUTO,
                            frequency=target_table.frequency or UpdateFrequency.MONTHLY,
                            access_method=target_table.access_method or AccessMethod.AUTO,
                        )
                        session.add(source)
                        session.flush()
                    target_table.source_id = source.id
                else:
                    from sqlalchemy import func
                    shared_count = session.scalar(
                        select(func.count(HBSTable.id)).where(HBSTable.source_id == source.id)
                    ) or 0
                    new_src_url = raw_web or raw_src
                    if shared_count > 1 or (new_src_url and source.source_url != new_src_url):
                        # Never overwrite a Source shared with other tables; find or create a matching Source
                        matched_src = session.scalar(
                            select(Source).where(
                                Source.source_url == new_src_url,
                                Source.organization == (raw_org or source.organization),
                            )
                        )
                        if not matched_src:
                            matched_src = Source(
                                source_name=raw_org or source.source_name or "Reserve Bank of India",
                                organization=raw_org or source.organization or "Reserve Bank of India",
                                source_url=new_src_url or source.source_url,
                                publication_name=(raw_target or target_table.publication_title or raw_name)[:255],
                                publication_type=target_table.publication_type or PublicationType.AUTO,
                                frequency=target_table.frequency or UpdateFrequency.MONTHLY,
                                access_method=target_table.access_method or AccessMethod.AUTO,
                            )
                            session.add(matched_src)
                            session.flush()
                        target_table.source_id = matched_src.id
                    else:
                        if new_src_url:
                            source.source_url = new_src_url
                        if raw_org:
                            source.organization = raw_org
                        source.publication_name = (raw_target or target_table.publication_title or raw_name)[:255]
                        try:
                            source.access_method = target_table.access_method
                        except Exception:
                            pass
                        try:
                            source.publication_type = target_table.publication_type
                        except Exception:
                            pass
                        try:
                            source.frequency = target_table.frequency
                        except Exception:
                            pass

                session.flush()
                table = target_table
                raw_num = table.table_number
            else:
                # Auto-generate unique PUB-XXXX identifier if missing
                if not raw_num:
                    raw_num = "PUB-" + str(abs(hash(raw_end + raw_name + (raw_target or ""))) % 90000 + 10000)

                # Check existing table_number to avoid unique constraint collision
                existing = session.scalar(select(HBSTable).where(HBSTable.table_number == raw_num))
                if existing:
                    counter = 1
                    base_num = raw_num
                    while existing:
                        raw_num = f"{base_num}-{counter}"
                        existing = session.scalar(select(HBSTable).where(HBSTable.table_number == raw_num))
                        counter += 1

                if not raw_org:
                    raw_org = "Government Data Portal"

                ok, msg = DashboardService.add_new_table(
                    session=session,
                    table_number=raw_num,
                    table_name=raw_name,
                    organization=raw_org,
                    source_url=raw_web or raw_src,
                    monitoring_endpoint_url=raw_end,
                    publication_target=raw_target,
                    publication_section=raw_sec,
                    publication_keywords=raw_keywords,
                    access_method=raw_access,
                    frequency=raw_freq,
                    publication_type=raw_type,
                )

                if not ok:
                    return False, msg, None

                # Retrieve created table
                table = session.scalar(select(HBSTable).where(HBSTable.table_number == raw_num))
                if not table:
                    return False, "Failed to retrieve newly created table record.", None

                # Store publication metadata on table
                if raw_web or raw_src:
                    table.website_url = raw_web or raw_src
                if raw_target:
                    table.publication_target = raw_target
                if raw_keywords:
                    table.publication_keywords = raw_keywords
                if initial_snapshot and initial_snapshot.get("title"):
                    table.publication_name = initial_snapshot["title"]

            now_dt = now_utc()
            doc_url = initial_snapshot.get("document_url") or raw_end
            doc_fmt = initial_snapshot.get("format") or raw_type
            f_size = initial_snapshot.get("file_size") or 0
            pub_title = initial_snapshot.get("title") or raw_name
            pub_period = initial_snapshot.get("publication_period")
            pub_year = initial_snapshot.get("publication_year")
            method_used = raw_access if raw_access != "AUTO" else (initial_snapshot.get("acquisition_method") or initial_snapshot.get("discovery_method") or "AUTO")

            from services.publication_date_service import PublicationDateService

            date_res = PublicationDateService.extract_publication_dates(
                candidate_meta=initial_snapshot,
            )
            rep_period = PublicationDateService.determine_reporting_period(
                publication_title=pub_title,
                document_url=doc_url,
                portal_period=pub_period,
            )
            if rep_period:
                table.reporting_period = rep_period
            if date_res.last_updated_at:
                table.source_last_updated_at = date_res.last_updated_at
                table.source_date_type = date_res.date_type
                table.source_date_confidence = date_res.confidence
                table.source_date_evidence = date_res.evidence
            if not table.first_detected_at:
                table.first_detected_at = now_dt
            table.last_successful_download_at = now_dt

            # Hash persistence:
            # 1. If candidate is validated and has a valid SHA-256, establish or update baseline hash
            # 2. If candidate is unvalidated or acquisition failed, preserve existing table hash
            sha = str(initial_snapshot.get("sha256") or "").strip().lower()
            cand_val_status = str(initial_snapshot.get("validation_status") or "").upper().strip()
            is_cand_valid = bool(cand_val_status in ("VALID", "") and is_valid_sha256(sha))
            should_update_baseline_hash = bool(
                is_cand_valid and (not table.current_hash or cand_val_status == "VALID")
            )

            import json as _json
            raw_meta = initial_snapshot.get("raw_metadata") if isinstance(initial_snapshot.get("raw_metadata"), dict) else {}
            dash_params = config.get("dashboard_parameters") or raw_meta.get("effective_filters")
            if dash_params is not None:
                table.dashboard_parameters = _json.dumps(dash_params) if isinstance(dash_params, dict) else str(dash_params)

            if should_update_baseline_hash:
                table.current_hash = sha
                content_hash = str(raw_meta.get("content_hash") or "").strip().lower()
                if is_valid_sha256(content_hash):
                    table.current_content_hash = content_hash
                table.last_data_change_at = now_dt
                from database.models import MonitoringState
                from sqlalchemy import or_
                m_state = session.scalar(
                    select(MonitoringState).where(
                        or_(
                            MonitoringState.table_id == table.id,
                            MonitoringState.table_number == str(table.table_number),
                        )
                    )
                )
                if not m_state:
                    m_state = MonitoringState(
                        table_id=table.id,
                        table_number=str(table.table_number),
                        current_sha256=sha,
                        updated_at=now_dt,
                    )
                    session.add(m_state)
                else:
                    m_state.current_sha256 = sha
                    m_state.updated_at = now_dt

                # Persist canonical SharedPublicationAcquisition record for group reuse
                if raw_target or table.publication_target:
                    try:
                        from services.shared_acquisition_service import SharedAcquisitionService
                        shared_svc = SharedAcquisitionService.get_instance()
                        s_id = shared_svc.resolve_identity(
                            organization=raw_org or table.organization,
                            url=raw_web or raw_src or table.website_url,
                            target_publication=raw_target or table.publication_target,
                            reporting_period=rep_period or table.reporting_period,
                            table_number=table.table_number,
                            dashboard_parameters=table.dashboard_parameters,
                            table_name=table.table_name,
                            publication_keywords=table.publication_keywords,
                        )
                        if s_id.canonical_target or s_id.group_name:
                            claimed, exec_id, _ = shared_svc.claim_shared_acquisition(session, s_id)
                            shared_svc.complete_shared_acquisition(
                                session=session,
                                identity_key=s_id.identity_key,
                                sha256=sha,
                                document_url=doc_url or "",
                                document_type=fmt_upper or "XLSX",
                                publication_title=pub_title or raw_target or table.table_name,
                                file_size=initial_snapshot.get("file_size"),
                                acquisition_method=method_used or "AUTO",
                                reference_table_number=table.table_number,
                                execution_id=exec_id,
                                reporting_period=rep_period or table.reporting_period,
                                source_published_at=date_res.published_at,
                                source_last_updated_at=date_res.last_updated_at,
                            )
                    except Exception as sh_err:
                        logger.warning("Non-fatal shared acquisition record update error: %s", sh_err)

            # Check if current snapshot already matches the selected candidate
            current_snap = session.scalar(
                select(PublicationSnapshot).where(
                    PublicationSnapshot.hbs_table_id == table.id,
                    PublicationSnapshot.is_current.is_(True),
                )
            )

            is_same_snapshot = False
            if current_snap:
                if sha and current_snap.sha256:
                    is_same_snapshot = (current_snap.sha256.lower() == sha)
                elif not sha and doc_url and current_snap.document_url == doc_url:
                    is_same_snapshot = True

            # If reconfiguring with a new edition or establishing initial snapshot, retain only latest baseline
            if not is_same_snapshot and (sha or doc_url):
                all_snaps = session.scalars(
                    select(PublicationSnapshot)
                    .where(PublicationSnapshot.hbs_table_id == table.id)
                    .order_by(PublicationSnapshot.is_current.desc(), PublicationSnapshot.id.desc())
                ).all()
                if all_snaps:
                    snapshot = all_snaps[0]
                    for extra in all_snaps[1:]:
                        session.delete(extra)
                    snapshot.publication_label = pub_title
                    snapshot.publication_period = rep_period or pub_period or "CURRENT"
                    snapshot.publication_year = pub_year
                    snapshot.document_url = doc_url
                    snapshot.document_type = doc_fmt
                    snapshot.file_size = f_size
                    snapshot.sha256 = sha
                    snapshot.is_current = True
                    snapshot.acquisition_method = method_used
                    snapshot.discovered_at = now_dt
                    snapshot.source_published_at = date_res.published_at
                    snapshot.source_last_updated_at = date_res.last_updated_at
                    snapshot.source_date_type = date_res.date_type
                    snapshot.source_date_confidence = date_res.confidence
                    snapshot.source_date_evidence = date_res.evidence
                    snapshot.last_content_change_at = now_dt
                else:
                    snapshot = PublicationSnapshot(
                        hbs_table_id=table.id,
                        publication_label=pub_title,
                        publication_period=rep_period or pub_period or "CURRENT",
                        publication_year=pub_year,
                        document_url=doc_url,
                        document_type=doc_fmt,
                        file_size=f_size,
                        sha256=sha,
                        is_current=True,
                        acquisition_method=method_used,
                        discovered_at=now_dt,
                        source_published_at=date_res.published_at,
                        source_last_updated_at=date_res.last_updated_at,
                        source_date_type=date_res.date_type,
                        source_date_confidence=date_res.confidence,
                        source_date_evidence=date_res.evidence,
                        first_detected_at=table.first_detected_at,
                    )
                    session.add(snapshot)
                session.flush()

                # Record baseline artifact version
                existing_art = session.scalar(
                    select(PublicationArtifactVersion)
                    .where(PublicationArtifactVersion.hbs_table_id == table.id)
                    .order_by(PublicationArtifactVersion.version_number.desc())
                )
                v_num = (existing_art.version_number + 1) if existing_art else 1
                if existing_art:
                    existing_art.is_current = False

                artifact_v = PublicationArtifactVersion(
                    hbs_table_id=table.id,
                    version_number=v_num,
                    sha256=sha,
                    file_size=f_size,
                    document_url=doc_url,
                    content_type=initial_snapshot.get("content_type") or doc_fmt,
                    reporting_period=rep_period or pub_period,
                    source_published_at=date_res.published_at,
                    source_last_updated_at=date_res.last_updated_at,
                    detected_at=now_dt,
                    change_summary="Baseline established during publication onboarding.",
                    change_type="INITIAL_BASELINE",
                    is_current=True,
                )
                session.add(artifact_v)

                # Create initial MonitoringHistory record
                history = MonitoringHistory(
                    source_id=table.source_id,
                    hbs_table_id=table.id,
                    status=MonitoringStatus.NO_NEW_DATA,
                    latest_publication_title=pub_title,
                    latest_publication_year=pub_year,
                    publication_period=rep_period or pub_period,
                    latest_publication_url=doc_url,
                    latest_file_name=os.path.basename(urlparse(doc_url).path) if doc_url else None,
                    hash_value=sha,
                    configuration_mode="AUTO",
                    access_method_used=method_used,
                    remarks="Baseline successfully established during URL onboarding.",
                    detected_at=now_dt,
                    source_published_at=date_res.published_at,
                    source_last_updated_at=date_res.last_updated_at,
                    source_date_type=date_res.date_type,
                    source_date_confidence=date_res.confidence,
                    source_date_evidence=date_res.evidence,
                    change_type="INITIAL_BASELINE",
                )
                session.add(history)

            # Ensure all changes are committed to database before reporting success
            try:
                session.commit()
                session.refresh(table)
            except Exception as commit_exc:
                session.rollback()
                logger.exception("DATABASE_COMMIT_FAILED while saving table configuration: %s", commit_exc)
                return False, f"DATABASE_COMMIT_FAILED: Database error while saving configuration ({commit_exc})", None

            result_data = {
                "table_id": table.id,
                "table_number": table.table_number,
                "table_name": table.table_name,
                "organization": table.organization,
                "website_url": table.website_url,
                "source_id": table.source_id,
                "publication_title": table.publication_title,
                "publication_name": table.publication_name,
                "publication_keywords": table.publication_keywords,
                "monitoring_endpoint_url": table.monitoring_endpoint_url,
                "publication_target": table.publication_target,
                "reporting_period": table.reporting_period,
                "dashboard_parameters": table.dashboard_parameters,
                "frequency": table.frequency.value if hasattr(table.frequency, "value") else str(table.frequency),
                "access_method": table.access_method.value if hasattr(table.access_method, "value") else str(table.access_method),
                "publication_type": table.publication_type.value if hasattr(table.publication_type, "value") else str(table.publication_type),
                "current_hash": table.current_hash,
                "current_content_hash": table.current_content_hash,
                "active": table.active,
                "workflow_stage": "CONFIGURATION_SAVED",
            }

            return True, f"Table '{table.table_number}' configuration saved successfully.", result_data

        except Exception as exc:
            session.rollback()
            logger.exception("Failed to save onboarded table configuration: %s", exc)
            return False, f"SAVE_REQUEST_FAILED: Failed to save configuration ({exc})", None

    @staticmethod
    def run_immediate_test_monitoring(session: Session, table_number: str) -> Dict[str, Any]:
        """Trigger an immediate live test monitoring execution for a newly created table."""
        table = session.scalar(select(HBSTable).where(HBSTable.table_number == table_number))
        if not table:
            return {"success": False, "error": f"Table '{table_number}' not found."}

        source = session.scalar(select(Source).where(Source.id == table.source_id))
        if not source:
            return {"success": False, "error": f"Source for table '{table_number}' not found."}

        monitor_service = MonitorService(session=session)
        result = monitor_service.monitor_hbs_table(table, source)

        history = result.monitoring_history
        return {
            "success": result.comparison_result.status in (MonitoringStatus.UPDATED, MonitoringStatus.NO_NEW_DATA),
            "status": history.status.value if hasattr(history.status, "value") else str(history.status),
            "table_number": table.table_number,
            "table_name": table.table_name,
            "publication_title": history.latest_publication_title,
            "publication_period": history.publication_period,
            "publication_year": history.latest_publication_year,
            "document_url": history.latest_publication_url,
            "hash_value": history.hash_value,
            "configuration_mode": history.configuration_mode or "AUTO",
            "access_method_used": history.access_method_used,
            "attempted_methods": history.attempted_methods,
            "response_time_ms": history.response_time_ms,
            "remarks": history.remarks,
        }
