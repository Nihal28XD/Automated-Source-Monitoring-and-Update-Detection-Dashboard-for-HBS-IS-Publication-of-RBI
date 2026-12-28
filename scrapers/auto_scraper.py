"""Automatic publication-source type detection and multi-method acquisition scraper.

Automatically detects the underlying publication mechanism for a monitored source
without requiring users to manually configure HTML, CSS, JavaScript, API, Playwright,
or interactive dashboard.

Pipeline Strategy:
1. Target URL inspection & SSL environment configuration.
2. Direct document binary check (PDF, XLSX, CSV, ZIP).
3. Public or configured API inspection (APIScraper).
4. Portal-specific discovery adapters (Census NADA catalog, MOSPI API).
5. Static HTML extraction (HTMLScraper & PublicationListingScraper).
6. Client-side JavaScript / Playwright browser automation fallback.
7. Interactive dashboard scraper (DashboardScraper).
8. Accurate acquisition method reporting (API, HTML, BROWSER, DASHBOARD) and diagnostics.
9. Failure preservation without false NO_CHANGE outcomes.
"""

from __future__ import annotations

import logging
import os
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from bs4 import BeautifulSoup

from config.settings import settings
from database.models import PublicationType, Source
from scrapers.adapters import get_discovery_adapter
from scrapers.api_scraper import APIScraper
from scrapers.base_scraper import BaseScraper, PublicationMetadata
from scrapers.dashboard_scraper import DashboardScraper, validate_artifact_bytes
from scrapers.discovery import (
    filter_and_validate_candidates,
    is_latest_target,
    normalize_title_text,
    rank_and_select_latest_candidate,
)
from scrapers.html_scraper import HTMLScraper
from scrapers.html_strategies import is_javascript_shell
from scrapers.playwright_scraper import PlaywrightScraper
from scrapers.publication_listing_scraper import (
    PublicationListingScraper,
    validate_document_artifact,
)
from services.automated_strategy_runner import (
    AutomatedPipelineResult,
    AutomatedStrategyOutcome,
    AutomatedStrategyRunner,
    AutomatedStrategySpec,
    classify_strategy_failure,
)
from utils.exceptions import AccessDeniedError, ScraperError, SSLCertificateVerificationFailure
from utils.helpers import calculate_sha256
from utils.ssl_helper import configure_ssl_environment, is_ssl_certificate_verification_error

logger = logging.getLogger(__name__)


