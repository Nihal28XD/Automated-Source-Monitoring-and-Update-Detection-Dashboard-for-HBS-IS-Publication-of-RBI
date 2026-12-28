"""Centralized Two-Stage Publication Discovery and Acquisition Orchestrator.

Orchestrates publication discovery and acquisition for Check All Tables:
  STAGE 1: Automated Discovery and Acquisition (API, direct URLs, HTTP requests,
           HTML/SPA, headless Playwright, network/feed/sitemap inspection, adapters).
  STAGE 2: Interactive Visible Browser Discovery and Acquisition, automatically
           triggered when Stage 1 fails (HTTP 403, headless access denied, no
           candidates found, dynamic JS shell unresolved, download failure, corrupt/unvalidated artifact).

Guarantees:
  - Zero manual dependency during monitoring runs (no manual "Inspect Current Page" needed).
  - Headed visible Chromium browser session opened automatically for Stage 2 fallback.
  - Concurrency limited via settings.max_browser_concurrency semaphore.
  - Strict per-table error isolation so one table's browser fallback never stops the batch.
  - Bot challenges respected: WAITING_FOR_USER without automated bypass.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from config import settings
from database.models import DiscoveryStageStatus, HBSTable, Source
from scrapers.discovery import parse_period_and_years
from scrapers.publication_listing_scraper import PublicationMetadata
from scrapers.source_access import SourceAccessManager, SourceAccessResult, resolve_acquisition_plan
from services.automated_strategy_runner import CANCELLATION_EXCEPTIONS
from services.interactive_browser_service import InteractiveBrowserManager
from utils.cancellation import check_cancelled
from utils.exceptions import ConfigurationError
from utils.helpers import now_utc

logger = logging.getLogger(__name__)


@dataclass
class TwoStageDiscoveryResult:
    """Consolidated outcome of the two-stage publication discovery and acquisition pipeline."""

    access_result: SourceAccessResult
    stage_status: DiscoveryStageStatus
    automated_discovery_status: str
    interactive_browser_status: Optional[str] = None
    candidates_discovered_count: int = 0
    selected_publication: Optional[str] = None
    reporting_period: Optional[str] = None
    source_upload_date: Optional[str] = None
    sha256: Optional[str] = None
    urls_403: List[str] = field(default_factory=list)
    final_classification: Optional[str] = None
    acquisition_status: Optional[str] = None
    certificate_error: Optional[str] = None
    diagnostics: List[Dict[str, Any]] = field(default_factory=list)


class TwoStageDiscoveryOrchestrator:
    """Thread-safe orchestrator coordinating Stage 1 automated discovery and Stage 2 visible browser fallback."""

    _instance: Optional[TwoStageDiscoveryOrchestrator] = None
    _lock = threading.Lock()

    def __init__(self) -> None:
        max_conc = getattr(settings, "max_browser_concurrency", 2)
        self._browser_semaphore = threading.Semaphore(max(1, max_conc))
        self._table_locks: Dict[str, threading.Lock] = {}
        self._table_locks_lock = threading.Lock()

    @classmethod
    def get_instance(cls) -> TwoStageDiscoveryOrchestrator:
        """Obtain the singleton orchestrator instance."""
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls()
            return cls._instance

    def _get_table_lock(self, table_number: str) -> threading.Lock:
        with self._table_locks_lock:
            if table_number not in self._table_locks:
                self._table_locks[table_number] = threading.Lock()
            return self._table_locks[table_number]

    @staticmethod
    def evaluate_stage1_failure(
        access_res: SourceAccessResult,
        hbs_table: Optional[HBSTable] = None,
    ) -> Tuple[bool, str]:
        """Evaluate whether Stage 1 automated discovery met failure criteria.

        Returns:
            (is_failed: bool, reason: str)
        """
        meta = access_res.metadata or PublicationMetadata(source_name="Unknown")
        remarks = (meta.remarks or "").strip()
        err_msg = (access_res.error_message or "").strip()

        # HTTP 304 Not Modified is NOT a failure: it's a valid conditional cache response
        if meta.http_status == 304 or "304" in remarks:
            return False, "HTTP 304 Not Modified (baseline unchanged)"

        # 1. TLS / Certificate Verification Failure (highest precedence)
        if (
            "SSL_CERTIFICATE_FAILURE" in remarks
            or any(k in err_msg.lower() for k in ("ssl_certificate_failure", "certificate verify failed", "unable to get local issuer certificate", "sslcertverificationerror"))
            or any(k in remarks.lower() for k in ("ssl_certificate_failure", "certificate verify failed", "unable to get local issuer certificate"))
        ):
            return True, f"SSL_CERTIFICATE_FAILURE: {err_msg or remarks}"

        # 2. Access Denied (HTTP 403, 401, or WAF block)
        if (
            meta.http_status in (401, 403)
            or "ACCESS_RESTRICTED" in remarks
            or "403" in err_msg
            or "access denied" in err_msg.lower()
            or "forbidden" in err_msg.lower()
        ):
            return True, f"ACCESS_RESTRICTED: HTTP Access Denied ({meta.http_status or '403'})"

        # 3. Source Unavailable (HTTP 404, 5xx, or explicit SOURCE_UNAVAILABLE)
        if (
            (meta.http_status is not None and (meta.http_status == 404 or meta.http_status >= 500))
            or "SOURCE_UNAVAILABLE" in remarks
        ):
            return True, f"SOURCE_UNAVAILABLE: {remarks or err_msg or f'HTTP {meta.http_status}'}"

        # 4. Network / Timeout / Download failure
        if "DOCUMENT_DOWNLOAD_FAILED" in remarks or "TIMEOUT" in err_msg.upper():
            return True, f"DOWNLOAD_FAILED: {remarks or err_msg}"

        # 5. Dynamic page unresolved / Export control not ready / Language switch failed
        if "LANGUAGE_SWITCH_FAILED" in remarks or "LANGUAGE_SWITCH_FAILED" in err_msg:
            return True, f"LANGUAGE_SWITCH_FAILED: {remarks or err_msg}"
        if "DYNAMIC_PAGE_UNRESOLVED" in remarks or "UNRESOLVED_DYNAMIC_PAGE" in remarks:
            return True, f"DYNAMIC_PAGE_UNRESOLVED: {remarks}"
        if "EXPORT_CONTROL_NOT_READY" in remarks:
            return True, f"EXPORT_CONTROL_NOT_READY: {remarks}"

        # 6. Section / Candidate / Artifact failures
        failure_remarks_patterns = [
            "SECTION_NOT_FOUND",
            "No relevant publication candidate found",
            "NO_VALID_PUBLICATIONS",
            "PUBLICATION_NOT_FOUND",
            "DISCOVERY_FAILED",
            "NO_RELEVANT_PUBLICATION",
        ]
        for pat in failure_remarks_patterns:
            if pat in remarks:
                return True, f"Automated discovery candidate mismatch: {pat}"

        if "INVALID_ARTIFACT" in remarks:
            return True, f"INVALID_ARTIFACT: {remarks}"

        # 4. Content missing when not an API-only success
        if access_res.raw_content is None or len(access_res.raw_content) == 0:
            if not access_res.api_succeeded:
                return True, err_msg or "No document content retrieved by automated scraper"

        # 5. General error message without content
        if err_msg and not access_res.raw_content:
            return True, err_msg

        return False, "Stage 1 acquisition successful"

    def execute_two_stage_discovery(
        self,
        table: HBSTable,
        source: Source,
        previous_metadata: Optional[PublicationMetadata],
        source_access_manager: SourceAccessManager,
        source_cache: Optional[Dict[str, Any]] = None,
        force_browser: bool = False,
        progress_callback: Optional[Any] = None,
        execution_id: Optional[str] = None,
    ) -> TwoStageDiscoveryResult:
        """Execute automated publication discovery using Stage 1 with Stage 2 visible browser fallback.

        Args:
            table: Target HBSTable being monitored.
            source: Parent Source organization.
            previous_metadata: Historical baseline metadata for conditional HTTP.
            source_access_manager: Existing SourceAccessManager instance.
            source_cache: Optional scraper session cache.
            force_browser: Force bypass of Stage 1 to test Stage 2 directly.

        Returns:
            TwoStageDiscoveryResult containing the acquired SourceAccessResult, stage statuses,
            candidate counts, publication details, and diagnostic timeline.
        """
        table_number = getattr(table, "table_number", "UNKNOWN")
        table_lock = self._get_table_lock(table_number)

        with table_lock:
            diagnostics: List[Dict[str, Any]] = []

            # =========================================================================
            # STAGE 1: Automated Discovery and Acquisition
            # =========================================================================
            access_res: Optional[SourceAccessResult] = None
            stage1_failed = False
            stage1_reason = ""

            stage1_urls_403: List[str] = []

            if not force_browser:
                check_cancelled("stage1_discovery")
                logger.info(
                    "Two-Stage Orchestrator | Table %s: Initiating STAGE 1 (Automated Discovery)...",
                    table_number,
                )
                start_s1 = now_utc()
                try:
                    plan = resolve_acquisition_plan(table=table, source=source)
                    endpoint_key = plan.endpoint or plan.monitoring_endpoint or getattr(table, "monitoring_endpoint_url", "") or ""

                    try:
                        access_res = source_access_manager.access_source(
                            source,
                            hbs_table=table,
                            endpoint_url=endpoint_key,
                            previous_metadata=previous_metadata,
                            cache=source_cache,
                        )
                    except ConfigurationError as cfg_err:
                        err_summary = str(cfg_err)
                        access_res = SourceAccessResult(
                            metadata=PublicationMetadata(
                                source_name=f"HBS-IS Table {table.table_number} - {table.table_name}",
                                publication_title=None,
                                publication_url=endpoint_key,
                                remarks=err_summary,
                            ),
                            raw_content=None,
                            access_method_used="CONFIGURATION_ERROR",
                            api_attempted=False,
                            api_succeeded=False,
                            error_message=err_summary,
                        )
                    except TypeError:
                        try:
                            access_res = source_access_manager.access_source(
                                source,
                                hbs_table=table,
                                endpoint_url=endpoint_key,
                                previous_metadata=previous_metadata,
                            )
                        except TypeError:
                            access_res = source_access_manager.access_source(
                                source,
                                hbs_table=table,
                                endpoint_url=endpoint_key,
                            )

                    dur_s1 = int((now_utc() - start_s1).total_seconds() * 1000)
                    stage1_failed, stage1_reason = self.evaluate_stage1_failure(access_res, table)

                    s1_meta = access_res.metadata if access_res else None
                    s1_http = getattr(s1_meta, "http_status", None) if s1_meta else None
                    if s1_http == 403 or "403" in stage1_reason:
                        u_403 = getattr(s1_meta, "publication_url", None) or endpoint_key
                        if u_403 and u_403 not in stage1_urls_403:
                            stage1_urls_403.append(u_403)
                    for extra_u in getattr(access_res, "urls_403", []) or []:
                        if extra_u and extra_u not in stage1_urls_403:
                            stage1_urls_403.append(extra_u)

                    s1_cat = "SUCCESS"
                    if stage1_failed:
                        if "SSL_CERTIFICATE_FAILURE" in stage1_reason:
                            s1_cat = "SSL_CERTIFICATE_FAILURE"
                        elif s1_http in (401, 403) or "403" in stage1_reason:
                            s1_cat = "ACCESS_RESTRICTED"
                        else:
                            s1_cat = "STAGE_1_FAILURE"

                    diagnostics.append({
                        "stage": "STAGE_1_AUTOMATED_DISCOVERY",
                        "status": "FAILED" if stage1_failed else "SUCCESS",
                        "duration_ms": dur_s1,
                        "category": s1_cat,
                        "classification": s1_cat,
                        "http_status": s1_http,
                        "url": getattr(s1_meta, "publication_url", None) or endpoint_key,
                        "remarks": stage1_reason,
                    })
                    s1_raw_m = getattr(s1_meta, "raw_metadata", None) if s1_meta else None
                    if isinstance(s1_raw_m, dict) and s1_raw_m.get("strategy_diagnostics"):
                        diagnostics.extend(s1_raw_m["strategy_diagnostics"])

                except CANCELLATION_EXCEPTIONS:
                    raise
                except Exception as s1_exc:
                    logger.error("Two-Stage Orchestrator | Table %s: Stage 1 exception: %s", table_number, s1_exc)
                    stage1_failed = True
                    stage1_reason = f"Stage 1 execution exception: {s1_exc}"
                    is_403_exc = "403" in str(s1_exc) or "access denied" in str(s1_exc).lower()
                    if is_403_exc:
                        u_403 = getattr(table, "monitoring_endpoint_url", None) or source.source_url
                        if u_403 and u_403 not in stage1_urls_403:
                            stage1_urls_403.append(u_403)
                    diagnostics.append({
                        "stage": "STAGE_1_AUTOMATED_DISCOVERY",
                        "status": "FAILED",
                        "duration_ms": 0,
                        "category": "ACCESS_RESTRICTED" if is_403_exc else "EXCEPTION",
                        "classification": "ACCESS_RESTRICTED" if is_403_exc else "EXCEPTION",
                        "http_status": 403 if is_403_exc else None,
                        "url": getattr(table, "monitoring_endpoint_url", None) or source.source_url,
                        "remarks": stage1_reason,
                    })
                    access_res = SourceAccessResult(
                        metadata=PublicationMetadata(
                            source_name=f"HBS-IS Table {table.table_number} - {table.table_name}",
                            publication_title=None,
                            publication_url=getattr(table, "monitoring_endpoint_url", ""),
                            http_status=403 if is_403_exc else None,
                            remarks=stage1_reason,
                        ),
                        raw_content=None,
                        access_method_used="AUTOMATED_SCRAPER",
                        api_attempted=False,
                        api_succeeded=False,
                        error_message=str(s1_exc),
                    )
            else:
                stage1_failed = True
                stage1_reason = "Force browser requested; skipping Stage 1."

            # If Stage 1 succeeded, return immediately without opening visible browser
            check_cancelled("post_stage1_discovery")
            if not stage1_failed and access_res:
                logger.info(
                    "Two-Stage Orchestrator | Table %s: Stage 1 succeeded. Skipping Stage 2 visible browser.",
                    table_number,
                )
                meta = access_res.metadata
                return TwoStageDiscoveryResult(
                    access_result=access_res,
                    stage_status=DiscoveryStageStatus.AUTOMATED_ACQUISITION_SUCCESS,
                    automated_discovery_status="SUCCESS",
                    interactive_browser_status="SKIPPED",
                    candidates_discovered_count=1 if access_res.raw_content else 0,
                    selected_publication=meta.publication_title or meta.document_url,
                    reporting_period=meta.publication_period,
                    source_upload_date=meta.uploaded_date,
                    sha256=meta.file_hash,
                    urls_403=stage1_urls_403,
                    final_classification="SUCCESS",
                    diagnostics=diagnostics,
                )

            # =========================================================================
            # STAGE 2: Interactive Visible Browser Fallback (Central Decision Point)
            # =========================================================================
            if not getattr(settings, "allow_browser_fallback", True) and not force_browser:
                logger.info(
                    "Two-Stage Orchestrator | Table %s: Automated strategies exhausted and interactive browser fallback disabled.",
                    table_number,
                )
                return TwoStageDiscoveryResult(
                    access_result=access_res,
                    stage_status=DiscoveryStageStatus.MONITORING_FAILED,
                    automated_discovery_status="FAILED",
                    interactive_browser_status="SKIPPED",
                    candidates_discovered_count=0,
                    selected_publication=getattr(table, "publication_target", None) or getattr(table, "table_name", None),
                    urls_403=stage1_urls_403,
                    final_classification="ACCESS_RESTRICTED" if stage1_urls_403 else "DISCOVERY_FAILED",
                    acquisition_status="AUTOMATED_EXHAUSTED",
                    diagnostics=diagnostics,
                )

            check_cancelled("stage2_interactive_browser")
            logger.info(
                "Two-Stage Orchestrator | Table %s: Stage 1 failed (%s). Triggering STAGE 2 Interactive Visible Browser...",
                table_number,
                stage1_reason,
            )

            # Throttle concurrency using global semaphore
            with self._browser_semaphore:
                browser_mgr = InteractiveBrowserManager.get_instance()
                from services.source_destination_service import resolve_authoritative_source_url
                target_url = resolve_authoritative_source_url(table, source)
                target_pub = getattr(table, "publication_target", None) or getattr(table, "publication_name", None)
                target_sec = getattr(table, "publication_section", None)
                pos_kw = getattr(table, "publication_keywords", None)
                excl_kw = getattr(table, "publication_exclude_keywords", None)
                exp_format = (
                    table.publication_type.value
                    if hasattr(table.publication_type, "value")
                    else str(table.publication_type or "")
                )

                # Headless flag defaults to False (headed visible browser) unless set in config or testing
                is_headless = getattr(settings, "interactive_browser_headless", False)

                start_s2 = now_utc()
                try:
                    s2_res = browser_mgr.auto_discover_and_acquire(
                        url=target_url,
                        target_publication=target_pub,
                        target_section=target_sec,
                        publication_keywords=pos_kw,
                        publication_exclude_keywords=excl_kw,
                        expected_format=exp_format,
                        headless=is_headless,
                        resolve_dns=True,
                        table_name=None,
                        organization=getattr(table, "organization", None),
                        dashboard_parameters=getattr(table, "dashboard_parameters", None),
                        reporting_period=getattr(table, "reporting_period", None),
                        table_id=getattr(table, "id", None),
                        table_number=str(getattr(table, "table_number", "") or "") or None,
                        execution_id=execution_id,
                        progress_callback=progress_callback,
                    )
                except CANCELLATION_EXCEPTIONS:
                    raise
                except Exception as s2_exc:
                    logger.error("Two-Stage Orchestrator | Table %s: Stage 2 exception: %s", table_number, s2_exc)
                    s2_res = {
                        "success": False,
                        "status": DiscoveryStageStatus.MONITORING_FAILED.value,
                        "error": f"Stage 2 visible browser exception: {s2_exc}",
                        "candidates": [],
                        "diagnostics": [],
                    }

                dur_s2 = int((now_utc() - start_s2).total_seconds() * 1000)
                diagnostics.extend(s2_res.get("diagnostics", []))

                # Handle WAITING_FOR_USER (bot challenge / CAPTCHA presented)
                if s2_res.get("waiting_for_user") or s2_res.get("status") == DiscoveryStageStatus.WAITING_FOR_USER.value:
                    logger.warning(
                        "Two-Stage Orchestrator | Table %s: Anti-bot challenge presented. Setting WAITING_FOR_USER.",
                        table_number,
                    )
                    wait_meta = PublicationMetadata(
                        source_name=f"HBS-IS Table {table.table_number} - {table.table_name}",
                        publication_title=target_pub,
                        publication_url=target_url,
                        remarks="Anti-bot verification challenge presented; visible browser left open for user completion.",
                    )
                    wait_access = SourceAccessResult(
                        metadata=wait_meta,
                        raw_content=None,
                        access_method_used="INTERACTIVE_BROWSER",
                        api_attempted=access_res.api_attempted if access_res else False,
                        api_succeeded=False,
                        error_message="Anti-bot challenge presented; user observation required.",
                    )
                    return TwoStageDiscoveryResult(
                        access_result=wait_access,
                        stage_status=DiscoveryStageStatus.WAITING_FOR_USER,
                        automated_discovery_status="FAILED",
                        interactive_browser_status=DiscoveryStageStatus.WAITING_FOR_USER.value,
                        candidates_discovered_count=0,
                        selected_publication=target_pub,
                        reporting_period=None,
                        source_upload_date=None,
                        sha256=None,
                        urls_403=stage1_urls_403,
                        final_classification="ACCESS_RESTRICTED" if stage1_urls_403 else "DISCOVERY_FAILED",
                        diagnostics=diagnostics,
                    )

                # Handle Stage 2 Success - intermediate 403s must never overwrite SUCCESS
                if s2_res.get("success") and s2_res.get("raw_content"):
                    logger.info(
                        "Two-Stage Orchestrator | Table %s: STAGE 2 SUCCESS: Acquired %s (%d bytes)",
                        table_number,
                        s2_res.get("selected_candidate", {}).get("title"),
                        len(s2_res.get("raw_content")),
                    )
                    cand_dict = s2_res.get("selected_candidate") or {}
                    s2_raw_meta: Dict[str, Any] = {}
                    if s2_res.get("content_hash"):
                        s2_raw_meta["content_hash"] = s2_res["content_hash"]
                    if s2_res.get("effective_filters"):
                        s2_raw_meta["effective_filters"] = s2_res["effective_filters"]
                    if s2_res.get("language_diagnostics"):
                        s2_raw_meta["language_diagnostics"] = s2_res["language_diagnostics"]
                    if s2_res.get("target_scope_diagnostics"):
                        s2_raw_meta["target_scope_diagnostics"] = s2_res["target_scope_diagnostics"]
                    if s2_res.get("navigation_decisions"):
                        s2_raw_meta["navigation_decisions"] = s2_res["navigation_decisions"]
                    s2_meta = PublicationMetadata(
                        source_name=f"HBS-IS Table {table.table_number} - {table.table_name}",
                        publication_title=cand_dict.get("title") or target_pub,
                        publication_url=s2_res.get("document_url") or target_url,
                        document_url=s2_res.get("document_url") or target_url,
                        publication_period=s2_res.get("reporting_period"),
                        publication_year=s2_res.get("publication_year"),
                        file_hash=s2_res.get("sha256"),
                        file_size=s2_res.get("file_size") or len(s2_res.get("raw_content") or b""),
                        artifact_type=s2_res.get("document_type") or cand_dict.get("format") or "PDF",
                        uploaded_date=str(s2_res.get("source_date") or ""),
                        target_type="PUBLICATION_LISTING",
                        remarks=f"Acquired via Stage 2 Interactive Visible Browser: {cand_dict.get('title')}",
                        raw_metadata=s2_raw_meta,
                    )
                    s2_access_res = SourceAccessResult(
                        metadata=s2_meta,
                        raw_content=s2_res.get("raw_content"),
                        access_method_used="INTERACTIVE_BROWSER",
                        api_attempted=access_res.api_attempted if access_res else False,
                        api_succeeded=False,
                        error_message=None,
                    )
                    return TwoStageDiscoveryResult(
                        access_result=s2_access_res,
                        stage_status=DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS,
                        automated_discovery_status="FAILED",
                        interactive_browser_status="SUCCESS",
                        candidates_discovered_count=len(s2_res.get("candidates", [])),
                        selected_publication=cand_dict.get("title") or target_pub,
                        reporting_period=s2_res.get("reporting_period"),
                        source_upload_date=str(s2_res.get("source_date") or ""),
                        sha256=s2_res.get("sha256"),
                        urls_403=stage1_urls_403,
                        final_classification="SUCCESS",
                        acquisition_status="BROWSER_FALLBACK_SUCCESS",
                        certificate_error=stage1_reason if "SSL_CERTIFICATE_FAILURE" in stage1_reason else None,
                        diagnostics=diagnostics,
                    )

                # Handle Stage 2 Specific Failures
                final_status_str = s2_res.get("status") or DiscoveryStageStatus.MONITORING_FAILED.value
                # Guard: never emit the contradictory "failed (INTERACTIVE_DISCOVERY_SUCCESS)" message
                # when a success status arrived without retained raw_content bytes.
                if final_status_str in (
                    DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS.value,
                    "INTERACTIVE_BROWSER_SUCCESS",
                    "SUCCESS",
                ):
                    final_status_str = "DOWNLOAD_FAILED"
                    s2_res = dict(s2_res)
                    s2_res["failure_reason"] = "DOWNLOAD_FAILED"
                    s2_res["error"] = s2_res.get("error") or (
                        "DOWNLOAD_FAILED: Interactive browser reported discovery success but no document bytes were retained."
                    )
                    if s2_res.get("http_status") in (401, 403):
                        s2_res["http_status"] = 200

                canonical_stage_status = (
                    DiscoveryStageStatus(final_status_str)
                    if final_status_str in DiscoveryStageStatus.__members__
                    else DiscoveryStageStatus.MONITORING_FAILED
                )

                err_summary = s2_res.get("error") or f"Interactive visible browser discovery failed ({final_status_str})"
                if canonical_stage_status == DiscoveryStageStatus.NO_RELEVANT_PUBLICATION or "No relevant publication candidate found" in err_summary:
                    combined_remarks = f"No relevant publication candidate found: Stage 1 ({stage1_reason}); Stage 2 ({err_summary})"
                else:
                    combined_remarks = f"Stage 1 failed ({stage1_reason}); Stage 2 failed ({err_summary})"

                s2_failure_reason = s2_res.get("failure_reason") or ""
                s2_http_status = s2_res.get("http_status")

                # If the configured listing website_url returned a dead page / missing heading (e.g. HTTP 404)
                # AND a distinct direct document monitoring_endpoint_url exists, try validating it strictly
                # against BOTH publication identity and target table content before declaring failure.
                fallback_ep_url = (getattr(table, "monitoring_endpoint_url", None) or "").strip()
                if (
                    fallback_ep_url
                    and fallback_ep_url.rstrip("/") != (target_url or "").rstrip("/")
                    and s2_failure_reason in ("TARGET_HEADING_NOT_FOUND", "TARGET_NAVIGATION_FAILED", "TARGET_PUBLICATION_NOT_FOUND", "PUBLICATION_NOT_FOUND")
                ):
                    try:
                        from services.source_destination_service import (
                            DestinationOutcome,
                            SourceDestinationResolver,
                            is_direct_document_url,
                        )
                        from services.artifact_validation_service import ArtifactValidationService

                        if is_direct_document_url(fallback_ep_url):
                            ep_resolver = SourceDestinationResolver(resolve_dns=True)
                            ep_res = ep_resolver.resolve(
                                fallback_ep_url,
                                publication_title=target_pub,
                                table_name=getattr(table, "table_name", None),
                                organization=getattr(table, "organization", None),
                                expected_format=exp_format,
                                allow_browser_fallback=False,
                            )
                            if (
                                ep_res.outcome == DestinationOutcome.DOCUMENT_DOWNLOAD_SUCCESS
                                and ep_res.raw_bytes
                                and ep_res.sha256
                            ):
                                content_chk = ArtifactValidationService.match_document_content_to_target(
                                    ep_res.raw_bytes,
                                    ep_res.artifact_type,
                                    expected_publication=target_pub,
                                    target_table=getattr(table, "table_name", None),
                                    source_url=ep_res.final_url or fallback_ep_url,
                                )
                                pub_ok = bool(content_chk.get("publication_matched"))
                                tgt_ok = bool(content_chk.get("target_matched")) or not content_chk.get("text_extractable", True)
                                if pub_ok and tgt_ok:
                                    logger.warning(
                                        "Two-Stage Orchestrator | Table %s: website_url '%s' failed (%s), "
                                        "but monitoring_endpoint_url '%s' passed full publication & target validation.",
                                        table_number,
                                        target_url,
                                        s2_failure_reason,
                                        fallback_ep_url,
                                    )
                                    fb_meta = PublicationMetadata(
                                        source_name=f"HBS-IS Table {table.table_number} - {table.table_name}",
                                        publication_title=content_chk.get("detected_title") or target_pub,
                                        publication_url=target_url,
                                        document_url=ep_res.final_url or fallback_ep_url,
                                        publication_period=content_chk.get("detected_target_period") or content_chk.get("detected_period"),
                                        publication_year=content_chk.get("detected_year"),
                                        file_hash=ep_res.sha256,
                                        file_size=ep_res.file_size,
                                        artifact_type=ep_res.artifact_type,
                                        content_type=ep_res.content_type,
                                        file_name=ep_res.filename,
                                        target_type="DOCUMENT",
                                        remarks=(
                                            f"WARNING: Configured website_url '{target_url}' failed ({s2_failure_reason}); "
                                            f"validated direct monitoring_endpoint_url '{fallback_ep_url}'. "
                                            f"{content_chk.get('reason', '')}"
                                        ),
                                        raw_metadata={
                                            "fallback_from_failed_website_url": target_url,
                                            "website_url_failure_reason": s2_failure_reason,
                                            "content_validation": content_chk,
                                        },
                                    )
                                    fb_access = SourceAccessResult(
                                        metadata=fb_meta,
                                        raw_content=ep_res.raw_bytes,
                                        access_method_used="DIRECT_ENDPOINT_VALIDATED_FALLBACK",
                                        api_attempted=access_res.api_attempted if access_res else False,
                                        api_succeeded=False,
                                        error_message=None,
                                    )
                                    return TwoStageDiscoveryResult(
                                        access_result=fb_access,
                                        stage_status=DiscoveryStageStatus.INTERACTIVE_DISCOVERY_SUCCESS,
                                        automated_discovery_status="FAILED",
                                        interactive_browser_status="FALLBACK_VALIDATED",
                                        candidates_discovered_count=1,
                                        selected_publication=content_chk.get("detected_title") or target_pub,
                                        reporting_period=content_chk.get("detected_target_period") or content_chk.get("detected_period"),
                                        sha256=ep_res.sha256,
                                        urls_403=stage1_urls_403,
                                        final_classification="SUCCESS",
                                        acquisition_status="FALLBACK_VALIDATED",
                                        diagnostics=diagnostics,
                                    )
                    except Exception as fb_exc:
                        logger.debug("Fallback endpoint validation notice for Table %s: %s", table_number, fb_exc)

                # Never report ACCESS_RESTRICTED when Stage 2 actually loaded the page and failed title/keyword matching
                if s2_failure_reason in (
                    "PUBLICATION_MATCH_FAILED",
                    "PUBLICATION_NOT_FOUND",
                    "TARGET_PUBLICATION_NOT_FOUND",
                    "REPORT_SECTION_NOT_FOUND",
                    "CANDIDATE_NOT_FOUND",
                    "CANDIDATE_MISMATCH",
                    "TARGET_HEADING_NOT_FOUND",
                    "TARGET_LINK_NOT_FOUND",
                    "TARGET_NAVIGATION_FAILED",
                    "TARGET_DOWNLOAD_FAILED",
                    "DOCUMENT_NAVIGATION_FAILED",
                    "DOCUMENT_DOWNLOAD_FAILED",
                    "HTML_WRAPPER_ONLY",
                    "DISCOVERY_INCOMPLETE",
                ):
                    final_cls = s2_failure_reason
                elif (
                    canonical_stage_status == DiscoveryStageStatus.NO_RELEVANT_PUBLICATION
                    and s2_http_status not in (401, 403)
                ):
                    if s2_res.get("rejected_candidates") or "matching" in err_summary.lower():
                        final_cls = "PUBLICATION_MATCH_FAILED"
                    elif "SECTION_NOT_FOUND" in err_summary or "REPORT_SECTION_NOT_FOUND" in err_summary:
                        final_cls = "REPORT_SECTION_NOT_FOUND"
                    else:
                        final_cls = "TARGET_PUBLICATION_NOT_FOUND"
                elif s2_failure_reason in (
                    "ACCESS_RESTRICTED",
                    "SSL_CERTIFICATE_FAILURE",
                    "BROWSER_LAUNCH_FAILED",
                    "BROWSER_NAVIGATION_FAILED",
                    "BROWSER_SESSION_EXPIRED",
                    "EXPORT_FAILED",
                    "VALIDATION_FAILED",
                    "INVALID_ARTIFACT",
                    "DOWNLOAD_FAILED",
                    "SOURCE_UNAVAILABLE",
                    "ACCESS_CHALLENGE",
                ):
                    final_cls = s2_failure_reason
                elif "SSL_CERTIFICATE_FAILURE" in stage1_reason or "ERR_CERT_" in err_summary:
                    final_cls = "SSL_CERTIFICATE_FAILURE"
                elif canonical_stage_status == DiscoveryStageStatus.VALIDATION_FAILED:
                    final_cls = "INVALID_ARTIFACT" if "INVALID_ARTIFACT" in err_summary else "VALIDATION_FAILED"
                elif (
                    canonical_stage_status == DiscoveryStageStatus.ACCESS_DENIED
                    or s2_http_status in (401, 403)
                ):
                    final_cls = "ACCESS_RESTRICTED"
                    if target_url and target_url not in stage1_urls_403:
                        stage1_urls_403.append(target_url)
                elif s2_failure_reason in (
                    "PAGE_CLOSED",
                    "PAGE_CLOSED_BEFORE_DOWNLOAD",
                    "POPUP_CLOSED_BEFORE_DOWNLOAD",
                    "CONTEXT_CLOSED",
                    "BROWSER_DISCONNECTED",
                    "BROWSER_CRASHED",
                    "EXPLICIT_CLOSURE",
                    "ACQUISITION_FAILED",
                    "EXPORT_CONTROL_NOT_READY",
                    "VIEWER_NOT_READY",
                ):
                    final_cls = (
                        s2_failure_reason
                        if s2_failure_reason in ("EXPORT_CONTROL_NOT_READY", "VIEWER_NOT_READY")
                        else "ACQUISITION_FAILED"
                    )
                elif canonical_stage_status == DiscoveryStageStatus.NO_RELEVANT_PUBLICATION:
                    final_cls = "DISCOVERY_FAILED"
                elif "SOURCE_STRUCTURE_CHANGED" in err_summary or "SOURCE_STRUCTURE_CHANGED" in stage1_reason:
                    final_cls = "SOURCE_STRUCTURE_CHANGED"
                elif "launch" in err_summary.lower():
                    final_cls = "BROWSER_LAUNCH_FAILED"
                else:
                    final_cls = "DISCOVERY_FAILED"

                s1_raw_meta = getattr(access_res.metadata, "raw_metadata", None) if access_res and access_res.metadata else None
                s1_attempted = s1_raw_meta.get("attempted_methods") if isinstance(s1_raw_meta, dict) else None

                s2_rejected = s2_res.get("rejected_candidates") or []
                s2_cands_count = int(s2_res.get("candidates_discovered_count") or len(s2_res.get("candidates", [])) or len(s2_rejected))
                fail_meta = PublicationMetadata(
                    source_name=f"HBS-IS Table {table.table_number} - {table.table_name}",
                    publication_title=target_pub,
                    publication_url=target_url,
                    http_status=s2_http_status if s2_http_status is not None else (403 if final_cls == "ACCESS_RESTRICTED" else None),
                    candidates_found=s2_cands_count,
                    rejected_candidates=s2_rejected,
                    remarks=combined_remarks,
                    raw_metadata={
                        **({"attempted_methods": s1_attempted} if s1_attempted else {}),
                        **({"language_diagnostics": s2_res["language_diagnostics"]} if s2_res.get("language_diagnostics") else {}),
                        **({"target_scope_diagnostics": s2_res["target_scope_diagnostics"]} if s2_res.get("target_scope_diagnostics") else {}),
                        **({"navigation_decisions": s2_res["navigation_decisions"]} if s2_res.get("navigation_decisions") else {}),
                        "final_classification": final_cls,
                    },
                )
                fail_access = SourceAccessResult(
                    metadata=fail_meta,
                    raw_content=None,
                    access_method_used="INTERACTIVE_BROWSER",
                    api_attempted=access_res.api_attempted if access_res else False,
                    api_succeeded=False,
                    error_message=err_summary,
                )
                return TwoStageDiscoveryResult(
                    access_result=fail_access,
                    stage_status=canonical_stage_status,
                    automated_discovery_status="FAILED",
                    interactive_browser_status=final_status_str,
                    candidates_discovered_count=s2_cands_count,
                    selected_publication=target_pub,
                    reporting_period=None,
                    source_upload_date=None,
                    sha256=None,
                    urls_403=stage1_urls_403 if final_cls == "ACCESS_RESTRICTED" else [],
                    final_classification=final_cls,
                    acquisition_status="MANUAL_DOWNLOAD_REQUIRED" if final_cls in ("SSL_CERTIFICATE_FAILURE", "ACCESS_RESTRICTED", "DISCOVERY_FAILED") else final_cls,
                    certificate_error=stage1_reason if "SSL_CERTIFICATE_FAILURE" in stage1_reason else (err_summary if "ERR_CERT_" in err_summary else None),
                    diagnostics=diagnostics,
                )


def get_two_stage_discovery_orchestrator() -> TwoStageDiscoveryOrchestrator:
    """Access the global TwoStageDiscoveryOrchestrator singleton."""
    return TwoStageDiscoveryOrchestrator.get_instance()