class AutoScraper(BaseScraper):
    """Multi-method automatic scraper that detects source type dynamically."""

    def __init__(
        self,
        source: Source,
        target_url: Optional[str] = None,
        hbs_table: Optional[Any] = None,
        timeout_seconds: Optional[int] = None,
        max_retries: Optional[int] = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(
            source,
            target_url=target_url,
            hbs_table=hbs_table,
            timeout_seconds=timeout_seconds,
            max_retries=max_retries,
            **kwargs,
        )
        self.kwargs = kwargs
        self.previous_content = kwargs.get("previous_content")
        self.attempted_methods: List[Dict[str, Any]] = []
        self.successful_acquisition_method: Optional[str] = None
        self.diagnostic_reason: Optional[str] = None
        self.final_classification: Optional[str] = None
        self.failure_classification: Optional[str] = None
        self.execution_id: Optional[str] = None
        self.urls_403: List[str] = []
        self._restricted_urls: set = set()
        initial_403 = kwargs.get("initial_http_403_url")
        if initial_403:
            self._restricted_urls.add(initial_403)
            self.urls_403.append(initial_403)
        self._acquired_content: Optional[bytes] = None
        self._acquired_metadata: Optional[PublicationMetadata] = None
        self.strategy_pipeline_result: Optional[AutomatedPipelineResult] = None
        # Ensure Windows and Indian government CA certificates are integrated
        try:
            configure_ssl_environment()
        except Exception as ssl_err:
            self.logger.debug("SSL environment configuration notice: %s", ssl_err)

    def _classify_failure_category(
        self,
        method: str,
        exc: Optional[Exception] = None,
        remarks: Optional[str] = None,
        http_status: Optional[int] = None,
        candidates_found: int = 0,
        candidates_accepted: int = 0,
    ) -> str:
        """Classify acquisition failure into one of 6 canonical diagnostic categories:
        - TECHNICAL_FAILURE: Method failed technically
        - PAGE_OR_API_ACCESSED_NO_TARGET: Page/API accessed but target publication not found
        - CANDIDATES_UNCONFIDENT: Publication candidates found but not confidently matched
        - BROWSER_LAUNCH_FAILURE: Browser or Playwright launch failure
        - VALIDATION_FAILURE: Download or document validation failure
        - SOURCE_UNAVAILABLE: Source website unavailable
        """
        err_str = f"{exc or ''} {remarks or ''}".lower()

        # Access Denied / 403 Forbidden -> ACCESS_RESTRICTED
        if http_status == 403 or isinstance(exc, AccessDeniedError) or any(
            k in err_str
            for k in [
                "access_denied",
                "access_restricted",
                "browser_access_denied",
                "403",
                "forbidden",
                "access denied",
            ]
        ):
            return "ACCESS_RESTRICTED"

        # SSL / TLS certificate verification failure -> SSL_CERTIFICATE_FAILURE
        if isinstance(exc, SSLCertificateVerificationFailure) or is_ssl_certificate_verification_error(exc) or any(
            k in err_str
            for k in [
                "ssl_certificate_failure",
                "certificate verify failed",
                "unable to get local issuer certificate",
                "sslcertverificationerror",
                "err_cert_",
            ]
        ):
            return "SSL_CERTIFICATE_FAILURE"

        # Rate limited / 429
        if http_status == 429 or any(
            k in err_str
            for k in [
                "rate_limited",
                "429",
                "too many requests",
                "rate limit",
            ]
        ):
            return "RATE_LIMITED"

        # 1. Browser launch failure
        if any(
            k in err_str
            for k in [
                "browser_launch_failed",
                "browser_launch_failure",
                "event_loop_incompatibility",
                "notimplementederror",
                "missing_playwright_package",
                "missing_chromium_binary",
                "missing_system_dependencies",
                "executable doesn't exist",
                "sandbox_or_permission_error",
                "launch_timeout",
            ]
        ):
            return "BROWSER_LAUNCH_FAILURE"

        # 2. Source unavailable
        if (http_status and http_status >= 500) or any(
            k in err_str
            for k in [
                "500",
                "502",
                "503",
                "504",
                "service unavailable",
                "bad gateway",
                "gateway timeout",
                "internal server error",
                "connection reset",
                "connection refused",
                "err_name_not_resolved",
                "nameresolutionerror",
                "getaddrinfo failed",
                "max retries exceeded",
                "source_unavailable",
            ]
        ):
            return "SOURCE_UNAVAILABLE"

        # 3. Document download or artifact validation failure
        if any(
            k in err_str
            for k in [
                "invalid_artifact",
                "validation failed",
                "download_failed",
                "empty bytes",
                "empty document",
                "corrupt",
                "artifact validation",
            ]
        ):
            return "VALIDATION_FAILURE"

        # 4. Candidates found but unconfident / rejected
        if candidates_found > 0 and candidates_accepted == 0:
            return "CANDIDATES_UNCONFIDENT"
        if any(
            k in err_str
            for k in [
                "candidates_unconfident",
                "candidate evaluation",
                "rejected",
                "confidence",
                "conflict",
            ]
        ):
            return "CANDIDATES_UNCONFIDENT"

        # 5. Page/API accessed but target publication not found
        if any(
            k in err_str
            for k in [
                "section_not_found",
                "target_not_found",
                "no relevant publication",
                "discovery did not yield candidate",
                "no candidate matched",
                "page_or_api_accessed_no_target",
            ]
        ):
            return "PAGE_OR_API_ACCESSED_NO_TARGET"

        # 6. Default to TECHNICAL_FAILURE
        return "TECHNICAL_FAILURE"

    def _record_403(self, url: Optional[str]) -> None:
        if url:
            self._restricted_urls.add(url)
            if url not in self.urls_403:
                self.urls_403.append(url)

    def _record_attempt(
        self,
        method: str,
        status: str,
        duration_ms: int,
        remarks: Optional[str] = None,
        category: Optional[str] = None,
        details: Optional[Dict[str, Any]] = None,
        url: Optional[str] = None,
        http_status: Optional[int] = None,
    ) -> None:
        """Record diagnostic details of an attempted acquisition method."""
        det = dict(details or {})
        eff_url = url or det.get("url")
        eff_http = http_status if http_status is not None else det.get("http_status")
        if category == "ACCESS_RESTRICTED" or eff_http == 403:
            if eff_url:
                self._record_403(eff_url)
            if eff_http is None:
                eff_http = 403
        attempt_record = {
            "method": method,
            "status": status,
            "duration_ms": duration_ms,
            "category": category or status,
            "classification": category or status,
            "url": eff_url,
            "http_status": eff_http,
            "remarks": remarks or "",
            "details": det,
        }
        self.attempted_methods.append(attempt_record)
        self.logger.info(
            "AutoScraper method attempt [%s] (%s): status=%s duration=%dms remarks=%s",
            method,
            category or status,
            status,
            duration_ms,
            remarks or "None",
        )

    def _validate_and_decode_bytes(
        self,
        c_bytes: bytes,
        mime: str,
        fn: str,
    ) -> Tuple[bool, str, Optional[str], bytes, str]:
        """Decode base64-wrapped PDF JSON if present and validate document artifact."""
        if c_bytes.strip().startswith(b'{"pdf":') or (mime and "json" in mime.lower() and b'"pdf"' in c_bytes[:200]):
            try:
                import json as _json
                import base64 as _base64

                _j_data = _json.loads(c_bytes.decode("utf-8", errors="replace"))
                if isinstance(_j_data, dict) and "pdf" in _j_data and isinstance(_j_data["pdf"], str):
                    c_bytes = _base64.b64decode(_j_data["pdf"])
                    mime = "application/pdf"
            except Exception:
                pass
        is_valid, art_t, err_msg = validate_document_artifact(c_bytes, mime_type=mime, filename=fn)
        return is_valid, art_t, err_msg, c_bytes, mime

    def _build_strategy_specs(
        self,
        target_url: str,
        entity_label: str,
    ) -> List[AutomatedStrategySpec]:
        """Build ordered list of independent automated acquisition strategies."""
        clean_url = target_url.lower().split("?")[0]
        is_direct_doc = any(
            clean_url.endswith(ext) for ext in (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip")
        )
        official_api = (
            getattr(self.hbs_table, "official_api_endpoint", None)
            or getattr(self.hbs_table, "api_url", None)
            or getattr(self.hbs_table, "api_endpoint", None)
            or getattr(self.hbs_table, "api_base_url", None)
        )
        looks_like_api = bool(
            official_api
            or "/api/" in target_url.lower()
            or "format=json" in target_url.lower()
            or target_url.lower().endswith(".json")
        )
        is_listing_config = bool(
            getattr(self.hbs_table, "target_type", None) == "PUBLICATION_LISTING"
            or getattr(self.hbs_table, "publication_parameters", None)
        )
        has_dash_params = bool(
            getattr(self.hbs_table, "dashboard_parameters", None)
            or (
                self.hbs_table
                and hasattr(self.hbs_table, "get_dashboard_parameters")
                and self.hbs_table.get_dashboard_parameters()
            )
        )
        parent_site_url = (
            getattr(self.hbs_table, "website_url", None)
            or getattr(self.source, "source_url", None)
            or ""
        ).strip()

        shared_state: Dict[str, Any] = {
            "is_client_side_shell": False,
            "html_meta": None,
            "adapter": get_discovery_adapter(
                self.source, self.hbs_table, target_url=target_url, http_client=self.http_client
            ),
        }

        def run_direct_document() -> AutomatedStrategyOutcome:
            doc_resp = self.safe_request(target_url, stream=True)
            fn = os.path.basename(clean_url)
            if doc_resp.status_code == 304:
                prev_c = getattr(self, "previous_content", b"")
                meta = PublicationMetadata(
                    source_name=entity_label,
                    publication_title=getattr(self.hbs_table, "publication_target", None)
                    or getattr(self.hbs_table, "table_name", fn),
                    publication_url=target_url,
                    document_url=target_url,
                    file_hash=getattr(self.previous_metadata, "file_hash", None)
                    if getattr(self, "previous_metadata", None)
                    else None,
                    http_status=304,
                    etag=doc_resp.headers.get("ETag")
                    or (getattr(self.previous_metadata, "etag", None) if getattr(self, "previous_metadata", None) else None),
                    last_modified=doc_resp.headers.get("Last-Modified")
                    or (
                        getattr(self.previous_metadata, "last_modified", None)
                        if getattr(self, "previous_metadata", None)
                        else None
                    ),
                    discovery_method="DIRECT_URL",
                    acquisition_mode="CONDITIONAL_304",
                    remarks="HTTP 304 Not Modified: Content has not changed.",
                )
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": prev_c, "metadata": meta, "method": "DIRECT_DOCUMENT"},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=304,
                    url=target_url,
                    error_message="Document not modified (HTTP 304).",
                )

            if doc_resp.status_code == 200:
                from scrapers.http_client import read_response_bytes_cancellable
                raw_doc_bytes = read_response_bytes_cancellable(doc_resp, url=target_url)
                if not raw_doc_bytes:
                    return AutomatedStrategyOutcome(
                        succeeded=False,
                        candidate_discovered=True,
                        artifact_acquired=False,
                        http_status=200,
                        url=target_url,
                        failure_category="DOWNLOAD_FAILED",
                        error_message="Direct document endpoint returned empty body.",
                    )
                mime = doc_resp.headers.get("Content-Type", "")
                is_valid, art_t, err_msg, c_bytes, mime = self._validate_and_decode_bytes(
                    raw_doc_bytes, mime, fn
                )
                if is_valid:
                    f_hash = calculate_sha256(c_bytes)
                    meta = PublicationMetadata(
                        source_name=entity_label,
                        publication_title=(
                            fn
                            if is_latest_target(getattr(self.hbs_table, "publication_target", None))
                            else (
                                getattr(self.hbs_table, "publication_target", None)
                                or getattr(self.hbs_table, "table_name", fn)
                            )
                        ),
                        publication_url=target_url,
                        document_url=target_url,
                        file_hash=f_hash,
                        file_size=len(c_bytes),
                        file_name=fn,
                        content_type=mime or f"application/{art_t.lower()}",
                        artifact_type=art_t,
                        http_status=200,
                        etag=doc_resp.headers.get("ETag"),
                        last_modified=doc_resp.headers.get("Last-Modified"),
                        discovery_method="DIRECT_URL",
                        acquisition_mode="DIRECT_DOCUMENT",
                        remarks=None,
                    )
                    return AutomatedStrategyOutcome(
                        succeeded=True,
                        artifact={"content": c_bytes, "metadata": meta, "method": "HTML"},
                        candidate_discovered=True,
                        artifact_acquired=True,
                        validation_passed=True,
                        http_status=200,
                        url=target_url,
                        error_message=f"Direct document URL ({art_t}) validated.",
                    )
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=False,
                    failure_category="INVALID_ARTIFACT",
                    error_message=f"Artifact validation failed: {err_msg}",
                    http_status=200,
                    url=target_url,
                )

            if doc_resp.status_code == 403:
                self._record_403(target_url)
            return AutomatedStrategyOutcome(
                succeeded=False,
                failure_category=classify_strategy_failure(http_status=doc_resp.status_code),
                error_message=f"HTTP {doc_resp.status_code}",
                http_status=doc_resp.status_code,
                url=target_url,
            )

        def run_api() -> AutomatedStrategyOutcome:
            api_endpoint = official_api or target_url
            api_kwargs = dict(self.kwargs)
            api_kwargs["target_url"] = api_endpoint
            api_scraper = APIScraper(self.source, hbs_table=self.hbs_table, **api_kwargs)
            raw_api = api_scraper.fetch()
            if not raw_api:
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    failure_category="API_SCHEMA_MISMATCH",
                    error_message="Empty API response.",
                    url=api_endpoint,
                )
            api_meta = api_scraper.extract_metadata(raw_api)
            if api_scraper.validate(api_meta) and api_meta.file_hash and api_meta.publication_title:
                api_meta.discovery_method = "API"
                api_meta.acquisition_mode = "API"
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": raw_api, "metadata": api_meta, "method": "API"},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=200,
                    url=api_endpoint,
                    error_message="Validated publication via official/public API.",
                )
            return AutomatedStrategyOutcome(
                succeeded=False,
                candidate_discovered=bool(api_meta.publication_title),
                artifact_acquired=True,
                validation_passed=False,
                failure_category=classify_strategy_failure(remarks=api_meta.remarks),
                error_message=api_meta.remarks or "API response did not validate.",
                url=api_endpoint,
            )

        def run_static_html() -> AutomatedStrategyOutcome:
            html_kwargs = dict(self.kwargs)
            html_kwargs["http_client"] = self.http_client
            html_kwargs["allow_discovery_adapter"] = False
            if getattr(self, "landing_content", None) is not None:
                html_kwargs["landing_content"] = self.landing_content
            html_scraper = HTMLScraper(self.source, hbs_table=self.hbs_table, **html_kwargs)

            if getattr(self, "landing_content", None) is not None:
                raw_html = self.landing_content
            else:
                raw_html = html_scraper.fetch()
                if getattr(html_scraper, "_response", None) is not None:
                    self._response = html_scraper._response

            if not raw_html:
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    failure_category="NO_MATCHING_CANDIDATE",
                    error_message="Empty HTML response",
                    url=target_url,
                )

            self.landing_content = raw_html
            html_soup = BeautifulSoup(raw_html, "html.parser")
            is_shell = is_javascript_shell(html_soup)
            shared_state["is_client_side_shell"] = is_shell

            html_meta = html_scraper.extract_metadata(raw_html)
            shared_state["html_meta"] = html_meta

            if html_scraper.validate(html_meta) and html_meta.file_hash and html_meta.publication_title:
                effective_method = html_meta.discovery_method or "HTML"
                if effective_method in ("DISCOVERY_ADAPTER", "API"):
                    effective_method = "API"
                elif effective_method in ("BROWSER", "PLAYWRIGHT"):
                    effective_method = "BROWSER"
                else:
                    effective_method = "HTML"

                downloaded_doc = getattr(html_scraper, "_downloaded_content", None)
                content_to_return = downloaded_doc if downloaded_doc is not None else raw_html
                html_meta.discovery_method = effective_method
                html_meta.acquisition_mode = effective_method
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": content_to_return, "metadata": html_meta, "method": effective_method},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=200,
                    url=target_url,
                    error_message=html_meta.remarks or f"Extracted publication via {effective_method}.",
                )

            status_note = html_meta.remarks or "Validation failed"
            if is_shell:
                status_note = "Client-side JavaScript shell detected"
            cand_f = getattr(html_meta, "candidates_found", 0) or len(getattr(html_meta, "accepted_candidates", []) or [])
            cand_a = len(getattr(html_meta, "accepted_candidates", []) or [])
            return AutomatedStrategyOutcome(
                succeeded=False,
                candidate_discovered=cand_f > 0,
                artifact_acquired=False,
                validation_passed=False,
                failure_category=classify_strategy_failure(
                    remarks=status_note, candidates_found=cand_f, candidates_accepted=cand_a
                ),
                error_message=status_note,
                url=target_url,
            )

        def run_publication_listing() -> AutomatedStrategyOutcome:
            listing_scraper = PublicationListingScraper(self.source, hbs_table=self.hbs_table, **self.kwargs)
            raw_listing = listing_scraper.fetch()
            if not raw_listing:
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    failure_category="NO_MATCHING_CANDIDATE",
                    error_message="Empty publication listing response",
                    url=target_url,
                )
            list_meta = listing_scraper.extract_metadata(raw_listing)
            if listing_scraper.validate(list_meta) and list_meta.file_hash:
                list_meta.discovery_method = "HTML"
                list_meta.acquisition_mode = "HTML"
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": raw_listing, "metadata": list_meta, "method": "HTML"},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=200,
                    url=target_url,
                    error_message="Acquired publication listing artifact via static HTML.",
                )
            return AutomatedStrategyOutcome(
                succeeded=False,
                candidate_discovered=bool(list_meta.publication_title),
                artifact_acquired=True,
                validation_passed=False,
                failure_category=classify_strategy_failure(remarks=list_meta.remarks),
                error_message=list_meta.remarks or "Listing validation failed",
                url=target_url,
            )

        def run_portal_adapter() -> AutomatedStrategyOutcome:
            adapter = shared_state["adapter"]
            discovery_res = adapter.discover()
            if not (discovery_res.success and discovery_res.selected_candidate):
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=bool(
                        discovery_res.diagnostics and discovery_res.diagnostics.candidates_found > 0
                    ),
                    failure_category=classify_strategy_failure(
                        remarks=discovery_res.remarks,
                        candidates_found=discovery_res.diagnostics.candidates_found if discovery_res.diagnostics else 0,
                    ),
                    error_message=discovery_res.remarks or "Adapter discovery did not yield candidate.",
                    url=target_url,
                )

            selected = discovery_res.selected_candidate
            doc_url = selected.get("document_url") or selected.get("url")
            method_used = getattr(discovery_res, "discovery_method", None) or "API"

            if getattr(discovery_res, "raw_content", None) is not None and len(discovery_res.raw_content) > 0:
                c_bytes = discovery_res.raw_content
                fn = selected.get("file_name") or "dataset.csv"
                art_t = selected.get("artifact_type") or "CSV"
                mime = selected.get("content_type") or (
                    "application/pdf"
                    if art_t == "PDF"
                    else "text/csv"
                    if art_t == "CSV"
                    else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                    if art_t == "XLSX"
                    else "application/vnd.ms-excel"
                    if art_t == "XLS"
                    else "application/json"
                )
                f_hash = selected.get("file_hash") or calculate_sha256(c_bytes)
                meta = PublicationMetadata(
                    source_name=entity_label,
                    publication_title=selected.get("title"),
                    publication_url=target_url,
                    document_url=doc_url or target_url,
                    file_hash=f_hash,
                    file_size=len(c_bytes),
                    file_name=fn,
                    content_type=mime,
                    artifact_type=art_t,
                    http_status=200,
                    publication_date=selected.get("date"),
                    publication_year=selected.get("end_year") or selected.get("year"),
                    publication_period=selected.get("period"),
                    discovery_method=method_used,
                    acquisition_mode=method_used,
                    remarks=None,
                    candidates_found=discovery_res.diagnostics.candidates_found
                    if discovery_res.diagnostics
                    else len(discovery_res.candidates),
                    accepted_candidates=discovery_res.candidates,
                    rejected_candidates=[],
                    section_found=True,
                    raw_metadata={
                        "diagnostics": discovery_res.diagnostics.to_dict() if discovery_res.diagnostics else {},
                        "content_hash": selected.get("content_hash"),
                        "effective_filters": selected.get("effective_filters"),
                        "record_count": selected.get("record_count"),
                        "unique_states_count": selected.get("unique_states_count"),
                        "geographic_coverage": selected.get("geographic_coverage"),
                        "dataset_inspection": selected.get("dataset_inspection"),
                        "stage_timings_ms": selected.get("stage_timings_ms"),
                        "download_mechanism": selected.get("download_mechanism"),
                        "navigation_path": selected.get("navigation_path"),
                        "viewer_url": selected.get("viewer_url"),
                        "file_size": len(c_bytes),
                        "artifact_type": art_t,
                        "content_type": mime,
                    },
                )
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": c_bytes, "metadata": meta, "method": method_used},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=200,
                    url=doc_url or target_url,
                    error_message=f"Acquired via {adapter.__class__.__name__}",
                )

            if not doc_url:
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=True,
                    artifact_acquired=False,
                    failure_category="DOWNLOAD_FAILED",
                    error_message="Adapter selected candidate without document_url.",
                    url=target_url,
                )

            doc_resp = self.safe_request(doc_url, stream=True)
            if doc_resp.status_code != 200 or not doc_resp.content:
                if doc_resp.status_code == 403:
                    self._record_403(doc_url)
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=True,
                    artifact_acquired=False,
                    failure_category=classify_strategy_failure(http_status=doc_resp.status_code),
                    error_message=f"Document download HTTP {doc_resp.status_code}",
                    http_status=doc_resp.status_code,
                    url=doc_url,
                )

            mime = doc_resp.headers.get("Content-Type", "")
            disp = doc_resp.headers.get("Content-Disposition", "")
            fn = disp.split("filename=")[-1].strip('"\' ') if "filename=" in disp else ""
            if not fn:
                fn = os.path.basename(urlparse(doc_url).path)

            is_valid, art_t, err_msg, c_bytes, mime = self._validate_and_decode_bytes(
                doc_resp.content, mime, fn
            )
            if not is_valid:
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=False,
                    failure_category="INVALID_ARTIFACT",
                    error_message=f"Artifact validation rejected: {err_msg}",
                    http_status=200,
                    url=doc_url,
                )

            f_hash = calculate_sha256(c_bytes)
            meta = PublicationMetadata(
                source_name=entity_label,
                publication_title=selected.get("title"),
                publication_url=target_url,
                document_url=doc_url,
                file_hash=f_hash,
                file_size=len(c_bytes),
                file_name=fn,
                content_type=mime or f"application/{art_t.lower()}",
                artifact_type=art_t,
                http_status=200,
                publication_date=selected.get("date"),
                publication_year=selected.get("end_year") or selected.get("year"),
                publication_period=selected.get("period"),
                discovery_method=method_used,
                acquisition_mode=method_used,
                remarks=None,
                candidates_found=discovery_res.diagnostics.candidates_found
                if discovery_res.diagnostics
                else len(discovery_res.candidates),
                accepted_candidates=discovery_res.candidates,
                rejected_candidates=[],
                section_found=True,
                raw_metadata={"diagnostics": discovery_res.diagnostics.to_dict() if discovery_res.diagnostics else {}},
            )
            return AutomatedStrategyOutcome(
                succeeded=True,
                artifact={"content": c_bytes, "metadata": meta, "method": method_used},
                candidate_discovered=True,
                artifact_acquired=True,
                validation_passed=True,
                http_status=200,
                url=doc_url,
                error_message=f"Acquired via {adapter.__class__.__name__}",
            )

        def run_generic_paginated_discovery() -> AutomatedStrategyOutcome:
            from scrapers.generic_discovery_engine import GenericInteractiveDiscoveryEngine

            pub_target = (
                getattr(self.hbs_table, "publication_target", None)
                or getattr(self.hbs_table, "publication_name", None)
                or getattr(self.source, "publication_name", None)
                or ""
            )
            engine = GenericInteractiveDiscoveryEngine(http_client=self.http_client)
            outcome = engine.discover_and_acquire(
                source_url=target_url,
                publication_target=pub_target,
                table_name=None,
                organization=getattr(self.hbs_table, "organization", None)
                or getattr(self.source, "organization", None),
                publication_section=getattr(self.hbs_table, "publication_section", None),
                preferred_language=getattr(self.hbs_table, "preferred_language", None) or "English",
                expected_format=getattr(self.hbs_table, "publication_type", None),
                acquire_document=True,
                allow_browser=allow_browser,
            )
            if outcome.success and outcome.raw_content and outcome.selected_candidate:
                sel = outcome.selected_candidate
                meta = PublicationMetadata(
                    source_name=entity_label,
                    publication_title=sel.title,
                    publication_url=target_url,
                    document_url=sel.document_url,
                    file_hash=outcome.sha256,
                    file_size=len(outcome.raw_content),
                    file_name=sel.document_url.split("?")[0].rsplit("/", 1)[-1] or "document",
                    content_type=f"application/{(outcome.detected_format or 'pdf').lower()}",
                    artifact_type=outcome.detected_format or "PDF",
                    http_status=200,
                    publication_year=sel.end_year or sel.start_year,
                    publication_period=sel.period,
                    discovery_method="GENERIC_PAGINATED_DISCOVERY",
                    acquisition_mode="GENERIC_PAGINATED_DISCOVERY",
                    candidates_found=len(outcome.candidates),
                    accepted_candidates=[c.to_dict() for c in outcome.candidates[:10]],
                    section_found=True,
                    raw_metadata={"diagnostics": outcome.diagnostics.to_dict() if outcome.diagnostics else {}},
                )
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": outcome.raw_content, "metadata": meta, "method": "GENERIC_PAGINATED_DISCOVERY"},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=200,
                    url=sel.document_url,
                    error_message=outcome.remarks,
                )
            return AutomatedStrategyOutcome(
                succeeded=False,
                candidate_discovered=bool(outcome.candidates),
                artifact_acquired=False,
                failure_category=outcome.status or "DISCOVERY_FAILED",
                error_message=outcome.remarks or "Generic paginated discovery did not acquire document.",
                url=target_url,
            )

        def _execute_universal_discovery(site_url: str) -> AutomatedStrategyOutcome:
            from scrapers.universal_discovery import UniversalDiscoveryEngine

            pub_target = (
                getattr(self.hbs_table, "publication_target", None)
                or getattr(self.hbs_table, "publication_name", None)
                or getattr(self.source, "publication_name", None)
            )
            univ_engine = UniversalDiscoveryEngine(
                url=site_url,
                target_publication=pub_target,
                mode="monitor_specific",
                http_client=self.http_client,
                timeout_seconds=self.timeout_seconds,
                resolve_dns=True,
                skip_http_urls=set(self._restricted_urls),
                table_name=None,
                publication_keywords=getattr(self.hbs_table, "publication_keywords", None),
                organization=getattr(self.hbs_table, "organization", None)
                or getattr(self.source, "organization", None),
            )
            univ_res = univ_engine.inspect()
            for u403 in getattr(univ_res, "urls_403", []) or []:
                self._record_403(u403)

            if not (univ_res.status in ("SUCCESS", "AMBIGUOUS") and univ_res.selected_candidate and univ_res.document_validated):
                is_univ_403 = (
                    getattr(univ_res, "status", "") == "ACCESS_DENIED"
                    or getattr(univ_res, "final_classification", "") == "ACCESS_RESTRICTED"
                )
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=getattr(univ_res, "candidates_found", 0) > 0,
                    artifact_acquired=False,
                    validation_passed=False,
                    failure_category="ACCESS_RESTRICTED" if is_univ_403 else "NO_MATCHING_CANDIDATE",
                    error_message=getattr(univ_res, "matching_explanation", None)
                    or f"Universal discovery yielded {getattr(univ_res, 'candidates_found', 0)} candidates.",
                    http_status=403 if is_univ_403 else getattr(univ_res, "http_status", None),
                    url=site_url,
                )

            sel = univ_res.selected_candidate
            dl_resp = self.safe_request(sel.document_url)
            if dl_resp.status_code != 200 or not dl_resp.content:
                if dl_resp.status_code == 403:
                    self._record_403(sel.document_url)
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=True,
                    artifact_acquired=False,
                    validation_passed=False,
                    failure_category=classify_strategy_failure(http_status=dl_resp.status_code),
                    error_message=f"Candidate download HTTP {dl_resp.status_code}",
                    http_status=dl_resp.status_code,
                    url=sel.document_url,
                )

            fn = os.path.basename(urlparse(sel.document_url).path)
            mime = dl_resp.headers.get("Content-Type", "")
            is_valid, art_t, err_msg, c_bytes, mime = self._validate_and_decode_bytes(
                dl_resp.content, mime, fn
            )
            if not is_valid:
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=False,
                    failure_category="INVALID_ARTIFACT",
                    error_message=f"Artifact validation rejected: {err_msg}",
                    http_status=200,
                    url=sel.document_url,
                )

            method_used = sel.discovery_method or "UNIVERSAL_DISCOVERY"
            meta = PublicationMetadata(
                source_name=entity_label,
                publication_title=sel.title,
                publication_url=site_url,
                document_url=sel.document_url,
                file_hash=sel.sha256 or calculate_sha256(c_bytes),
                file_size=len(c_bytes),
                file_name=fn,
                content_type=mime or f"application/{(art_t or sel.format or 'pdf').lower()}",
                artifact_type=art_t or sel.format,
                http_status=200,
                publication_date=sel.publication_date,
                publication_year=sel.publication_year,
                publication_period=sel.publication_period,
                discovery_method=method_used,
                acquisition_mode=method_used,
                remarks=None,
                candidates_found=univ_res.candidates_found,
                accepted_candidates=[c.to_dict() for c in univ_res.candidates],
                rejected_candidates=[],
                section_found=True,
                raw_metadata={
                    "urls_403": list(self.urls_403),
                    "final_classification": "SUCCESS",
                },
            )
            return AutomatedStrategyOutcome(
                succeeded=True,
                artifact={"content": c_bytes, "metadata": meta, "method": method_used},
                candidate_discovered=True,
                artifact_acquired=True,
                validation_passed=True,
                http_status=200,
                url=sel.document_url,
                error_message=f"Acquired via Universal Discovery ({method_used})",
            )

        def run_headless_browser() -> AutomatedStrategyOutcome:
            pw_kwargs = dict(self.kwargs)
            pw_kwargs["target_url"] = target_url
            pw_kwargs["hbs_table"] = self.hbs_table
            pw_scraper = PlaywrightScraper(self.source, **pw_kwargs)
            pw_bytes = pw_scraper.fetch()
            if not pw_bytes:
                pw_meta = pw_scraper.extract_metadata(b"")
                pw_cat = getattr(pw_scraper, "last_failure_category", None) or classify_strategy_failure(
                    remarks=pw_meta.remarks
                )
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    failure_category=pw_cat,
                    error_message=pw_meta.remarks or "Playwright returned empty bytes.",
                    url=target_url,
                )

            pw_meta = pw_scraper.extract_metadata(pw_bytes)
            if pw_scraper.validate(pw_meta) and pw_meta.file_hash and pw_meta.publication_title:
                sub_m = getattr(pw_scraper, "successful_sub_method", None) or "BROWSER"
                pw_meta.discovery_method = sub_m
                pw_meta.acquisition_mode = "BROWSER"
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": pw_bytes, "metadata": pw_meta, "method": "BROWSER"},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=200,
                    url=target_url,
                    error_message=f"Acquired via Playwright ({sub_m}, {pw_meta.artifact_type or 'PDF'}).",
                    details={"sub_method": sub_m},
                )
            pw_cat = getattr(pw_scraper, "last_failure_category", None) or classify_strategy_failure(
                remarks=pw_meta.remarks
            )
            return AutomatedStrategyOutcome(
                succeeded=False,
                candidate_discovered=bool(pw_meta.publication_title),
                artifact_acquired=True,
                validation_passed=False,
                failure_category=pw_cat,
                error_message=pw_meta.remarks or "Playwright metadata validation failed.",
                url=target_url,
            )

        def run_dashboard() -> AutomatedStrategyOutcome:
            dash_scraper = DashboardScraper(
                self.source, target_url=target_url, hbs_table=self.hbs_table, **self.kwargs
            )
            dash_bytes = dash_scraper.fetch()
            if not dash_bytes:
                return AutomatedStrategyOutcome(
                    succeeded=False,
                    failure_category="NO_MATCHING_CANDIDATE",
                    error_message="Dashboard scraper returned empty bytes.",
                    url=target_url,
                )
            dash_meta = dash_scraper.extract_metadata(dash_bytes)
            if dash_scraper.validate(dash_meta) and dash_meta.file_hash:
                dash_meta.discovery_method = "DASHBOARD"
                dash_meta.acquisition_mode = "DASHBOARD"
                return AutomatedStrategyOutcome(
                    succeeded=True,
                    artifact={"content": dash_bytes, "metadata": dash_meta, "method": "DASHBOARD"},
                    candidate_discovered=True,
                    artifact_acquired=True,
                    validation_passed=True,
                    http_status=200,
                    url=target_url,
                    error_message="Acquired via interactive dashboard scraper.",
                )
            return AutomatedStrategyOutcome(
                succeeded=False,
                candidate_discovered=True,
                artifact_acquired=True,
                validation_passed=False,
                failure_category=classify_strategy_failure(remarks=dash_meta.remarks),
                error_message=dash_meta.remarks or "Dashboard validation failed",
                url=target_url,
            )

        allow_browser = getattr(settings, "allow_browser_fallback", True)

        def _skip_if_direct_403() -> tuple[bool, str]:
            if is_direct_doc and target_url in self.urls_403:
                return False, "Skipped: direct document URL returned HTTP 403"
            return True, ""

        return [
            AutomatedStrategySpec(
                name="Direct HTTP",
                is_applicable=lambda: (
                    (True, "") if is_direct_doc else (False, "URL is not a direct document link")
                ),
                not_applicable_status="NOT_APPLICABLE",
                execute=run_direct_document,
            ),
            AutomatedStrategySpec(
                name="Configured API",
                is_applicable=lambda: (
                    (True, "") if looks_like_api else (False, "No API endpoint configured")
                ),
                not_applicable_status="NOT_APPLICABLE",
                execute=run_api,
            ),
            AutomatedStrategySpec(
                name="Portal adapter",
                is_applicable=lambda: (
                    (True, "") if shared_state["adapter"] is not None else (False, "not applicable")
                ),
                not_applicable_status="SKIPPED",
                execute=run_portal_adapter,
            ),
            AutomatedStrategySpec(
                name="Static HTML",
                is_applicable=_skip_if_direct_403,
                not_applicable_status="SKIPPED",
                execute=run_static_html,
            ),
            AutomatedStrategySpec(
                name="Publication Listing",
                is_applicable=lambda: (
                    _skip_if_direct_403()
                    if is_listing_config
                    else (False, "Not a publication listing configuration")
                ),
                not_applicable_status="NOT_APPLICABLE" if not is_listing_config else "SKIPPED",
                execute=run_publication_listing,
            ),
            AutomatedStrategySpec(
                name="SPA/API discovery",
                is_applicable=_skip_if_direct_403,
                not_applicable_status="SKIPPED",
                execute=lambda: _execute_universal_discovery(target_url),
            ),
            AutomatedStrategySpec(
                name="Generic paginated discovery",
                is_applicable=_skip_if_direct_403,
                not_applicable_status="SKIPPED",
                execute=run_generic_paginated_discovery,
            ),
            AutomatedStrategySpec(
                name="Headless browser",
                is_applicable=lambda: (
                    _skip_if_direct_403()
                    if allow_browser
                    else (False, "disabled by configuration")
                ),
                not_applicable_status="SKIPPED",
                execute=run_headless_browser,
            ),
            AutomatedStrategySpec(
                name="Dashboard scraper",
                is_applicable=lambda: (
                    (True, "") if has_dash_params else (False, "no dashboard parameters configured")
                ),
                not_applicable_status="NOT_APPLICABLE",
                execute=run_dashboard,
            ),
            AutomatedStrategySpec(
                name="Parent site discovery",
                is_applicable=lambda: (
                    (True, "")
                    if (parent_site_url and parent_site_url != target_url)
                    else (False, "no separate parent website URL")
                ),
                not_applicable_status="NOT_APPLICABLE",
                execute=lambda: _execute_universal_discovery(parent_site_url),
            ),
        ]

    def fetch(self) -> bytes:
        """Execute the multi-method acquisition strategy and return document bytes."""
        import uuid as _uuid

        self.attempted_methods.clear()
        self.successful_acquisition_method = None
        self.diagnostic_reason = None
        self.final_classification = None
        self.failure_classification = None
        self.execution_id = str(_uuid.uuid4())
        self.urls_403.clear()
        self._restricted_urls.clear()
        initial_403 = self.kwargs.get("initial_http_403_url")
        if initial_403:
            self._record_403(initial_403)
        self._acquired_content = None
        self._acquired_metadata = None
        self.strategy_pipeline_result = None

        target_url = (
            self.target_url
            or getattr(self.hbs_table, "monitoring_endpoint_url", None)
            or getattr(self.source, "source_url", "")
        )
        if not target_url:
            raise ScraperError("AutoScraper: Target URL is empty.")

        entity_label = getattr(self.hbs_table, "table_number", self.source.source_name)
        self.logger.info(
            "AutoScraper: Starting automatic publication-source acquisition for %s (URL: %s)...",
            entity_label,
            target_url,
        )

        runner = AutomatedStrategyRunner(context_label=str(entity_label))
        pipeline_res = runner.run(self._build_strategy_specs(target_url, str(entity_label)))
        self.strategy_pipeline_result = pipeline_res

        for att in pipeline_res.attempts:
            self._record_attempt(
                method=att.strategy_name,
                status=att.status,
                duration_ms=att.duration_ms,
                remarks=att.error_message,
                category=att.failure_category or att.status,
                details={
                    **att.details,
                    "execution_order": att.execution_order,
                    "started_at": att.started_at,
                    "finished_at": att.finished_at,
                    "exception_type": att.exception_type,
                    "candidate_discovered": att.candidate_discovered,
                    "artifact_acquired": att.artifact_acquired,
                    "validation_passed": att.validation_passed,
                },
                url=att.url,
                http_status=att.http_status,
            )

        if pipeline_res.success and isinstance(pipeline_res.artifact, dict):
            c_bytes = pipeline_res.artifact["content"]
            meta = pipeline_res.artifact["metadata"]
            win_method = pipeline_res.artifact["method"]
            self.successful_acquisition_method = win_method
            self.final_classification = "SUCCESS"
            self.diagnostic_reason = f"Acquired via {pipeline_res.winning_strategy}."
            if not isinstance(meta.raw_metadata, dict):
                meta.raw_metadata = {}
            meta.raw_metadata["execution_id"] = self.execution_id
            meta.raw_metadata["attempted_methods"] = list(self.attempted_methods)
            meta.raw_metadata["strategy_diagnostics"] = pipeline_res.to_diagnostics_list()
            meta.raw_metadata["pipeline_summary"] = pipeline_res.format_summary("NOT_REQUIRED")
            meta.raw_metadata["urls_403"] = list(self.urls_403)
            self._acquired_content = c_bytes
            self._acquired_metadata = meta
            return c_bytes

        # -------------------------------------------------------------
        # Stage 7: Exhausted all methods - Compile Failure Diagnostics
        # -------------------------------------------------------------
        attempted_summary = ", ".join(f"{a['method']}:{a['status']}" for a in self.attempted_methods)
        per_method_summary = " | ".join(
            f"{a['method']} [{a.get('category', a['status'])}]: {a['remarks']}"
            for a in self.attempted_methods
            if a.get('remarks')
        )
        last_remarks = self.attempted_methods[-1]["remarks"] if self.attempted_methods else "No methods attempted"
        failure_reason = f"Automatic acquisition failed across methods [{attempted_summary}]. Diagnostics: {per_method_summary or last_remarks}"

        self.logger.warning("AutoScraper FAILURE for %s: %s", entity_label, failure_reason)
        self.successful_acquisition_method = None
        self.diagnostic_reason = failure_reason

        # Determine best HTTP status and canonical classification from attempts
        failure_http_status = 500
        has_403 = bool(self.urls_403) or any(
            a.get("category") == "ACCESS_RESTRICTED" or a.get("http_status") == 403 or "403" in str(a.get("remarks", ""))
            for a in self.attempted_methods
        )
        for a in self.attempted_methods:
            rem = a.get("remarks", "")
            if a.get("http_status") == 403 or a.get("category") == "ACCESS_RESTRICTED" or "403" in rem:
                failure_http_status = 403
                break
            elif "503" in rem:
                failure_http_status = 503
                break
            elif "502" in rem:
                failure_http_status = 502
                break
            elif "504" in rem:
                failure_http_status = 504
                break

        if has_403:
            self.final_classification = "ACCESS_RESTRICTED"
        elif any(a.get("category") == "BROWSER_LAUNCH_FAILURE" for a in self.attempted_methods):
            self.final_classification = "BROWSER_LAUNCH_FAILED"
        elif any("EXPORT_CONTROL_NOT_READY" in str(a.get("remarks", "")) for a in self.attempted_methods):
            self.final_classification = "EXPORT_CONTROL_NOT_READY"
        elif any("VIEWER_NOT_READY" in str(a.get("remarks", "")) for a in self.attempted_methods):
            self.final_classification = "VIEWER_NOT_READY"
        elif any("DOWNLOAD_FAILED" in str(a.get("remarks", "")) for a in self.attempted_methods):
            self.final_classification = "DOWNLOAD_FAILED"
        elif any(
            a.get("category") == "VALIDATION_FAILURE" or "INVALID_ARTIFACT" in str(a.get("remarks", ""))
            for a in self.attempted_methods
        ):
            self.final_classification = "INVALID_ARTIFACT"
        elif any("CANDIDATE_MISMATCH" in str(a.get("remarks", "")) or "TITLE_MISMATCH" in str(a.get("remarks", "")) for a in self.attempted_methods):
            self.final_classification = "CANDIDATE_MISMATCH"
        elif any("SECTION_NOT_FOUND" in str(a.get("remarks", "")) for a in self.attempted_methods):
            self.final_classification = "SECTION_NOT_FOUND"
        elif any(a.get("category") == "SOURCE_UNAVAILABLE" for a in self.attempted_methods):
            self.final_classification = "SOURCE_UNAVAILABLE"
        else:
            self.final_classification = "DISCOVERY_FAILED"

        from scrapers.universal_discovery import classify_failure_code
        self.failure_classification = classify_failure_code(
            http_status=failure_http_status,
            classification=self.final_classification,
            remarks=failure_reason,
        )
        self._acquired_content = None
        self._acquired_metadata = PublicationMetadata(
            source_name=entity_label,
            publication_title=None,
            publication_url=target_url,
            document_url=None,
            file_hash=None,
            file_size=0,
            http_status=failure_http_status,
            discovery_method=None,
            acquisition_mode="AUTO_DETECT_FAILED",
            remarks=failure_reason,
            candidates_found=0,
            accepted_candidates=[],
            rejected_candidates=[],
            raw_metadata={
                "execution_id": self.execution_id,
                "attempted_methods": self.attempted_methods,
                "strategy_diagnostics": pipeline_res.to_diagnostics_list(),
                "pipeline_summary": pipeline_res.format_summary("REQUIRED"),
                "failure_reason": failure_reason,
                "urls_403": list(self.urls_403),
                "final_classification": self.final_classification,
                "failure_classification": self.failure_classification,
            },
        )
        return b""

    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        """Return the extracted publication metadata populated during fetch()."""
        if self._acquired_metadata is not None:
            return self._acquired_metadata

        # Fallback if extract_metadata called directly
        target_url = (
            self.target_url
            or getattr(self.hbs_table, "monitoring_endpoint_url", None)
            or getattr(self.source, "source_url", "")
        )
        entity_label = getattr(self.hbs_table, "table_number", self.source.source_name)
        return PublicationMetadata(
            source_name=entity_label,
            publication_url=target_url,
            remarks="AutoScraper did not produce metadata.",
            raw_metadata={"attempted_methods": self.attempted_methods},
        )

    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate whether acquisition was successful.

        Guarantees that a failed discovery, timeout, download, or invalid artifact
        returns False and never produces a false NO_CHANGE / valid baseline.
        """
        if not metadata:
            return False
        if metadata.remarks and any(
            err in metadata.remarks
            for err in [
                "failed",
                "FAILED",
                "DYNAMIC_PAGE_UNRESOLVED",
                "SECTION_NOT_FOUND",
                "DISCOVERY_FAILED",
                "TARGET_NOT_FOUND",
                "DOWNLOAD_FAILED",
                "INVALID_ARTIFACT",
                "EXPORT_CONTROL_NOT_READY",
                "VIEWER_NOT_READY",
                "ACCESS_RESTRICTED",
                "EMPTY_EXPORT",
                "rejected",
            ]
        ):
            return False
        if not metadata.file_hash or not metadata.publication_title:
            return False
        return True


__all__ = ["AutoScraper"]
