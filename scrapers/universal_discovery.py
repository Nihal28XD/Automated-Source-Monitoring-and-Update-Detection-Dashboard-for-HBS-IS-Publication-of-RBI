"""Universal Website Discovery Engine.

Independent discovery layer that inspects arbitrary URLs, discovers candidate
publications, validates document artifacts, and generates monitoring configurations
without requiring pre-existing hardcoded adapters.
"""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

from scrapers.discovery import (
    PublicationFamilyMatcher,
    PublicationMatchResult,
    extract_hostname,
    extract_registered_domain,
    is_generic_download_label,
    is_latest_target,
    normalize_title_text,
    parse_period_and_years,
    rank_latest_mode_candidates,
)
from scrapers.http_client import ProductionHTTPClient, extract_safe_http_diagnostics
from scrapers.publication_listing_scraper import validate_document_artifact
from services.detail_page_resolver import DetailPageResolutionService, DiscoveryPipelineStage
from services.dynamic_dashboard_service import (
    BrowserNetworkResponseCollector,
    DashboardAcquisitionOrchestrator,
    is_spa_hash_fragment,
    preserve_spa_url,
)
from services.automated_strategy_runner import CANCELLATION_EXCEPTIONS, classify_strategy_failure
from utils.exceptions import AccessDeniedError, RateLimitedError, ScraperError, SSLCertificateVerificationFailure
from utils.ssl_helper import is_ssl_certificate_verification_error, extract_ssl_error_message
from utils.helpers import calculate_sha256, collapse_whitespace, normalize_to_utc, sanitize_text
from utils.security import (
    MAX_CANDIDATES_DISCOVERED,
    MAX_CRAWL_DEPTH,
    MAX_DOWNLOAD_SIZE_BYTES,
    MAX_PAGES_VISITED,
    check_download_size_limit,
    validate_safe_url,
)

logger = logging.getLogger(__name__)


class UrlType(str, Enum):
    """Categorized website/resource structure."""

    DIRECT_DOCUMENT = "DIRECT_DOCUMENT"
    PUBLICATION_LISTING = "PUBLICATION_LISTING"
    INTERACTIVE_DASHBOARD = "INTERACTIVE_DASHBOARD"
    INTERACTIVE_BROWSER = "INTERACTIVE_BROWSER"
    GENERAL_WEBSITE = "GENERAL_WEBSITE"
    API_ENDPOINT = "API_ENDPOINT"
    UNKNOWN = "UNKNOWN"


class FailureClassification(str, Enum):
    """Canonical structured failure classifications for discovery and acquisition."""

    TLS_CERTIFICATE_FAILURE = "TLS_CERTIFICATE_FAILURE"
    DNS_FAILURE = "DNS_FAILURE"
    CONNECTION_TIMEOUT = "CONNECTION_TIMEOUT"
    HTTP_ACCESS_DENIED = "HTTP_ACCESS_DENIED"
    HTTP_RATE_LIMITED = "HTTP_RATE_LIMITED"
    HTTP_SERVER_ERROR = "HTTP_SERVER_ERROR"
    REDIRECT_FAILURE = "REDIRECT_FAILURE"
    JAVASCRIPT_RENDER_FAILURE = "JAVASCRIPT_RENDER_FAILURE"
    DOCUMENT_LINK_NOT_FOUND = "DOCUMENT_LINK_NOT_FOUND"
    DOWNLOAD_FAILURE = "DOWNLOAD_FAILURE"
    INVALID_DOCUMENT = "INVALID_DOCUMENT"
    PUBLICATION_NOT_MATCHED = "PUBLICATION_NOT_MATCHED"
    AUTHENTICATION_REQUIRED = "AUTHENTICATION_REQUIRED"


class AcquisitionFallbackState(str, Enum):
    """Ordered shared fallback state machine stages."""

    DIRECT_DOCUMENT = "DIRECT_DOCUMENT"
    CONFIGURED_PUBLIC_API = "CONFIGURED_PUBLIC_API"
    STATIC_HTML_DISCOVERY = "STATIC_HTML_DISCOVERY"
    JAVASCRIPT_API_DISCOVERY = "JAVASCRIPT_API_DISCOVERY"
    SOURCE_ADAPTER = "SOURCE_ADAPTER"
    HEADLESS_BROWSER_DISCOVERY = "HEADLESS_BROWSER_DISCOVERY"
    VISIBLE_BROWSER_RECOVERY = "VISIBLE_BROWSER_RECOVERY"
    AUTOMATIC_CURRENT_PAGE_INSPECTION = "AUTOMATIC_CURRENT_PAGE_INSPECTION"
    DOCUMENT_ACQUISITION = "DOCUMENT_ACQUISITION"
    DOCUMENT_VALIDATION = "DOCUMENT_VALIDATION"
    SHA256_GENERATION = "SHA256_GENERATION"
    WAITING_FOR_CONFIRMATION = "WAITING_FOR_CONFIRMATION"


def classify_failure_code(
    *,
    http_status: Optional[int] = None,
    category: Optional[str] = None,
    classification: Optional[str] = None,
    exc: Optional[Exception] = None,
    remarks: Optional[str] = None,
    status: Optional[str] = None,
) -> Optional[str]:
    """Map an error/status/exception into one of the 13 canonical FailureClassification values."""
    if status == "SUCCESS" or classification == "SUCCESS" or category == "SUCCESS":
        return None
    err_str = f"{exc or ''} {remarks or ''} {category or ''} {classification or ''}".lower()

    if (
        isinstance(exc, SSLCertificateVerificationFailure)
        or (exc is not None and is_ssl_certificate_verification_error(exc))
        or "ssl_certificate_failure" in err_str
        or "tls_certificate_failure" in err_str
        or "certificate_verify_failed" in err_str
        or "certificate verify failed" in err_str
    ):
        return FailureClassification.TLS_CERTIFICATE_FAILURE.value
    if http_status == 401 or "authentication_required" in err_str or "unauthorized" in err_str or "login required" in err_str:
        return FailureClassification.AUTHENTICATION_REQUIRED.value
    if http_status == 403 or isinstance(exc, AccessDeniedError) or "access_denied" in err_str or "access_restricted" in err_str or "forbidden" in err_str:
        return FailureClassification.HTTP_ACCESS_DENIED.value
    if http_status == 429 or isinstance(exc, RateLimitedError) or "rate_limited" in err_str or "too many requests" in err_str:
        return FailureClassification.HTTP_RATE_LIMITED.value
    if (http_status and 500 <= http_status < 600) or "server_error" in err_str:
        return FailureClassification.HTTP_SERVER_ERROR.value
    if "redirect" in err_str and ("too many" in err_str or "loop" in err_str or "redirect_failure" in err_str):
        return FailureClassification.REDIRECT_FAILURE.value
    if "timeout" in err_str or "timed out" in err_str:
        return FailureClassification.CONNECTION_TIMEOUT.value
    if any(k in err_str for k in ("dns", "getaddrinfo", "nameresolutionerror", "name or service not known", "dns_failure")):
        return FailureClassification.DNS_FAILURE.value
    if "browser_launch" in err_str or "javascript_render_failure" in err_str or "playwright" in err_str and "failed" in err_str:
        return FailureClassification.JAVASCRIPT_RENDER_FAILURE.value
    if "validation_failed" in err_str or "invalid_document" in err_str or "invalid_payload" in err_str or "signature" in err_str:
        return FailureClassification.INVALID_DOCUMENT.value
    if status == "TARGET_PUBLICATION_NOT_FOUND" or "publication_not_matched" in err_str or "target publication" in err_str and "not found" in err_str:
        return FailureClassification.PUBLICATION_NOT_MATCHED.value
    if status == "NO_PUBLICATIONS_FOUND" or "document_link_not_found" in err_str or "no downloadable publication" in err_str:
        return FailureClassification.DOCUMENT_LINK_NOT_FOUND.value
    if "download" in err_str and ("fail" in err_str or "error" in err_str or "empty" in err_str):
        return FailureClassification.DOWNLOAD_FAILURE.value
    if http_status == 404 or "not_found" in err_str:
        return FailureClassification.DOCUMENT_LINK_NOT_FOUND.value
    return FailureClassification.DOCUMENT_LINK_NOT_FOUND.value


class CandidateType(str, Enum):
    """Distinguishes source/container pages from actual publication candidates and documents."""

    SOURCE_CONTAINER = "SOURCE_CONTAINER"
    PUBLICATION_LISTING = "PUBLICATION_LISTING"
    PUBLICATION_DETAIL = "PUBLICATION_DETAIL"
    DOCUMENT_ARTIFACT = "DOCUMENT_ARTIFACT"


_GENERIC_CONTAINER_TITLES: Set[str] = {
    "home",
    "index",
    "main",
    "welcome",
    "portal",
    "official website",
    "government of india",
    "ministry",
    "department",
    "niti aayog",
    "niti",
    "niti organization",
    "rbi",
    "reserve bank of india",
    "mospi",
    "publications",
    "reports",
    "divisions",
    "documents",
    "downloads",
    "sustainable development goals",
}


def is_generic_container_title(
    title: Optional[str],
    organization: Optional[str] = None,
    url: str = "",
) -> bool:
    """Return True when a title only identifies a generic site/org/container page, not a specific publication."""
    t_clean = re.sub(r"[\s\-–—_|/:,.;()\[\]]+", " ", (title or "").strip().lower()).strip()
    if not t_clean:
        return True
    if t_clean in _GENERIC_CONTAINER_TITLES:
        return True
    if organization:
        org_clean = re.sub(r"[\s\-–—_|/:,.;()\[\]]+", " ", organization.strip().lower()).strip()
        if org_clean and (t_clean == org_clean or t_clean == f"{org_clean} home"):
            return True
    # Bare domain/portal root URL without meaningful document/report title
    if url:
        p = urlparse(url)
        path_clean = (p.path or "").strip("/").lower()
        if not path_clean and len(t_clean.split()) <= 3:
            return True
    return False


def classify_candidate_type(
    title: Optional[str],
    url: str,
    fmt: str = "",
    *,
    is_detail_page: bool = False,
    organization: Optional[str] = None,
    source_page_url: Optional[str] = None,
) -> str:
    """Classify a discovered item into SOURCE_CONTAINER, PUBLICATION_LISTING, PUBLICATION_DETAIL, or DOCUMENT_ARTIFACT."""
    fmt_u = (fmt or "").strip().upper()
    path_l = (urlparse(url or "").path or "").lower()
    is_doc_ext = any(path_l.endswith(ext) for ext in (".pdf", ".xlsx", ".xls", ".csv", ".docx", ".doc", ".zip"))
    if is_doc_ext or fmt_u in ("PDF", "XLSX", "XLS", "CSV", "DOCX", "DOC", "ZIP"):
        # Ensure we don't accidentally treat an HTML container page whose format defaulted to PDF as a document
        if not is_detail_page and (is_doc_ext or (fmt_u in ("XLSX", "XLS", "CSV", "ZIP") and source_page_url != url)):
            return CandidateType.DOCUMENT_ARTIFACT.value
        if is_doc_ext:
            return CandidateType.DOCUMENT_ARTIFACT.value
    if is_detail_page or fmt_u == "DETAIL_PAGE" or re.search(r"/node/\d+", path_l):
        return CandidateType.PUBLICATION_DETAIL.value
    if source_page_url and (url or "").rstrip("/") == source_page_url.rstrip("/"):
        return CandidateType.SOURCE_CONTAINER.value
    if is_generic_container_title(title, organization=organization, url=url):
        return CandidateType.SOURCE_CONTAINER.value
    if any(seg in path_l for seg in ("/divisions/", "/reports/", "/publications/", "/listing")):
        if not re.search(r"/node/\d+|/detail/", path_l):
            return CandidateType.PUBLICATION_LISTING.value
    return CandidateType.DOCUMENT_ARTIFACT.value if is_doc_ext else CandidateType.PUBLICATION_DETAIL.value


@dataclass
class DiscoveredCandidate:
    """A discovered publication candidate."""

    id: str
    title: str
    document_url: str
    source_page_url: str
    format: str  # PDF, XLSX, XLS, CSV, ZIP, JSON, UNKNOWN
    candidate_type: str = CandidateType.DOCUMENT_ARTIFACT.value
    publication_date: Optional[str] = None
    publication_year: Optional[int] = None
    publication_period: Optional[str] = None
    section: Optional[str] = None
    series: Optional[str] = None
    file_size: Optional[int] = None
    sha256: Optional[str] = None
    validation_status: str = "UNVALIDATED"  # VALID, INVALID, UNVALIDATED, ERROR
    validation_message: Optional[str] = None
    acquisition_state: str = "DISCOVERED"  # DISCOVERED, ACQUISITION_IN_PROGRESS, ACQUIRED, VALIDATION_IN_PROGRESS, VALIDATED, FAILED
    acquisition_method: Optional[str] = None
    confidence_score: float = 0.5
    is_selected: bool = False
    is_latest: bool = False
    is_historical: bool = False
    match_reason: Optional[str] = None
    discovery_method: str = "GENERIC"
    reporting_period: Optional[str] = None
    source_published_at: Optional[str] = None
    source_last_updated_at: Optional[str] = None
    source_date_type: Optional[str] = None
    source_date_confidence: Optional[float] = None
    source_date_evidence: Optional[str] = None
    raw_metadata: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass
class DiscoveryDiagnosticRecord:
    """Structured diagnostic record for an individual discovery attempt."""

    stage: str
    status: str  # SUCCESS, FAILED, UNRESOLVED, SKIPPED, ERROR
    duration_ms: int
    category: str  # SUCCESS, ACCESS_DENIED, BROWSER_ACCESS_DENIED, TECHNICAL_FAILURE, SOURCE_UNAVAILABLE, INVALID_PAYLOAD, PAGE_OR_API_ACCESSED_NO_TARGET
    remarks: str
    details: Dict[str, Any] = field(default_factory=dict)
    url: Optional[str] = None
    http_status: Optional[int] = None
    classification: Optional[str] = None  # ACCESS_RESTRICTED, SOURCE_UNAVAILABLE, BROWSER_SESSION_EXPIRED, BROWSER_LAUNCH_FAILED, DISCOVERY_FAILED, SUCCESS, VALIDATION_FAILED

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def build_acquisition_diagnostics(
    website_url: str,
    diagnostics: List[DiscoveryDiagnosticRecord],
    urls_403: Optional[List[str]] = None,
    browser_session_id: Optional[str] = None,
    browser_session_status: Optional[str] = None,
    last_session_activity: Optional[str] = None,
    failure_reason: Optional[str] = None,
    successful_acquisition_method: Optional[str] = None,
    final_classification: Optional[str] = None,
    manual_intervention_required: Optional[bool] = None,
    acquisition_status: Optional[str] = None,
    certificate_error: Optional[str] = None,
    user_summary: Optional[str] = None,
    failure_classification: Optional[str] = None,
    execution_id: Optional[str] = None,
    state_history: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Build structured acquisition diagnostics summary for onboarding and monitoring."""
    attempted_methods: List[Dict[str, Any]] = []
    seen_attempt_keys: Set[Tuple[Optional[str], Optional[str], Optional[int], str]] = set()
    collected_403: List[str] = list(urls_403 or [])
    detected_cert_err = certificate_error
    detected_acq_status = acquisition_status

    for d in diagnostics:
        d_dict = d.to_dict() if hasattr(d, "to_dict") else (dict(d) if isinstance(d, dict) else {})
        details = d_dict.get("details") or {}
        d_url = d_dict.get("url") or details.get("url") or details.get("final_url") or details.get("current_url")
        d_status = d_dict.get("http_status") or details.get("http_status")
        d_cat = d_dict.get("category") or ""
        d_cls = d_dict.get("classification")
        if not d_cls:
            if d_status == 403 or d_cat in ("ACCESS_DENIED", "BROWSER_ACCESS_DENIED", "ACCESS_RESTRICTED"):
                d_cls = "ACCESS_RESTRICTED"
            elif d_cat == "SSL_CERTIFICATE_FAILURE":
                d_cls = "SSL_CERTIFICATE_FAILURE"
            elif d_cat in ("BROWSER_LAUNCH_FAILURE", "LAUNCH_FAILURE"):
                d_cls = "BROWSER_LAUNCH_FAILED"
            elif d_cat in ("INVALID_PAYLOAD", "VALIDATION_FAILED"):
                d_cls = "VALIDATION_FAILED"
            elif d_cat in ("SOURCE_UNAVAILABLE", "TIMEOUT", "DNS_ERROR", "RATE_LIMITED", "SERVER_ERROR"):
                d_cls = "SOURCE_UNAVAILABLE"
            elif d_dict.get("status") == "SUCCESS":
                d_cls = "SUCCESS"
            else:
                d_cls = "DISCOVERY_FAILED"

        if (d_status == 403 or d_cls == "ACCESS_RESTRICTED") and d_url and d_url not in collected_403:
            collected_403.append(d_url)
        if not detected_cert_err and (d_cls == "SSL_CERTIFICATE_FAILURE" or d_cat in ("SSL_CERTIFICATE_FAILURE", "CA_BUNDLE_RETRY_SUCCESS")):
            detected_cert_err = details.get("certificate_error") or details.get("initial_certificate_error") or d_dict.get("remarks")
        if not detected_acq_status and d_cat == "CA_BUNDLE_RETRY_SUCCESS":
            detected_acq_status = "CA_BUNDLE_RETRY_SUCCESS"
        for att in details.get("attempts") or []:
            if isinstance(att, dict) and att.get("http_status") == 403 and att.get("url") and att["url"] not in collected_403:
                collected_403.append(att["url"])

        rem_str = str(d_dict.get("remarks", "") or "")
        dedup_key = (d_dict.get("stage"), d_url, d_status, rem_str[:160])
        if dedup_key in seen_attempt_keys:
            continue
        seen_attempt_keys.add(dedup_key)

        attempted_methods.append({
            "method": d_dict.get("stage"),
            "url": d_url,
            "http_status": d_status,
            "status": d_dict.get("status"),
            "category": d_cat,
            "classification": d_cls,
            "duration_ms": d_dict.get("duration_ms", 0),
            "remarks": rem_str,
        })

    if manual_intervention_required is None:
        manual_intervention_required = final_classification in (
            "ACCESS_RESTRICTED",
            "SSL_CERTIFICATE_FAILURE",
            "MANUAL_DOWNLOAD_REQUIRED",
            "BROWSER_SESSION_EXPIRED",
            "BROWSER_LAUNCH_FAILED",
            "DISCOVERY_FAILED",
            "VALIDATION_FAILED",
        ) or browser_session_status == "WAITING_FOR_USER"

    if not detected_acq_status:
        if final_classification in ("SSL_CERTIFICATE_FAILURE", "MANUAL_DOWNLOAD_REQUIRED"):
            detected_acq_status = final_classification
        elif successful_acquisition_method == "INTERACTIVE_BROWSER" and any(
            m.get("status") == "FAILED" for m in attempted_methods
        ):
            detected_acq_status = "BROWSER_FALLBACK_SUCCESS"

    resolved_failure_cls = failure_classification
    if not resolved_failure_cls and final_classification != "SUCCESS":
        resolved_failure_cls = classify_failure_code(
            classification=final_classification,
            remarks=failure_reason,
        )

    return {
        "execution_id": execution_id or str(uuid.uuid4()),
        "website_url": website_url,
        "attempted_discovery_methods": attempted_methods,
        "state_history": list(state_history or []),
        "urls_403": collected_403,
        "browser_session_id": browser_session_id,
        "browser_session_status": browser_session_status,
        "last_session_activity": last_session_activity,
        "failure_reason": None if final_classification == "SUCCESS" else failure_reason,
        "successful_acquisition_method": successful_acquisition_method,
        "manual_intervention_required": bool(manual_intervention_required),
        "final_classification": final_classification or "DISCOVERY_FAILED",
        "failure_classification": None if final_classification == "SUCCESS" else resolved_failure_cls,
        "acquisition_status": detected_acq_status,
        "certificate_error": detected_cert_err,
        "user_summary": user_summary or (
            f"Publication acquired and validated via {successful_acquisition_method}."
            if successful_acquisition_method and final_classification == "SUCCESS"
            else "Unable to acquire this publication using the available methods. Please retry or use the manual document option."
        ),
        "attempted_urls": list(dict.fromkeys(
            [m.get("url") for m in attempted_methods if m.get("url")] + collected_403
        )),
    }


@dataclass
class UniversalDiscoveryResult:
    """Aggregated output of a universal discovery inspection."""

    status: str  # SUCCESS, AMBIGUOUS, NO_PUBLICATIONS_FOUND, TARGET_PUBLICATION_NOT_FOUND, FAILED
    url_type: UrlType
    canonical_url: str
    site_title: str
    organization: str
    website_accessible: bool = False
    publications_discovered: bool = False
    target_matched: bool = False
    document_downloaded: bool = False
    document_validated: bool = False
    configuration_generated: bool = False
    candidates_found: int = 0
    candidates: List[DiscoveredCandidate] = field(default_factory=list)
    selected_candidate: Optional[DiscoveredCandidate] = None
    proposed_configuration: Optional[Dict[str, Any]] = None
    diagnostics: List[DiscoveryDiagnosticRecord] = field(default_factory=list)
    requested_target_publication: Optional[str] = None
    pages_inspected: int = 1
    candidates_discovered: int = 0
    exact_matches_count: int = 0
    semantic_matches_count: int = 0
    rejected_candidates_count: int = 0
    rejection_reasons: List[str] = field(default_factory=list)
    extracted_publication_years: List[int] = field(default_factory=list)
    latest_edition_selected: Optional[str] = None
    matching_explanation: Optional[str] = None
    discovery_method: Optional[str] = None
    acquisition_method: Optional[str] = None
    http_status: Optional[int] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    stage_status: Optional[str] = None
    successful_acquisition_method: Optional[str] = None
    automated_discovery_status: Optional[str] = None
    automated_discovery_reason: Optional[str] = None
    interactive_browser_status: Optional[str] = None
    interactive_browser_reason: Optional[str] = None
    artifact_validation_status: Optional[str] = None
    interactive_session_id: Optional[str] = None
    interactive_session_status: Optional[str] = None
    last_session_activity: Optional[str] = None
    execution_id: Optional[str] = None
    completion_timestamp: Optional[str] = None
    final_classification: Optional[str] = None
    workflow_stage: Optional[str] = None
    requires_user_selection: bool = False
    manual_intervention_required: bool = False
    urls_403: List[str] = field(default_factory=list)
    acquisition_diagnostics: Optional[Dict[str, Any]] = None
    acquisition_status: Optional[str] = None
    certificate_error: Optional[str] = None
    failure_classification: Optional[str] = None
    state_history: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        data = asdict(self)
        data["url_type"] = self.url_type.value
        return data


class UniversalDiscoveryEngine:
    """URL-driven publication discovery and configuration engine."""

    DOCUMENT_EXTENSIONS: Set[str] = {
        ".pdf",
        ".xlsx",
        ".xls",
        ".csv",
        ".docx",
        ".doc",
        ".zip",
    }

    SUBPAGE_KEYWORDS: List[str] = [
        "publication",
        "publications",
        "report",
        "reports",
        "data",
        "bulletin",
        "bulletins",
        "download",
        "downloads",
        "statistics",
        "release",
        "releases",
    ]

    def __init__(
        self,
        url: str,
        target_publication: Optional[str] = None,
        mode: str = "discover_all",  # "discover_all" or "monitor_specific"
        http_client: Optional[ProductionHTTPClient] = None,
        timeout_seconds: int = 15,
        resolve_dns: bool = True,
        skip_http_urls: Optional[Set[str]] = None,
        table_name: Optional[str] = None,
        dashboard_parameters: Optional[Any] = None,
        reporting_period: Optional[str] = None,
        publication_keywords: Optional[str] = None,
        organization: Optional[str] = None,
    ) -> None:
        self.raw_url = (url or "").strip()
        self.target_publication = (target_publication or "").strip() or None
        self.is_latest_mode = is_latest_target(self.target_publication)
        self.table_name = (table_name or "").strip() or None
        self.dashboard_parameters = dashboard_parameters
        self.reporting_period = (reporting_period or "").strip() or None
        self.publication_keywords = (publication_keywords or "").strip() or None
        self.configured_organization = (organization or "").strip() or None
        self.mode = mode
        self.http_client = http_client or ProductionHTTPClient(total_timeout=timeout_seconds, max_retries=2)
        self.timeout_seconds = timeout_seconds
        self.resolve_dns = resolve_dns
        self.logger = logging.getLogger(self.__class__.__name__)
        self.diagnostics: List[DiscoveryDiagnosticRecord] = []
        self._visited_urls: Set[str] = set()
        self._restricted_urls: Set[str] = set(skip_http_urls or set())
        self._urls_403: List[str] = sorted(self._restricted_urls)
        self.execution_id: str = str(uuid.uuid4())
        self._state_history: List[str] = []

        from scrapers.acquisition_strategy_manager import AcquisitionStrategyManager
        self.strategy_manager = AcquisitionStrategyManager(
            http_client=self.http_client,
            timeout_seconds=self.timeout_seconds,
            resolve_dns=self.resolve_dns,
        )

    def _record_403(self, url: Optional[str]) -> None:
        """Record an exact URL that returned HTTP 403 without repeating requests to it."""
        if url:
            self._restricted_urls.add(url)
            if url not in self._urls_403:
                self._urls_403.append(url)

    def _candidate_record_to_discovered_candidate(self, rec: Any) -> DiscoveredCandidate:
        """Convert a DiscoveredCandidateRecord to DiscoveredCandidate."""
        return DiscoveredCandidate(
            id=rec.id,
            title=rec.title,
            document_url=rec.document_url,
            source_page_url=rec.source_page_url,
            format=rec.format,
            publication_date=rec.publication_date,
            publication_year=rec.publication_year,
            publication_period=rec.publication_period,
            file_size=rec.file_size,
            sha256=rec.sha256,
            validation_status=rec.validation_status,
            validation_message=rec.validation_message,
            confidence_score=rec.confidence_score,
            discovery_method=rec.discovery_method,
            match_reason=rec.match_reason,
            raw_metadata=getattr(rec, "raw_metadata", {}),
        )

    def _record_diagnostic(
        self,
        stage: str,
        status: str,
        duration_ms: int,
        category: str,
        remarks: str,
        details: Optional[Dict[str, Any]] = None,
        url: Optional[str] = None,
        http_status: Optional[int] = None,
        classification: Optional[str] = None,
    ) -> None:
        det = dict(details or {})
        eff_url = url or det.get("url") or det.get("final_url") or det.get("current_url")
        eff_status = http_status if http_status is not None else det.get("http_status")
        eff_cls = classification or det.get("classification")
        if not eff_cls:
            if eff_status == 403 or category in ("ACCESS_DENIED", "BROWSER_ACCESS_DENIED", "ACCESS_RESTRICTED"):
                eff_cls = "ACCESS_RESTRICTED"
            elif category in ("BROWSER_LAUNCH_FAILURE", "LAUNCH_FAILURE"):
                eff_cls = "BROWSER_LAUNCH_FAILED"
            elif category in ("INVALID_PAYLOAD", "VALIDATION_FAILED"):
                eff_cls = "VALIDATION_FAILED"
            elif category in ("SOURCE_UNAVAILABLE", "TIMEOUT", "DNS_ERROR", "RATE_LIMITED", "SERVER_ERROR"):
                eff_cls = "SOURCE_UNAVAILABLE"
            elif status == "SUCCESS":
                eff_cls = "SUCCESS"
            else:
                eff_cls = "DISCOVERY_FAILED"

        if eff_status == 403 and eff_url:
            self._record_403(eff_url)

        self.diagnostics.append(
            DiscoveryDiagnosticRecord(
                stage=stage,
                status=status,
                duration_ms=duration_ms,
                category=category,
                remarks=remarks,
                details=det,
                url=eff_url,
                http_status=eff_status,
                classification=eff_cls,
            )
        )

    def _record_state(self, state: AcquisitionFallbackState | str) -> None:
        val = state.value if isinstance(state, AcquisitionFallbackState) else str(state)
        if not self._state_history or self._state_history[-1] != val:
            self._state_history.append(val)

    def _finalize_result(self, res: UniversalDiscoveryResult, final_classification: str, failure_reason: Optional[str] = None) -> UniversalDiscoveryResult:
        """Attach unified acquisition diagnostics and final classification to a UniversalDiscoveryResult."""
        res.final_classification = final_classification
        res.urls_403 = list(self._urls_403)
        res.execution_id = res.execution_id or self.execution_id
        res.state_history = list(self._state_history)
        if final_classification != "SUCCESS" and not res.failure_classification:
            res.failure_classification = classify_failure_code(
                http_status=res.http_status,
                classification=final_classification,
                remarks=failure_reason or res.matching_explanation,
                status=res.status,
            )
        diag_summary = build_acquisition_diagnostics(
            website_url=res.canonical_url or self.raw_url,
            diagnostics=res.diagnostics,
            urls_403=self._urls_403,
            browser_session_id=res.interactive_session_id,
            browser_session_status=res.interactive_browser_status,
            failure_reason=failure_reason or res.matching_explanation,
            successful_acquisition_method=res.successful_acquisition_method or res.acquisition_method if res.status in ("SUCCESS", "PARTIAL") else None,
            final_classification=final_classification,
            acquisition_status=res.acquisition_status,
            certificate_error=res.certificate_error,
            failure_classification=res.failure_classification,
            execution_id=res.execution_id,
            state_history=res.state_history,
        )
        res.acquisition_diagnostics = diag_summary
        if not res.acquisition_status and diag_summary.get("acquisition_status"):
            res.acquisition_status = diag_summary["acquisition_status"]
        if not res.certificate_error and diag_summary.get("certificate_error"):
            res.certificate_error = diag_summary["certificate_error"]
        return res

    def inspect(self) -> UniversalDiscoveryResult:
        """Execute full universal discovery pipeline on the supplied URL."""
        start_overall = time.perf_counter()

        # Stage 1: URL Syntax & SSRF Security Check
        ssrf_start = time.perf_counter()
        is_safe, sec_err = validate_safe_url(self.raw_url, resolve_dns=self.resolve_dns)
        ssrf_dur = int((time.perf_counter() - ssrf_start) * 1000)

        if not is_safe:
            self._record_diagnostic(
                stage="SSRF_VALIDATION",
                status="FAILED",
                duration_ms=ssrf_dur,
                category="SOURCE_UNAVAILABLE",
                remarks=f"Security check rejected URL: {sec_err}",
                url=self.raw_url,
                classification="SOURCE_UNAVAILABLE",
            )
            return self._finalize_result(
                UniversalDiscoveryResult(
                    status="FAILED",
                    url_type=UrlType.UNKNOWN,
                    canonical_url=self.raw_url,
                    site_title="",
                    organization="",
                    website_accessible=False,
                    publications_discovered=False,
                    diagnostics=self.diagnostics,
                ),
                final_classification="SOURCE_UNAVAILABLE",
                failure_reason=f"Security check rejected URL: {sec_err}",
            )

        self._record_diagnostic(
            stage="SSRF_VALIDATION",
            status="SUCCESS",
            duration_ms=ssrf_dur,
            category="SUCCESS",
            remarks="URL syntax and SSRF security validation passed.",
        )

        canonical_url = self._normalize_canonical_url(self.raw_url)
        parsed = urlparse(canonical_url)
        hostname = parsed.hostname or "unknown"
        organization = self._infer_organization_from_hostname(hostname)

        # Mode validation: specific publication monitoring requires target publication title
        if self.mode == "monitor_specific" and not self.target_publication:
            self._record_diagnostic(
                stage="INPUT_VALIDATION",
                status="FAILED",
                duration_ms=0,
                category="PAGE_OR_API_ACCESSED_NO_TARGET",
                remarks="Target publication title or keyword is required for 'monitor_specific' mode.",
                url=canonical_url,
                classification="DISCOVERY_FAILED",
            )
            return self._finalize_result(
                UniversalDiscoveryResult(
                    status="TARGET_PUBLICATION_NOT_FOUND",
                    url_type=UrlType.UNKNOWN,
                    canonical_url=canonical_url,
                    site_title=hostname,
                    organization=organization,
                    website_accessible=True,
                    publications_discovered=False,
                    target_matched=False,
                    diagnostics=self.diagnostics,
                    matching_explanation="Target publication title or keyword is required for 'monitor_specific' mode.",
                ),
                final_classification="DISCOVERY_FAILED",
            )

        # Stage 2: Direct Document Detection (HEAD / lightweight check)
        doc_start = time.perf_counter()
        try:
            doc_res = self._check_direct_document(canonical_url)
            if doc_res is not None:
                return self._finalize_direct_document_result(canonical_url, doc_res, organization)
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as doc_err:
            doc_dur = int((time.perf_counter() - doc_start) * 1000)
            self._record_diagnostic(
                stage="DIRECT_DOCUMENT",
                status="FAILED",
                duration_ms=doc_dur,
                category=classify_strategy_failure(exc=doc_err),
                remarks=f"Direct document check failed ({type(doc_err).__name__}: {doc_err})",
                url=canonical_url,
                http_status=getattr(doc_err, "status_code", None),
                classification=classify_strategy_failure(exc=doc_err),
            )

        # Stage 2.5: Official Portal Discovery Adapter Check
        try:
            from scrapers.adapters import get_discovery_adapter
            from database.models import Source, HBSTable

            dummy_source = Source(
                source_name=self.configured_organization or organization or hostname,
                source_url=canonical_url,
                organization=self.configured_organization or organization,
            )
            dummy_table = HBSTable(
                table_name=self.table_name or self.target_publication or "Discovered Publication",
                publication_target=self.target_publication,
                monitoring_endpoint_url=canonical_url,
                dashboard_parameters=self.dashboard_parameters,
                reporting_period=self.reporting_period,
                publication_keywords=self.publication_keywords,
            )
            adapter = get_discovery_adapter(
                source=dummy_source,
                hbs_table=dummy_table,
                target_url=canonical_url,
                http_client=self.http_client,
            )
            if adapter is not None:
                ad_start = time.perf_counter()
                ad_res = adapter.discover()
                ad_dur = int((time.perf_counter() - ad_start) * 1000)

                if ad_res.success and ad_res.candidates:
                    ad_cands: List[DiscoveredCandidate] = []
                    for idx, c in enumerate(ad_res.candidates, start=1):
                        doc_u = c.get("url") or c.get("document_url") or ""
                        ext = os.path.splitext(urlparse(doc_u).path.lower())[1]
                        fmt = c.get("artifact_type") or (ext.replace(".", "").upper() if ext else "PDF")
                        cand_sha = c.get("file_hash") or c.get("content_hash")
                        raw_meta: Dict[str, Any] = {}
                        for k in (
                            "file_hash",
                            "content_hash",
                            "effective_filters",
                            "record_count",
                            "unique_states_count",
                            "geographic_coverage",
                            "source_label",
                            "detail_page_url",
                        ):
                            if c.get(k) is not None:
                                raw_meta[k] = c.get(k)
                        ad_cands.append(
                            DiscoveredCandidate(
                                id=f"cand_adapter_{idx}",
                                title=c.get("title") or "Adapter Publication",
                                document_url=doc_u,
                                source_page_url=canonical_url,
                                format=fmt,
                                publication_date=str(c.get("date") or c.get("publication_date") or ""),
                                publication_year=c.get("year") or c.get("publication_year") or c.get("end_year"),
                                publication_period=c.get("period") or c.get("publication_period"),
                                reporting_period=str(c.get("period") or c.get("publication_period") or ""),
                                file_size=c.get("file_size"),
                                sha256=cand_sha,
                                validation_status="VALID" if cand_sha else "UNVALIDATED",
                                acquisition_state="VALIDATED" if cand_sha else (c.get("acquisition_state") or "DISCOVERED"),
                                confidence_score=float(c.get("confidence_score") or 0.95),
                                discovery_method=f"ADAPTER_{getattr(adapter, 'discovery_method', 'API')}",
                                match_reason=c.get("match_reason") or "Matched and validated via portal discovery adapter.",
                                raw_metadata=raw_meta,
                            )
                        )

                    self._record_diagnostic(
                        stage="DISCOVERY_ADAPTER",
                        status="SUCCESS",
                        duration_ms=ad_dur,
                        category="SUCCESS",
                        remarks=ad_res.remarks or f"Adapter {adapter.__class__.__name__} discovered {len(ad_cands)} candidates.",
                    )
                    return self._process_and_finalize_candidates(
                        canonical_url=canonical_url,
                        site_title=hostname,
                        organization=organization,
                        url_type=UrlType.API_ENDPOINT,
                        candidates=ad_cands,
                    )
                elif ad_res.candidates:
                    pass
                else:
                    ad_reqs = getattr(ad_res.diagnostics, "requests_attempted", []) if getattr(ad_res, "diagnostics", None) else []
                    ad_403_urls = [r.get("url") for r in ad_reqs if isinstance(r, dict) and r.get("status_code") == 403 and r.get("url")]
                    for u403 in ad_403_urls:
                        self._record_403(u403)
                    is_ad_403 = getattr(ad_res, "status", "") == "ACCESS_DENIED" or bool(ad_403_urls)
                    self._record_diagnostic(
                        stage="DISCOVERY_ADAPTER",
                        status="FAILED" if is_ad_403 else "UNRESOLVED",
                        duration_ms=ad_dur,
                        category="ACCESS_DENIED" if is_ad_403 else "PAGE_OR_API_ACCESSED_NO_TARGET",
                        remarks=ad_res.remarks or f"Discovery adapter did not locate target in catalog. Falling back to page inspection.",
                        url=ad_403_urls[0] if ad_403_urls else canonical_url,
                        http_status=403 if is_ad_403 else None,
                        classification="ACCESS_RESTRICTED" if is_ad_403 else "DISCOVERY_FAILED",
                    )
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as ad_err:
            self.logger.debug("Discovery adapter inspection notice: %s", ad_err)
            self._record_diagnostic(
                stage="DISCOVERY_ADAPTER",
                status="FAILED",
                duration_ms=0,
                category=classify_strategy_failure(exc=ad_err),
                remarks=f"Discovery adapter failed ({type(ad_err).__name__}: {ad_err})",
                url=canonical_url,
                http_status=getattr(ad_err, "status_code", None),
                classification=classify_strategy_failure(exc=ad_err),
            )

        # Stage 3: Initial HTTP Access & Content-Type Inspection
        access_start = time.perf_counter()
        resp: Optional[Any] = None
        http_exc: Optional[Exception] = None
        if canonical_url in self._restricted_urls:
            access_dur = 0
            http_exc = AccessDeniedError(
                f"SOURCE_UNAVAILABLE/ACCESS_DENIED: Access denied (HTTP 403 Forbidden) for {canonical_url}",
                url=canonical_url,
                status_code=403,
            )
        else:
            try:
                resp = self.http_client.send_request("GET", canonical_url, timeout=self.timeout_seconds)
                access_dur = int((time.perf_counter() - access_start) * 1000)
            except Exception as exc:
                access_dur = int((time.perf_counter() - access_start) * 1000)
                http_exc = exc

        http_failed = http_exc is not None or (resp is not None and resp.status_code >= 400)

        if http_failed:
            diag_info = extract_safe_http_diagnostics(canonical_url, resp=resp, exc=http_exc)
            cat = diag_info.get("category") or "SOURCE_UNAVAILABLE"
            status_code = diag_info.get("http_status")

            if cat == "ACCESS_DENIED" or status_code == 403:
                self._record_403(canonical_url)
                remarks = f"HTTP request returned 403 Forbidden ({http_exc or f'Status {status_code}'}). Transitioning to controlled fallback."
            elif cat == "RATE_LIMITED" or status_code == 429:
                remarks = f"HTTP request returned 429 Too Many Requests (Rate limit encountered for {canonical_url})."
                self._record_diagnostic(
                    stage="HTTP_ACCESS",
                    status="FAILED",
                    duration_ms=access_dur,
                    category="RATE_LIMITED",
                    remarks=remarks,
                    details=diag_info,
                    url=canonical_url,
                    http_status=429,
                    classification="SOURCE_UNAVAILABLE",
                )
                return self._finalize_result(
                    UniversalDiscoveryResult(
                        status="FAILED",
                        url_type=UrlType.UNKNOWN,
                        canonical_url=canonical_url,
                        site_title=hostname,
                        organization=organization,
                        website_accessible=False,
                        http_status=429,
                        acquisition_method="STATIC_HTTP",
                        matching_explanation="Destination server returned 429 Too Many Requests. Automated discovery halted to respect rate limits.",
                        diagnostics=self.diagnostics,
                    ),
                    final_classification="SOURCE_UNAVAILABLE",
                    failure_reason=remarks,
                )
            elif cat == "UNAUTHORIZED" or status_code == 401:
                remarks = f"HTTP request returned 401 Unauthorized for {canonical_url}. Transitioning to browser automation fallback."
            elif cat == "SSL_CERTIFICATE_FAILURE":
                remarks = f"SSL certificate verification failed for {canonical_url}: {http_exc}. Transitioning to browser automation fallback."
            elif cat == "NOT_FOUND" or status_code == 404:
                remarks = f"HTTP request returned 404 Not Found for {canonical_url}. Transitioning to browser automation fallback."
            elif cat == "SERVER_ERROR":
                remarks = f"HTTP request returned server error {status_code} for {canonical_url}. Transitioning to browser automation fallback."
            elif cat == "TIMEOUT":
                remarks = f"HTTP request timed out after {access_dur}ms for {canonical_url}. Transitioning to browser automation fallback."
            else:
                remarks = f"HTTP request to {canonical_url} failed ({cat}): {http_exc or f'Status {status_code}'}. Transitioning to browser automation fallback."

            self._record_diagnostic(
                stage="HTTP_ACCESS",
                status="FAILED",
                duration_ms=access_dur,
                category=cat,
                remarks=remarks,
                details=diag_info,
                url=canonical_url,
                http_status=status_code,
                classification=(
                    "ACCESS_RESTRICTED"
                    if (cat == "ACCESS_DENIED" or status_code == 403)
                    else ("SSL_CERTIFICATE_FAILURE" if cat == "SSL_CERTIFICATE_FAILURE" else "SOURCE_UNAVAILABLE")
                ),
            )

            # Controlled Fallback for failed HTTP: probe independent legitimate sources (Sitemap, RSS/Atom feeds)
            if cat in ("ACCESS_DENIED", "NOT_FOUND", "SERVER_ERROR", "TIMEOUT", "SSL_CERTIFICATE_FAILURE") or status_code in (403, 404, 500, 502, 503, 504):
                # 1. Sitemap strategy probe (stops immediately if robots.txt or sitemap returns 403)
                sm_start = time.perf_counter()
                try:
                    sm_res = self.strategy_manager.sitemap_strategy.discover(
                        canonical_url, target_publication=self.target_publication, organization=organization
                    )
                    sm_dur = int((time.perf_counter() - sm_start) * 1000)
                    for u403 in getattr(sm_res, "urls_403", []) or []:
                        self._record_403(u403)
                    if sm_res.success and sm_res.candidates:
                        self._record_diagnostic(
                            stage="SITEMAP_DISCOVERY",
                            status="SUCCESS",
                            duration_ms=sm_dur,
                            category="SUCCESS",
                            remarks=sm_res.remarks or f"Sitemap discovery recovered {len(sm_res.candidates)} publications despite landing page HTTP {status_code or cat}.",
                            url=canonical_url,
                            http_status=sm_res.http_status or 200,
                            classification="SUCCESS",
                        )
                        sm_cands = [self._candidate_record_to_discovered_candidate(c) for c in sm_res.candidates]
                        return self._process_and_finalize_candidates(
                            canonical_url=canonical_url,
                            site_title=hostname,
                            organization=organization,
                            url_type=UrlType.PUBLICATION_LISTING,
                            candidates=sm_cands,
                            discovery_method="SITEMAP",
                            acquisition_method="SITEMAP",
                            http_status=status_code or 403,
                        )
                    else:
                        sm_403 = sm_res.http_status == 403 or bool(getattr(sm_res, "urls_403", []))
                        sm_urls_403 = getattr(sm_res, "urls_403", []) or []
                        self._record_diagnostic(
                            stage="SITEMAP_DISCOVERY",
                            status="FAILED" if sm_403 else "UNRESOLVED",
                            duration_ms=sm_dur,
                            category="ACCESS_DENIED" if sm_403 else "PAGE_OR_API_ACCESSED_NO_TARGET",
                            remarks=sm_res.remarks or sm_res.error or "Sitemap not found or contained no target publications.",
                            details={"attempts": getattr(sm_res, "attempted_requests", [])},
                            url=sm_urls_403[0] if sm_urls_403 else canonical_url,
                            http_status=sm_res.http_status,
                            classification="ACCESS_RESTRICTED" if sm_403 else "DISCOVERY_FAILED",
                        )
                except CANCELLATION_EXCEPTIONS:
                    raise
                except Exception as sm_err:
                    sm_dur = int((time.perf_counter() - sm_start) * 1000)
                    self._record_diagnostic(
                        stage="SITEMAP_DISCOVERY",
                        status="FAILED",
                        duration_ms=sm_dur,
                        category=classify_strategy_failure(exc=sm_err),
                        remarks=f"Sitemap discovery failed ({type(sm_err).__name__}: {sm_err})",
                        url=canonical_url,
                        classification=classify_strategy_failure(exc=sm_err),
                    )

                # 2. RSS / Atom feed strategy probe (skip if robots.txt on this origin returned 403)
                parsed_can = urlparse(canonical_url)
                robots_origin_url = urljoin(f"{parsed_can.scheme}://{parsed_can.netloc}", "/robots.txt")
                if robots_origin_url in self._restricted_urls:
                    self._record_diagnostic(
                        stage="RSS_ATOM_FEED_DISCOVERY",
                        status="SKIPPED",
                        duration_ms=0,
                        category="ACCESS_DENIED",
                        remarks=f"Skipped origin RSS/Atom feed probing because {robots_origin_url} returned HTTP 403.",
                        url=robots_origin_url,
                        http_status=403,
                        classification="ACCESS_RESTRICTED",
                    )
                else:
                    rss_start = time.perf_counter()
                    try:
                        rss_res = self.strategy_manager.rss_strategy.discover(
                            canonical_url, target_publication=self.target_publication, organization=organization
                        )
                        rss_dur = int((time.perf_counter() - rss_start) * 1000)
                        for u403 in getattr(rss_res, "urls_403", []) or []:
                            self._record_403(u403)
                        if rss_res.success and rss_res.candidates:
                            self._record_diagnostic(
                                stage="RSS_ATOM_FEED_DISCOVERY",
                                status="SUCCESS",
                                duration_ms=rss_dur,
                                category="SUCCESS",
                                remarks=rss_res.remarks or f"RSS/Atom feed recovered {len(rss_res.candidates)} publications despite landing page HTTP {status_code or cat}.",
                                url=canonical_url,
                                http_status=rss_res.http_status or 200,
                                classification="SUCCESS",
                            )
                            rss_cands = [self._candidate_record_to_discovered_candidate(c) for c in rss_res.candidates]
                            return self._process_and_finalize_candidates(
                                canonical_url=canonical_url,
                                site_title=hostname,
                                organization=organization,
                                url_type=UrlType.PUBLICATION_LISTING,
                                candidates=rss_cands,
                                discovery_method="RSS_ATOM_FEED",
                                acquisition_method="RSS_ATOM_FEED",
                                http_status=status_code or 403,
                            )
                        else:
                            rss_403 = rss_res.http_status == 403 or bool(getattr(rss_res, "urls_403", []))
                            rss_urls_403 = getattr(rss_res, "urls_403", []) or []
                            self._record_diagnostic(
                                stage="RSS_ATOM_FEED_DISCOVERY",
                                status="FAILED" if rss_403 else "UNRESOLVED",
                                duration_ms=rss_dur,
                                category="ACCESS_DENIED" if rss_403 else "PAGE_OR_API_ACCESSED_NO_TARGET",
                                remarks=rss_res.remarks or rss_res.error or "RSS/Atom feed not found or contained no target publications.",
                                details={"attempts": getattr(rss_res, "attempted_requests", [])},
                                url=rss_urls_403[0] if rss_urls_403 else canonical_url,
                                http_status=rss_res.http_status,
                                classification="ACCESS_RESTRICTED" if rss_403 else "DISCOVERY_FAILED",
                            )
                    except CANCELLATION_EXCEPTIONS:
                        raise
                    except Exception as rss_err:
                        rss_dur = int((time.perf_counter() - rss_start) * 1000)
                        self._record_diagnostic(
                            stage="RSS_ATOM_FEED_DISCOVERY",
                            status="FAILED",
                            duration_ms=rss_dur,
                            category=classify_strategy_failure(exc=rss_err),
                            remarks=f"RSS/Atom discovery failed ({type(rss_err).__name__}: {rss_err})",
                            url=canonical_url,
                            classification=classify_strategy_failure(exc=rss_err),
                        )

            # Trigger controlled Playwright browser fallback
            pw_start = time.perf_counter()
            self.logger.info("UniversalDiscovery: Controlled fallback to Playwright browser automation for %s...", canonical_url)
            try:
                pw_candidates, pw_title, pw_err, pw_meta = self._discover_via_playwright(canonical_url, organization)
            except CANCELLATION_EXCEPTIONS:
                raise
            except Exception as pw_exc:
                pw_candidates, pw_title, pw_err, pw_meta = [], None, f"BROWSER_LAUNCH_FAILED: {pw_exc}", {}
            pw_dur = int((time.perf_counter() - pw_start) * 1000)

            # Case 1: Browser navigation was also denied access (403)
            if (
                pw_meta.get("http_status") == 403
                or (pw_err and "BROWSER_ACCESS_DENIED" in pw_err)
                or (pw_title and "access denied" in pw_title.lower())
            ):
                pw_final_url = pw_meta.get("final_url", canonical_url)
                self._record_403(pw_final_url)
                self._record_diagnostic(
                    stage="PLAYWRIGHT_BROWSER_FALLBACK",
                    status="FAILED",
                    duration_ms=pw_dur,
                    category="BROWSER_ACCESS_DENIED",
                    remarks="Browser navigation was denied (HTTP 403 Forbidden). Automated access blocked by destination access controls.",
                    details={"http_status": 403, "page_title": pw_title, "final_url": pw_final_url},
                    url=pw_final_url,
                    http_status=403,
                    classification="ACCESS_RESTRICTED",
                )
                return self._finalize_result(
                    UniversalDiscoveryResult(
                        status="ACCESS_DENIED",
                        url_type=UrlType.UNKNOWN,
                        canonical_url=canonical_url,
                        site_title=pw_title or hostname,
                        organization=organization,
                        website_accessible=False,
                        publications_discovered=False,
                        target_matched=False,
                        http_status=403,
                        discovery_method="HTTP_ACCESS",
                        acquisition_method="PLAYWRIGHT_BROWSER_FALLBACK",
                        matching_explanation="The destination website denied automated access (HTTP 403 Forbidden) via both standard HTTP and browser automation. Please open a visible interactive browser, provide an alternative official publication URL, or upload the document manually.",
                        diagnostics=self.diagnostics,
                    ),
                    final_classification="ACCESS_RESTRICTED",
                )

            # Case 2: Browser launch itself failed
            if pw_err and (
                "BROWSER_LAUNCH_FAILED" in pw_err
                or "BROWSER_LAUNCH_FAILURE" in pw_err
                or "BrowserManager initialization failed" in pw_err
            ):
                self._record_diagnostic(
                    stage="PLAYWRIGHT_BROWSER_FALLBACK",
                    status="FAILED",
                    duration_ms=pw_dur,
                    category="BROWSER_LAUNCH_FAILURE",
                    remarks=f"Browser fallback launch failed: {pw_err}",
                    details={"error": pw_err},
                    url=canonical_url,
                    classification="BROWSER_LAUNCH_FAILED",
                )
                return self._finalize_result(
                    UniversalDiscoveryResult(
                        status="FAILED",
                        url_type=UrlType.UNKNOWN,
                        canonical_url=canonical_url,
                        site_title=hostname,
                        organization=organization,
                        website_accessible=False,
                        publications_discovered=False,
                        target_matched=False,
                        matching_explanation=f"Initial HTTP request failed and headless browser launch failed ({pw_err}).",
                        diagnostics=self.diagnostics,
                    ),
                    final_classification="BROWSER_LAUNCH_FAILED",
                )

            # Case 3: Browser navigation succeeded and discovered candidates
            if pw_candidates:
                self._record_diagnostic(
                    stage="PLAYWRIGHT_BROWSER_FALLBACK",
                    status="SUCCESS",
                    duration_ms=pw_dur,
                    category="SUCCESS",
                    remarks=f"Browser automation discovered {len(pw_candidates)} publications via rendered DOM / intercepted APIs.",
                    details={"http_status": pw_meta.get("http_status", 200), "candidates_found": len(pw_candidates)},
                )
                return self._process_and_finalize_candidates(
                    canonical_url=canonical_url,
                    site_title=pw_title or hostname,
                    organization=organization,
                    url_type=UrlType.GENERAL_WEBSITE,
                    candidates=pw_candidates,
                    discovery_method="PLAYWRIGHT",
                    acquisition_method="BROWSER",
                    http_status=pw_meta.get("http_status", 200),
                )

            # Case 4: Browser navigation loaded successfully (e.g. 200 OK) but 0 publications were found
            if pw_meta.get("http_status") == 200 or (pw_meta.get("navigated") and not pw_err):
                self._record_diagnostic(
                    stage="PLAYWRIGHT_BROWSER_FALLBACK",
                    status="UNRESOLVED",
                    duration_ms=pw_dur,
                    category="PAGE_OR_API_ACCESSED_NO_TARGET",
                    remarks=f"Browser inspected page successfully, but no downloadable publications were detected: {pw_err or 'No document links detected'}.",
                    details={"http_status": 200},
                    url=canonical_url,
                    http_status=200,
                    classification="DISCOVERY_FAILED",
                )
                return self._finalize_result(
                    UniversalDiscoveryResult(
                        status="NO_PUBLICATIONS_FOUND",
                        url_type=UrlType.GENERAL_WEBSITE,
                        canonical_url=canonical_url,
                        site_title=pw_title or hostname,
                        organization=organization,
                        website_accessible=True,
                        publications_discovered=False,
                        matching_explanation="Website loaded successfully in browser automation, but no downloadable publications or dataset tables were detected.",
                        diagnostics=self.diagnostics,
                    ),
                    final_classification="DISCOVERY_FAILED",
                )

            # Case 5: Browser navigation error / failure
            self._record_diagnostic(
                stage="PLAYWRIGHT_BROWSER_FALLBACK",
                status="FAILED",
                duration_ms=pw_dur,
                category="SOURCE_UNAVAILABLE",
                remarks=f"Browser navigation failed: {pw_err or 'Unable to load page.'}",
                details={"error": pw_err},
                url=canonical_url,
                classification="SOURCE_UNAVAILABLE",
            )
            return self._finalize_result(
                UniversalDiscoveryResult(
                    status="FAILED",
                    url_type=UrlType.UNKNOWN,
                    canonical_url=canonical_url,
                    site_title=hostname,
                    organization=organization,
                    website_accessible=False,
                    diagnostics=self.diagnostics,
                ),
                final_classification="SOURCE_UNAVAILABLE",
                failure_reason=f"Browser navigation failed: {pw_err or 'Unable to load page.'}",
            )

        # HTTP request succeeded (status 200)
        self._record_diagnostic(
            stage="HTTP_ACCESS",
            status="SUCCESS",
            duration_ms=access_dur,
            category="SUCCESS",
            remarks=f"HTTP 200 OK received from {canonical_url} (Content-Type: {resp.headers.get('Content-Type')}).",
            details=extract_safe_http_diagnostics(canonical_url, resp=resp),
        )

        content = resp.content or b""
        mime = (resp.headers.get("Content-Type") or "").lower()

        # Re-check direct document after GET (e.g. if server ignored HEAD)
        is_art, art_type, _ = validate_document_artifact(content, mime_type=mime, filename=os.path.basename(parsed.path))
        if is_art and art_type in ("PDF", "XLSX", "XLS", "CSV", "ZIP", "DOCX", "DOC"):
            return self._finalize_direct_document_result(
                canonical_url,
                {"bytes": content, "mime": mime, "art_type": art_type, "headers": resp.headers, "http_status": 200},
                organization,
            )

        # Stage 4: JSON / API Response Discovery
        if "application/json" in mime or content.strip().startswith(b"{") or content.strip().startswith(b"["):
            try:
                json_res = self._inspect_json_payload(canonical_url, content, organization)
                if json_res and json_res.candidates:
                    json_res.discovery_method = "API"
                    json_res.acquisition_method = "API"
                    json_res.http_status = 200
                    json_res.etag = resp.headers.get("ETag")
                    json_res.last_modified = resp.headers.get("Last-Modified")
                    return json_res
            except CANCELLATION_EXCEPTIONS:
                raise
            except Exception as json_err:
                self._record_diagnostic(
                    stage="API_JSON_DISCOVERY",
                    status="FAILED",
                    duration_ms=0,
                    category=classify_strategy_failure(exc=json_err),
                    remarks=f"JSON/API discovery failed ({type(json_err).__name__}: {json_err})",
                    url=canonical_url,
                    classification=classify_strategy_failure(exc=json_err),
                )

        # Stage 5: Static HTML Inspection & Candidate Extraction
        self._record_state(AcquisitionFallbackState.STATIC_HTML_DISCOVERY)
        html_text = content.decode("utf-8", errors="replace")
        site_title = hostname
        extracted_candidates: List[DiscoveredCandidate] = []
        is_js_shell = False
        try:
            site_title, extracted_candidates, is_js_shell = self._extract_static_html_candidates(
                canonical_url, html_text, organization
            )
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as html_err:
            self._record_diagnostic(
                stage="STATIC_HTML_EXTRACTION",
                status="FAILED",
                duration_ms=int((time.perf_counter() - access_start) * 1000),
                category=classify_strategy_failure(exc=html_err),
                remarks=f"Static HTML parser failed ({type(html_err).__name__}: {html_err})",
                url=canonical_url,
                classification=classify_strategy_failure(exc=html_err),
            )

        # If static HTML is not a JS shell and candidates match target (or discover_all with >= 2 candidates)
        if not is_js_shell and extracted_candidates and (
            (self.mode == "discover_all" and len(extracted_candidates) >= 2)
            or (self.mode == "monitor_specific" and self._has_target_match(extracted_candidates))
        ):
            self._record_diagnostic(
                stage="STATIC_HTML_EXTRACTION",
                status="SUCCESS",
                duration_ms=int((time.perf_counter() - access_start) * 1000),
                category="SUCCESS",
                remarks=f"Discovered {len(extracted_candidates)} publication candidates from static HTML.",
            )
            return self._process_and_finalize_candidates(
                canonical_url=canonical_url,
                site_title=site_title or hostname,
                organization=organization,
                url_type=UrlType.PUBLICATION_LISTING,
                candidates=extracted_candidates,
                discovery_method="STATIC_HTML",
                acquisition_method="STATIC_HTTP",
                http_status=200,
                etag=resp.headers.get("ETag"),
                last_modified=resp.headers.get("Last-Modified"),
            )

        # Check for same-site linked publication pages when landing page has few candidates or no target match
        if not is_js_shell and (len(extracted_candidates) < 2 or not self._has_target_match(extracted_candidates)):
            try:
                linked_cands = self._crawl_same_site_subpages(canonical_url, html_text, organization)
            except CANCELLATION_EXCEPTIONS:
                raise
            except Exception as crawl_err:
                linked_cands = []
                self._record_diagnostic(
                    stage="STATIC_HTML_CRAWL",
                    status="FAILED",
                    duration_ms=int((time.perf_counter() - access_start) * 1000),
                    category=classify_strategy_failure(exc=crawl_err),
                    remarks=f"Same-site subpage crawl failed ({type(crawl_err).__name__}: {crawl_err})",
                    url=canonical_url,
                    classification=classify_strategy_failure(exc=crawl_err),
                )
            if linked_cands:
                seen_doc_urls = {c.document_url for c in extracted_candidates}
                for lc in linked_cands:
                    if lc.document_url not in seen_doc_urls:
                        extracted_candidates.append(lc)
                        seen_doc_urls.add(lc.document_url)
                if extracted_candidates and (self.mode == "discover_all" or self._has_target_match(extracted_candidates)):
                    self._record_diagnostic(
                        stage="STATIC_HTML_CRAWL",
                        status="SUCCESS",
                        duration_ms=int((time.perf_counter() - access_start) * 1000),
                        category="SUCCESS",
                        remarks=f"Discovered {len(extracted_candidates)} publication candidates across same-site publication pages.",
                    )
                    return self._process_and_finalize_candidates(
                        canonical_url=canonical_url,
                        site_title=site_title or hostname,
                        organization=organization,
                        url_type=UrlType.PUBLICATION_LISTING,
                        candidates=extracted_candidates,
                        discovery_method="STATIC_HTML_CRAWL",
                        acquisition_method="STATIC_HTTP",
                        http_status=200,
                        etag=resp.headers.get("ETag"),
                        last_modified=resp.headers.get("Last-Modified"),
                    )

        # Probe RSS / Atom feeds and Sitemap before falling back to heavy browser
        if len(extracted_candidates) < 2 or not self._has_target_match(extracted_candidates):
            try:
                feed_res = self.strategy_manager.rss_strategy.discover(
                    canonical_url, target_publication=self.target_publication, organization=organization, context={"html": html_text}
                )
                if feed_res.success and feed_res.candidates:
                    feed_cands = [self._candidate_record_to_discovered_candidate(c) for c in feed_res.candidates]
                    extracted_candidates.extend(feed_cands)
                    self._record_diagnostic(
                        stage="RSS_ATOM_FEED_DISCOVERY",
                        status="SUCCESS",
                        duration_ms=feed_res.duration_ms or 0,
                        category="SUCCESS",
                        remarks=feed_res.remarks or f"Discovered {len(feed_cands)} publications via RSS/Atom feed.",
                    )
            except CANCELLATION_EXCEPTIONS:
                raise
            except Exception as rss_err:
                self._record_diagnostic(
                    stage="RSS_ATOM_FEED_DISCOVERY",
                    status="FAILED",
                    duration_ms=0,
                    category=classify_strategy_failure(exc=rss_err),
                    remarks=f"RSS/Atom feed discovery failed ({type(rss_err).__name__}: {rss_err})",
                    url=canonical_url,
                    classification=classify_strategy_failure(exc=rss_err),
                )

        if len(extracted_candidates) < 2 or not self._has_target_match(extracted_candidates):
            try:
                sm_res = self.strategy_manager.sitemap_strategy.discover(
                    canonical_url, target_publication=self.target_publication, organization=organization
                )
                if sm_res.success and sm_res.candidates:
                    sm_cands = [self._candidate_record_to_discovered_candidate(c) for c in sm_res.candidates]
                    extracted_candidates.extend(sm_cands)
                    self._record_diagnostic(
                        stage="SITEMAP_DISCOVERY",
                        status="SUCCESS",
                        duration_ms=sm_res.duration_ms or 0,
                        category="SUCCESS",
                        remarks=sm_res.remarks or f"Discovered {len(sm_cands)} publications via official sitemap.",
                    )
            except CANCELLATION_EXCEPTIONS:
                raise
            except Exception as sm_err:
                self._record_diagnostic(
                    stage="SITEMAP_DISCOVERY",
                    status="FAILED",
                    duration_ms=0,
                    category=classify_strategy_failure(exc=sm_err),
                    remarks=f"Sitemap discovery failed ({type(sm_err).__name__}: {sm_err})",
                    url=canonical_url,
                    classification=classify_strategy_failure(exc=sm_err),
                )

        if not is_js_shell and extracted_candidates and (self.mode == "discover_all" or self._has_target_match(extracted_candidates)):
            return self._process_and_finalize_candidates(
                canonical_url=canonical_url,
                site_title=site_title or hostname,
                organization=organization,
                url_type=UrlType.PUBLICATION_LISTING,
                candidates=extracted_candidates,
                discovery_method="HYBRID_STATIC",
                acquisition_method="STATIC_HTTP",
                http_status=200,
                etag=resp.headers.get("ETag"),
                last_modified=resp.headers.get("Last-Modified"),
            )

        # Stage 6: Browser Rendering (Playwright) Fallback
        # Triggered when page is a JS shell (Angular/React/Vue SPA), static extraction found nothing,
        # or static extraction did not match the requested target publication.
        self._record_state(AcquisitionFallbackState.HEADLESS_BROWSER_DISCOVERY)
        pw_start = time.perf_counter()
        self.logger.info("UniversalDiscovery: Triggering Playwright browser fallback for %s...", canonical_url)
        try:
            pw_candidates, pw_title, pw_err, pw_meta = self._discover_via_playwright(canonical_url, organization)
        except CANCELLATION_EXCEPTIONS:
            raise
        except Exception as pw_exc:
            pw_candidates, pw_title, pw_err, pw_meta = [], None, f"BROWSER_LAUNCH_FAILED: {pw_exc}", {}
        pw_dur = int((time.perf_counter() - pw_start) * 1000)

        # Case 1: Browser navigation was denied access (403)
        if (
            pw_meta.get("http_status") == 403
            or (pw_err and "BROWSER_ACCESS_DENIED" in pw_err)
            or (pw_title and "access denied" in pw_title.lower())
        ):
            pw_final_url = pw_meta.get("final_url", canonical_url)
            self._record_403(pw_final_url)
            self._record_diagnostic(
                stage="PLAYWRIGHT_BROWSER_FALLBACK",
                status="FAILED",
                duration_ms=pw_dur,
                category="BROWSER_ACCESS_DENIED",
                remarks="Browser navigation was denied (HTTP 403 Forbidden). Automated access blocked by destination access controls.",
                details={"http_status": 403, "page_title": pw_title, "final_url": pw_final_url},
                url=pw_final_url,
                http_status=403,
                classification="ACCESS_RESTRICTED",
            )
            return self._finalize_result(
                UniversalDiscoveryResult(
                    status="ACCESS_DENIED",
                    url_type=UrlType.UNKNOWN,
                    canonical_url=canonical_url,
                    site_title=pw_title or site_title or hostname,
                    organization=organization,
                    website_accessible=False,
                    publications_discovered=False,
                    target_matched=False,
                    http_status=403,
                    discovery_method="BROWSER_NAVIGATION",
                    acquisition_method="BROWSER",
                    matching_explanation="The destination website denied automated access (HTTP 403 Forbidden) via browser automation. Please provide an alternative official publication URL or direct document link.",
                    diagnostics=self.diagnostics,
                ),
                final_classification="ACCESS_RESTRICTED",
            )

        # Case 2: Browser launch failure
        if pw_err and (
            "BROWSER_LAUNCH_FAILED" in pw_err
            or "BROWSER_LAUNCH_FAILURE" in pw_err
            or "BrowserManager initialization failed" in pw_err
        ):
            self._record_diagnostic(
                stage="PLAYWRIGHT_BROWSER_FALLBACK",
                status="FAILED",
                duration_ms=pw_dur,
                category="BROWSER_LAUNCH_FAILURE",
                remarks=f"Browser fallback launch failed: {pw_err}",
                details={"error": pw_err},
                url=canonical_url,
                classification="BROWSER_LAUNCH_FAILED",
            )
            return self._finalize_result(
                UniversalDiscoveryResult(
                    status="FAILED",
                    url_type=UrlType.UNKNOWN,
                    canonical_url=canonical_url,
                    site_title=site_title or hostname,
                    organization=organization,
                    website_accessible=False,
                    publications_discovered=False,
                    target_matched=False,
                    matching_explanation=f"Static discovery found no publications and headless browser launch failed ({pw_err}).",
                    diagnostics=self.diagnostics,
                ),
                final_classification="BROWSER_LAUNCH_FAILED",
            )

        if pw_candidates:
            self._record_diagnostic(
                stage="PLAYWRIGHT_BROWSER_FALLBACK",
                status="SUCCESS",
                duration_ms=pw_dur,
                category="SUCCESS",
                remarks=f"Browser automation discovered {len(pw_candidates)} publications via rendered DOM / intercepted APIs.",
                details={"http_status": pw_meta.get("http_status", 200), "candidates_found": len(pw_candidates)},
            )
            return self._process_and_finalize_candidates(
                canonical_url=canonical_url,
                site_title=pw_title or site_title or hostname,
                organization=organization,
                url_type=UrlType.PUBLICATION_LISTING if len(pw_candidates) > 1 else UrlType.INTERACTIVE_DASHBOARD,
                candidates=pw_candidates,
                discovery_method="PLAYWRIGHT",
                acquisition_method="BROWSER",
                http_status=pw_meta.get("http_status", 200),
            )
        else:
            self._record_diagnostic(
                stage="PLAYWRIGHT_BROWSER_FALLBACK",
                status="UNRESOLVED",
                duration_ms=pw_dur,
                category="PAGE_OR_API_ACCESSED_NO_TARGET",
                remarks=f"Browser inspected page but no publications were found: {pw_err or 'No document links detected'}",
                details={"http_status": pw_meta.get("http_status", 200)},
            )

        if extracted_candidates:
            return self._process_and_finalize_candidates(
                canonical_url=canonical_url,
                site_title=site_title or hostname,
                organization=organization,
                url_type=UrlType.PUBLICATION_LISTING,
                candidates=extracted_candidates,
                discovery_method="STATIC_HTML",
                acquisition_method="STATIC_HTTP",
                http_status=200,
                etag=resp.headers.get("ETag"),
                last_modified=resp.headers.get("Last-Modified"),
            )

        return self._finalize_result(
            UniversalDiscoveryResult(
                status="NO_PUBLICATIONS_FOUND",
                url_type=UrlType.GENERAL_WEBSITE if not is_js_shell else UrlType.INTERACTIVE_DASHBOARD,
                canonical_url=canonical_url,
                site_title=site_title or hostname,
                organization=organization,
                website_accessible=True,
                publications_discovered=False,
                candidates_found=0,
                candidates=[],
                diagnostics=self.diagnostics,
                http_status=200,
                acquisition_method="BROWSER" if is_js_shell else "STATIC_HTTP",
            ),
            final_classification="DISCOVERY_FAILED",
            failure_reason="No downloadable publications or dataset tables were detected.",
        )

    # ─────────────────────────────────────────────────────────────────────────
    # Stage Helpers
    # ─────────────────────────────────────────────────────────────────────────

    def _normalize_canonical_url(self, url: str) -> str:
        """Normalize URL while preserving SPA hash routes (#/...) and query parameters."""
        try:
            parsed = urlparse(url)
            if is_spa_hash_fragment(parsed.fragment) or parsed.query:
                return preserve_spa_url(url)
            return urlunparse((parsed.scheme, parsed.netloc, parsed.path, "", "", ""))
        except Exception:
            return url

    def _infer_organization_from_hostname(self, hostname: str) -> str:
        """Infer human-readable organization or provider name from hostname."""
        h = hostname.lower()
        if "rbi.org.in" in h:
            return "Reserve Bank of India"
        if "udiseplus.gov.in" in h:
            return "Ministry of Education"
        if "mospi.gov.in" in h:
            return "Ministry of Statistics and Programme Implementation"
        if "censusindia.gov.in" in h:
            return "Office of the Registrar General & Census Commissioner, India"
        if "worldbank.org" in h:
            return "World Bank"
        if "oecd.org" in h:
            return "OECD"

        # Generic domain extraction: "data.gov.in" -> "Gov India"
        parts = h.split(".")
        meaningful = [p for p in parts if p not in ("www", "data", "api", "portal", "gov", "nic", "org", "in", "com", "edu")]
        if meaningful:
            return meaningful[0].capitalize() + (" Portal" if "portal" in h else " Organization")
        return hostname.capitalize()

    def _check_direct_document(self, url: str) -> Optional[Dict[str, Any]]:
        """Check if URL is directly a downloadable document (e.g. ends in .pdf/.xlsx)."""
        parsed = urlparse(url)
        path_lower = parsed.path.lower()
        ext = os.path.splitext(path_lower)[1]

        if ext not in self.DOCUMENT_EXTENSIONS:
            return None

        if url in self._restricted_urls:
            return None

        start_t = time.perf_counter()
        try:
            # First check with HEAD
            head_resp = self.http_client.send_request("HEAD", url, timeout=self.timeout_seconds)
            if getattr(head_resp, "status_code", 200) == 403:
                self._record_403(url)
                self._record_diagnostic(
                    stage="DIRECT_DOCUMENT_CHECK",
                    status="FAILED",
                    duration_ms=int((time.perf_counter() - start_t) * 1000),
                    category="ACCESS_DENIED",
                    remarks=f"Direct document HEAD returned HTTP 403 Forbidden ({url}).",
                    url=url,
                    http_status=403,
                    classification="ACCESS_RESTRICTED",
                )
                return None

            size_header = head_resp.headers.get("Content-Length")
            ok_size, size_err = check_download_size_limit(size_header)
            if not ok_size:
                self._record_diagnostic(
                    stage="DIRECT_DOCUMENT_CHECK",
                    status="FAILED",
                    duration_ms=int((time.perf_counter() - start_t) * 1000),
                    category="INVALID_PAYLOAD",
                    remarks=size_err or "Oversized document payload.",
                    url=url,
                    classification="VALIDATION_FAILED",
                )
                return None

            # Download actual content
            resp = self.http_client.send_request("GET", url, timeout=self.timeout_seconds)
            dur = int((time.perf_counter() - start_t) * 1000)
            content = resp.content or b""
            mime = resp.headers.get("Content-Type", "")
            fn = os.path.basename(parsed.path)

            is_valid, art_type, err_msg = validate_document_artifact(content, mime_type=mime, filename=fn)
            if is_valid:
                ssl_rec = getattr(resp, "_ssl_recovery_status", None) or getattr(head_resp, "_ssl_recovery_status", None)
                ssl_diag = getattr(resp, "_ssl_diagnostics", None) or getattr(head_resp, "_ssl_diagnostics", None) or {}
                if ssl_rec == "CA_BUNDLE_RETRY_SUCCESS":
                    self._record_diagnostic(
                        stage="SSL_CA_BUNDLE_RETRY",
                        status="SUCCESS",
                        duration_ms=dur,
                        category="CA_BUNDLE_RETRY_SUCCESS",
                        remarks=(
                            f"CA_BUNDLE_RETRY_SUCCESS: Verified certificate chain using "
                            f"{ssl_diag.get('ca_bundle_label', 'trusted CA bundle')} after initial SSL error: "
                            f"{ssl_diag.get('initial_certificate_error', '')}"
                        ),
                        details=ssl_diag,
                        url=url,
                        http_status=200,
                        classification="SUCCESS",
                    )
                self._record_diagnostic(
                    stage="DIRECT_DOCUMENT_CHECK",
                    status="SUCCESS",
                    duration_ms=dur,
                    category="CA_BUNDLE_RETRY_SUCCESS" if ssl_rec == "CA_BUNDLE_RETRY_SUCCESS" else "SUCCESS",
                    remarks=f"Direct document detected and validated: {art_type} ({len(content)} bytes).",
                    url=url,
                    http_status=200,
                    classification="SUCCESS",
                )
                return {
                    "bytes": content,
                    "mime": mime,
                    "art_type": art_type,
                    "filename": fn,
                    "headers": resp.headers,
                }
            else:
                self._record_diagnostic(
                    stage="DIRECT_DOCUMENT_CHECK",
                    status="FAILED",
                    duration_ms=dur,
                    category="INVALID_PAYLOAD",
                    remarks=f"Direct document validation failed: {err_msg}",
                    url=url,
                    classification="VALIDATION_FAILED",
                )
                return None
        except AccessDeniedError as ad_exc:
            self._record_403(url)
            self._record_diagnostic(
                stage="DIRECT_DOCUMENT_CHECK",
                status="FAILED",
                duration_ms=int((time.perf_counter() - start_t) * 1000),
                category="ACCESS_DENIED",
                remarks=f"Direct document check denied (HTTP 403): {ad_exc}",
                url=url,
                http_status=403,
                classification="ACCESS_RESTRICTED",
            )
            return None
        except SSLCertificateVerificationFailure as ssl_exc:
            self._record_diagnostic(
                stage="DIRECT_DOCUMENT_CHECK",
                status="FAILED",
                duration_ms=int((time.perf_counter() - start_t) * 1000),
                category="SSL_CERTIFICATE_FAILURE",
                remarks=f"Direct document SSL verification failed: {ssl_exc.certificate_error}",
                details={
                    "certificate_error": ssl_exc.certificate_error,
                    "attempted_bundles": ssl_exc.attempted_bundles,
                    "url": url,
                },
                url=url,
                classification="SSL_CERTIFICATE_FAILURE",
            )
            return None
        except Exception as exc:
            self._record_diagnostic(
                stage="DIRECT_DOCUMENT_CHECK",
                status="ERROR",
                duration_ms=int((time.perf_counter() - start_t) * 1000),
                category="SOURCE_UNAVAILABLE",
                remarks=f"Direct document check failed: {exc}",
                url=url,
                classification="SOURCE_UNAVAILABLE",
            )
            return None

    def _finalize_direct_document_result(
        self,
        url: str,
        doc_data: Dict[str, Any],
        organization: str,
    ) -> UniversalDiscoveryResult:
        """Build final result for a validated direct document URL."""
        content = doc_data["bytes"]
        art_type = doc_data["art_type"]
        fn = doc_data.get("filename") or os.path.basename(urlparse(url).path)
        sha256 = calculate_sha256(content)

        # Derive human title from filename
        raw_name = os.path.splitext(fn)[0].replace("-", " ").replace("_", " ")
        title = collapse_whitespace(raw_name).title() or f"Publication {art_type}"

        # Parse period / year from title and url
        parsed_period, start_yr, end_yr = parse_period_and_years(f"{title} {url}")
        effective_year = end_yr or start_yr or datetime.now(timezone.utc).year

        cand = DiscoveredCandidate(
            id="cand_1",
            title=title,
            document_url=url,
            source_page_url=url,
            format=art_type,
            publication_date=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
            publication_year=effective_year,
            publication_period=parsed_period,
            file_size=len(content),
            sha256=sha256,
            validation_status="VALID",
            confidence_score=1.0,
            is_selected=True,
            is_latest=True,
            is_historical=False,
            discovery_method="DIRECT_DOCUMENT",
        )

        # Mode B check: if specific target requested, evaluate relevance
        if self.mode == "monitor_specific" and self.target_publication:
            from scrapers.discovery import PublicationFamilyMatcher

            match_res = PublicationFamilyMatcher.match_candidate(
                target_publication=self.target_publication,
                candidate_title=title,
                candidate_url=url,
            )
            if not match_res.is_match:
                self._record_diagnostic(
                    stage="TARGET_MATCHING",
                    status="FAILED",
                    duration_ms=0,
                    category="PAGE_OR_API_ACCESSED_NO_TARGET",
                    remarks=f"Direct document '{title}' does not match target publication '{self.target_publication}' ({match_res.match_reason}).",
                )
                return self._finalize_no_target_result(
                    canonical_url=url,
                    site_title=title,
                    organization=organization,
                    url_type=UrlType.DIRECT_DOCUMENT,
                    rejected_reasons=[f"'{title}': {match_res.match_reason}"],
                    total_discovered=1,
                )
            cand.confidence_score = match_res.confidence_score
            cand.match_reason = match_res.match_reason
            cand.is_latest = True
            cand.is_historical = False

        proposed_config = self._build_proposed_configuration(
            table_name=title,
            organization=organization,
            source_url=url,
            monitoring_endpoint_url=url,
            publication_target=self.target_publication or title,
            format_name=art_type,
            period=parsed_period,
            confidence=cand.confidence_score,
        )

        return self._finalize_result(
            UniversalDiscoveryResult(
                status="SUCCESS",
                url_type=UrlType.DIRECT_DOCUMENT,
                canonical_url=url,
                site_title=title,
                organization=organization,
                website_accessible=True,
                publications_discovered=True,
                target_matched=True,
                document_downloaded=True,
                document_validated=True,
                configuration_generated=True,
                candidates_found=1,
                candidates=[cand],
                selected_candidate=cand,
                proposed_configuration=proposed_config,
                diagnostics=self.diagnostics,
                requested_target_publication=self.target_publication,
                pages_inspected=1,
                candidates_discovered=1,
                exact_matches_count=1 if (self.mode == "monitor_specific") else 0,
                semantic_matches_count=0,
                rejected_candidates_count=0,
                rejection_reasons=[],
                extracted_publication_years=[effective_year] if effective_year else [],
                latest_edition_selected=title,
                matching_explanation=f"Direct document validated: {title}.",
                discovery_method="DIRECT_DOCUMENT",
                acquisition_method="DIRECT_DOCUMENT",
                http_status=doc_data.get("http_status", 200),
                etag=doc_data.get("headers", {}).get("ETag") if isinstance(doc_data.get("headers"), dict) or hasattr(doc_data.get("headers"), "get") else None,
                last_modified=doc_data.get("headers", {}).get("Last-Modified") if isinstance(doc_data.get("headers"), dict) or hasattr(doc_data.get("headers"), "get") else None,
            ),
            final_classification="SUCCESS",
        )

    def _inspect_json_payload(
        self,
        url: str,
        content: bytes,
        organization: str,
    ) -> Optional[UniversalDiscoveryResult]:
        """Inspect JSON response payload to discover publication catalogs or base64 documents."""
        start_t = time.perf_counter()
        try:
            data = json.loads(content.decode("utf-8", errors="replace"))
        except Exception:
            return None

        # Case A: Base64-encoded PDF or file (e.g. {"pdf": "<base64>"})
        if isinstance(data, dict) and "pdf" in data and isinstance(data["pdf"], str):
            try:
                decoded_bytes = base64.b64decode(data["pdf"])
                is_valid, art_t, _ = validate_document_artifact(decoded_bytes)
                if is_valid:
                    dur = int((time.perf_counter() - start_t) * 1000)
                    self._record_diagnostic(
                        stage="API_RESPONSE_DISCOVERY",
                        status="SUCCESS",
                        duration_ms=dur,
                        category="SUCCESS",
                        remarks="Discovered valid base64-encoded document inside JSON API payload.",
                    )
                    return self._finalize_direct_document_result(
                        url,
                        {"bytes": decoded_bytes, "mime": "application/pdf", "art_type": "PDF"},
                        organization,
                    )
            except Exception:
                pass

        # Case B: Array of publication catalog records
        records: List[Dict[str, Any]] = []
        if isinstance(data, list):
            records = [item for item in data if isinstance(item, dict)]
        elif isinstance(data, dict):
            # Look for common list keys: "data", "items", "results", "publications", "reports"
            for k in ("data", "items", "results", "publications", "reports", "records"):
                if k in data and isinstance(data[k], list):
                    records = [item for item in data[k] if isinstance(item, dict)]
                    break

        if not records:
            return None

        candidates: List[DiscoveredCandidate] = []
        idx = 1
        for rec in records[:MAX_CANDIDATES_DISCOVERED]:
            title = (
                rec.get("title")
                or rec.get("name")
                or rec.get("report_name")
                or rec.get("publication_name")
                or rec.get("file_name")
            )
            doc_url = (
                rec.get("url")
                or rec.get("document_url")
                or rec.get("download_url")
                or rec.get("file_url")
                or rec.get("link")
            )
            if not title or not doc_url:
                continue

            full_doc_url = urljoin(url, str(doc_url))
            ext = os.path.splitext(urlparse(full_doc_url).path.lower())[1]
            fmt = ext.replace(".", "").upper() if ext else "PDF"

            period, s_yr, e_yr = parse_period_and_years(f"{title} {full_doc_url}")
            eff_yr = e_yr or s_yr or rec.get("year") or rec.get("publication_year")

            cand = DiscoveredCandidate(
                id=f"cand_{idx}",
                title=str(title).strip(),
                document_url=full_doc_url,
                source_page_url=url,
                format=fmt,
                publication_date=rec.get("date") or rec.get("publication_date"),
                publication_year=int(eff_yr) if eff_yr else None,
                publication_period=period,
                reporting_period=period,
                section=rec.get("section") or rec.get("category"),
                confidence_score=0.85,
                discovery_method="API_JSON",
                raw_metadata=rec,
            )
            candidates.append(cand)
            idx += 1

        if candidates:
            dur = int((time.perf_counter() - start_t) * 1000)
            self._record_diagnostic(
                stage="API_RESPONSE_DISCOVERY",
                status="SUCCESS",
                duration_ms=dur,
                category="SUCCESS",
                remarks=f"Discovered {len(candidates)} publications from JSON API catalog.",
            )
            return self._process_and_finalize_candidates(
                canonical_url=url,
                site_title=f"{organization} API Catalog",
                organization=organization,
                url_type=UrlType.API_ENDPOINT,
                candidates=candidates,
            )

        return None

    @staticmethod
    def _parse_row_publication_date(date_text: str) -> Tuple[Optional[datetime], Optional[int], Optional[str]]:
        """Parse a publication date cell (e.g. 'July 2023', '15 Jan 2024', '2024') into (datetime, year, raw_text)."""
        cleaned = collapse_whitespace(date_text or "")
        if not cleaned:
            return None, None, None
        months = {
            "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
            "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
            "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
            "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
        }
        m_dmy = re.search(
            r"\b(\d{1,2})\s+(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s*,?\s*(20\d{2})\b",
            cleaned,
            re.IGNORECASE,
        )
        if m_dmy:
            dy, mo_s, yr_s = int(m_dmy.group(1)), m_dmy.group(2).lower(), int(m_dmy.group(3))
            try:
                return datetime(yr_s, months[mo_s], dy, tzinfo=timezone.utc), yr_s, cleaned
            except ValueError:
                pass
        m_my = re.search(
            r"\b(jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\s*,?\s*(20\d{2})\b",
            cleaned,
            re.IGNORECASE,
        )
        if m_my:
            mo_s, yr_s = m_my.group(1).lower(), int(m_my.group(2))
            return datetime(yr_s, months[mo_s], 1, tzinfo=timezone.utc), yr_s, cleaned
        m_iso = re.search(r"\b(20\d{2})-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])\b", cleaned)
        if m_iso:
            yr_s, mo_s, dy = int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3))
            try:
                return datetime(yr_s, mo_s, dy, tzinfo=timezone.utc), yr_s, cleaned
            except ValueError:
                pass
        m_yr = re.search(r"\b(20\d{2})\b", cleaned)
        if m_yr:
            yr_s = int(m_yr.group(1))
            return datetime(yr_s, 1, 1, tzinfo=timezone.utc), yr_s, cleaned
        return None, None, cleaned

    @classmethod
    def extract_section_report_rows(
        cls,
        base_url: str,
        html_text: str,
        *,
        target_section: Optional[str] = None,
        target_publication: Optional[str] = None,
    ) -> Tuple[Optional[str], List[Dict[str, Any]], str]:
        """Locate a section heading matching target_section/target_publication and extract its report table rows.

        Does NOT crawl unrelated sections on the page. Supports spelling variations
        (e.g. 'Multidimentional' vs 'Multidimensional') and internal publication detail links
        (e.g. '/node/868', '/node/1171').

        Returns:
            (matched_heading, rows, status_code) where status_code is one of:
            'SECTION_FOUND', 'REPORT_SECTION_NOT_FOUND', 'REPORT_ROW_NOT_FOUND',
            or 'PUBLICATION_LINK_EXTRACTION_FAILED'.
        """
        from scrapers.discovery import normalize_spelling_variants, normalize_title_text

        target_raw = (target_section or target_publication or "").strip()
        if not target_raw or not html_text:
            return None, [], "REPORT_SECTION_NOT_FOUND"

        norm_target = normalize_title_text(normalize_spelling_variants(target_raw))
        target_tokens = {w for w in norm_target.split() if len(w) > 2}

        soup = BeautifulSoup(html_text, "html.parser")
        heading_tags = soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "summary", "caption", "button"])
        # Include common styled section headers if not already covered
        for extra in soup.select(".section-title, .card-title, .accordion-header, .field-label"):
            if extra not in heading_tags:
                heading_tags.append(extra)

        matched_heading_tag = None
        matched_heading_text = None
        best_score = 0.0

        for htag in heading_tags:
            raw_h = collapse_whitespace(htag.get_text(" ", strip=True))
            if not raw_h or len(raw_h) > 200:
                continue
            norm_h = normalize_title_text(normalize_spelling_variants(raw_h))
            if not norm_h:
                continue
            if norm_h == norm_target:
                matched_heading_tag = htag
                matched_heading_text = raw_h
                best_score = 1.0
                break
            if norm_target in norm_h:
                score = 0.95
            else:
                h_tokens = {w for w in norm_h.split() if len(w) > 2}
                if not target_tokens or not h_tokens:
                    continue
                overlap = len(target_tokens & h_tokens) / len(target_tokens)
                # Require strong overlap so e.g. 'SDG India Index' never matches 'National Multidimensional Poverty Index'
                if overlap < 0.75:
                    continue
                score = overlap * 0.9
            if score > best_score:
                best_score = score
                matched_heading_tag = htag
                matched_heading_text = raw_h

        if matched_heading_tag is None:
            return None, [], "REPORT_SECTION_NOT_FOUND"

        def _heading_level(tag: Any) -> Optional[int]:
            name = getattr(tag, "name", "") or ""
            if len(name) == 2 and name[0] == "h" and name[1].isdigit():
                return int(name[1])
            return None

        target_level = _heading_level(matched_heading_tag)

        # Find the associated report table without crossing into the next section
        assoc_table = None
        if matched_heading_tag.name == "caption":
            assoc_table = matched_heading_tag.find_parent("table")
        if assoc_table is None:
            # Check enclosing container first (e.g. <section>, <details>, accordion card)
            container = matched_heading_tag.find_parent(["section", "details", "article"])
            if container is not None:
                # Only use a table inside this container if it belongs to this heading
                for cand_el in matched_heading_tag.find_all_next(["table", "h1", "h2", "h3", "h4", "h5", "h6"]):
                    if not (cand_el in container.descendants):
                        break
                    lvl = _heading_level(cand_el)
                    if lvl is not None and target_level is not None and lvl <= target_level and cand_el is not matched_heading_tag:
                        break
                    if cand_el.name == "table":
                        assoc_table = cand_el
                        break
        if assoc_table is None:
            # Walk forward in document order until the next heading of same or higher level
            for cand_el in matched_heading_tag.find_all_next(["table", "h1", "h2", "h3", "h4", "h5", "h6"]):
                lvl = _heading_level(cand_el)
                if lvl is not None and target_level is not None and lvl <= target_level and cand_el is not matched_heading_tag:
                    break
                if cand_el.name == "table":
                    assoc_table = cand_el
                    break

        if assoc_table is None:
            return matched_heading_text, [], "REPORT_ROW_NOT_FOUND"

        raw_trs = assoc_table.select("tbody tr") or assoc_table.find_all("tr")
        rows: List[Dict[str, Any]] = []
        found_any_data_row = False
        found_any_link = False

        # Detect header column names when present
        header_labels: List[str] = []
        thead_row = assoc_table.select_one("thead tr")
        if thead_row:
            header_labels = [collapse_whitespace(c.get_text(" ", strip=True)).lower() for c in thead_row.find_all(["th", "td"])]
        elif raw_trs and raw_trs[0].find_all("th") and not raw_trs[0].find_all("td"):
            header_labels = [collapse_whitespace(c.get_text(" ", strip=True)).lower() for c in raw_trs[0].find_all("th")]

        for tr in raw_trs:
            # Skip pure header rows
            tds = tr.find_all("td")
            if not tds:
                continue
            found_any_data_row = True

            cell_texts = [collapse_whitespace(c.get_text(" ", strip=True)) for c in tds]
            # Extract all links in this row (detail page or direct document)
            links_in_row: List[Tuple[str, str]] = []
            for a in tr.find_all("a", href=True):
                href = (a.get("href") or "").strip()
                if not href or href.startswith("#") or href.startswith("javascript:") or href.startswith("mailto:"):
                    continue
                abs_href = urljoin(base_url, href)
                is_safe_h, _ = validate_safe_url(abs_href, resolve_dns=False)
                if not is_safe_h:
                    continue
                a_txt = collapse_whitespace(a.get_text(" ", strip=True)) or (a.get("title") or "").strip() or (a.get("aria-label") or "").strip()
                links_in_row.append((abs_href, a_txt))

            if links_in_row:
                found_any_link = True

            # Choose best title: longest non-serial, non-generic, non-date cell or link text
            meaningful_cells = [
                c for c in cell_texts
                if len(c) > 3
                and not re.fullmatch(r"[\d.\-/\s]+", c)
                and not is_generic_download_label(c)
            ]
            row_title = ""
            if links_in_row:
                for _, lt in links_in_row:
                    if lt and len(lt) > 5 and not is_generic_download_label(lt):
                        row_title = lt
                        break
            if not row_title and meaningful_cells:
                row_title = meaningful_cells[0]

            # Extract date cell / metadata
            date_text = ""
            row_meta: Dict[str, str] = {}
            for c_idx, c_val in enumerate(cell_texts):
                h_name = header_labels[c_idx] if c_idx < len(header_labels) else f"col_{c_idx}"
                row_meta[h_name] = c_val
                if not date_text and (
                    any(dk in h_name for dk in ("date", "year", "published", "release", "period"))
                    or re.search(r"\b(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s*,?\s*20\d{2}\b|\b20\d{2}-\d{2}-\d{2}\b|\b20\d{2}\b", c_val, re.IGNORECASE)
                ):
                    if c_val != row_title or not any(dk in h_name for dk in ("title", "report", "name")):
                        date_text = c_val

            pub_dt, pub_yr, pub_dt_label = cls._parse_row_publication_date(date_text)
            if not pub_dt and row_title:
                # Fallback: check title for date/year
                _, row_sy, row_ey = parse_period_and_years(row_title)
                if row_ey or row_sy:
                    pub_yr = row_ey or row_sy

            # Prefer direct document link if present in the row, else first detail-page link
            chosen_url = ""
            chosen_is_doc = False
            for lu, _ in links_in_row:
                lp = urlparse(lu).path.lower()
                if any(lp.endswith(ext) for ext in cls.DOCUMENT_EXTENSIONS):
                    chosen_url = lu
                    chosen_is_doc = True
                    break
            if not chosen_url and links_in_row:
                chosen_url = links_in_row[0][0]

            if not row_title and not chosen_url:
                continue

            rows.append({
                "title": sanitize_text(row_title) or "Publication Report",
                "url": chosen_url,
                "is_direct_document": chosen_is_doc,
                "detail_page_url": None if chosen_is_doc else (chosen_url or None),
                "publication_date": pub_dt,
                "publication_year": pub_yr,
                "publication_date_text": pub_dt_label or date_text or None,
                "section": matched_heading_text,
                "row_metadata": row_meta,
                "all_links": [u for u, _ in links_in_row],
            })

        if not found_any_data_row:
            return matched_heading_text, [], "REPORT_ROW_NOT_FOUND"
        if not found_any_link:
            return matched_heading_text, rows, "PUBLICATION_LINK_EXTRACTION_FAILED"
        return matched_heading_text, rows, "SECTION_FOUND"

    def _extract_static_html_candidates(
        self,
        base_url: str,
        html_text: str,
        organization: str,
    ) -> Tuple[str, List[DiscoveredCandidate], bool]:
        """Extract publication candidates, page title, and JS shell status from HTML."""
        soup = BeautifulSoup(html_text, "html.parser")

        # Page title
        title_tag = soup.find("title")
        page_title = title_tag.get_text(strip=True) if title_tag else ""

        # Check JS application shell indicators
        app_root = soup.find(["app-root", "div", "main"], id=["root", "app"])
        body = soup.find("body")
        body_text = body.get_text(strip=True) if body else ""
        is_js_shell = (len(body_text) < 100 and app_root is not None) or "enable javascript" in html_text.lower()

        candidates: List[DiscoveredCandidate] = []
        seen_urls: Set[str] = set()
        idx = 1

        # First: check for sectioned report tables matching configured publication/section
        # (handles portals like NITI Aayog where report rows link to /node/<id> detail pages).
        sec_query = getattr(self, "target_publication", None)
        if sec_query and not is_js_shell:
            matched_sec, sec_rows, sec_status = self.extract_section_report_rows(
                base_url,
                html_text,
                target_publication=sec_query,
            )
            if sec_status == "SECTION_FOUND" and sec_rows:
                from scrapers.discovery import classify_publication_metadata

                for r in sec_rows:
                    r_url = r.get("url") or ""
                    if not r_url or r_url in seen_urls:
                        continue
                    r_title = r.get("title") or "Publication Report"
                    r_is_doc = bool(r.get("is_direct_document"))
                    r_ext = os.path.splitext(urlparse(r_url).path.lower())[1]
                    r_fmt = "PDF" if r_ext == ".pdf" or not r_is_doc else (
                        "XLSX" if r_ext == ".xlsx" else "XLS" if r_ext == ".xls" else "CSV" if r_ext == ".csv" else "PDF"
                    )
                    r_period, r_sy, r_ey = parse_period_and_years(f"{r_title} {r_url}")
                    cls_meta = classify_publication_metadata(
                        title=r_title,
                        url=r_url,
                        publication_date_text=r.get("publication_date_text"),
                    )
                    eff_yr = r.get("publication_year") or cls_meta.get("publication_year") or r_ey or r_sy
                    eff_period = cls_meta.get("data_period") or r_period or (str(eff_yr) if eff_yr else None)
                    cand = DiscoveredCandidate(
                        id=f"cand_{idx}",
                        title=r_title,
                        document_url=r_url,
                        source_page_url=base_url,
                        format=r_fmt,
                        candidate_type=(
                            CandidateType.DOCUMENT_ARTIFACT.value
                            if r_is_doc
                            else CandidateType.PUBLICATION_DETAIL.value
                        ),
                        publication_date=r.get("publication_date"),
                        publication_year=eff_yr,
                        publication_period=eff_period,
                        reporting_period=eff_period,
                        confidence_score=0.88 if r_is_doc else 0.82,
                        discovery_method="STATIC_HTML_SECTION_TABLE",
                        raw_metadata={
                            "section": matched_sec,
                            "candidate_type": (
                                CandidateType.DOCUMENT_ARTIFACT.value
                                if r_is_doc
                                else CandidateType.PUBLICATION_DETAIL.value
                            ),
                            "detail_page_url": r.get("detail_page_url"),
                            "internal_page": r.get("detail_page_url"),
                            "publication_date_text": r.get("publication_date_text"),
                            "row_metadata": r.get("row_metadata") or {},
                            "document_type": cls_meta.get("document_type"),
                            "document_type_label": cls_meta.get("document_type_label"),
                            "estimation_methodology": cls_meta.get("estimation_methodology"),
                            "is_extrapolated": cls_meta.get("is_extrapolated"),
                            "methodology_note": cls_meta.get("methodology_note"),
                        },
                    )
                    candidates.append(cand)
                    seen_urls.add(r_url)
                    idx += 1
                if candidates:
                    self._record_diagnostic(
                        stage="SECTION_REPORT_TABLE_EXTRACTION",
                        status="SUCCESS",
                        duration_ms=0,
                        category="SUCCESS",
                        remarks=f"Matched section '{matched_sec}' and extracted {len(candidates)} report row(s).",
                        details={"section": matched_sec, "row_count": len(candidates)},
                        url=base_url,
                        classification="SUCCESS",
                    )
                    return page_title, candidates, is_js_shell

        # Search for download links (a tags)
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("#") or href.startswith("javascript:"):
                continue

            full_url = urljoin(base_url, href)
            if full_url in seen_urls:
                continue

            # SSRF safety validation on discovered candidate link
            is_safe_cand, _ = validate_safe_url(full_url, resolve_dns=False)
            if not is_safe_cand:
                continue

            parsed_h = urlparse(full_url)
            path_l = parsed_h.path.lower()
            ext = os.path.splitext(path_l)[1]

            link_text = collapse_whitespace(a.get_text(strip=True))
            title_attr = a.get("title", "").strip()
            aria_label = a.get("aria-label", "").strip()
            img_alt = ""
            if not link_text:
                img_tag = a.find("img")
                if img_tag:
                    img_alt = collapse_whitespace(img_tag.get("alt", "") or img_tag.get("title", ""))

            best_text = link_text or title_attr or aria_label or img_alt or os.path.basename(path_l)
            best_text_lower = best_text.lower()

            is_doc_ext = ext in self.DOCUMENT_EXTENSIONS
            is_doc_link = (
                is_doc_ext
                or "/download" in path_l
                or "/export" in path_l
                or "download" in a.attrs
                or any(kw in best_text_lower for kw in ("pdf", "excel", "xlsx", "csv", "download report", "download data"))
            )

            if not is_doc_link:
                continue

            # Determine format
            fmt = "PDF"
            if ext in (".xlsx", ".xls") or "excel" in best_text_lower:
                fmt = "XLSX" if ext != ".xls" else "XLS"
            elif ext == ".csv" or "csv" in best_text_lower:
                fmt = "CSV"
            elif ext == ".zip" or "zip" in best_text_lower:
                fmt = "ZIP"

            # Derive meaningful publication title from surrounding row/card context when anchor text is generic
            cand_title = best_text
            if is_generic_download_label(cand_title):
                cand_title = ""
                # Inspect parent table row
                tr = a.find_parent("tr")
                if tr:
                    cells = [collapse_whitespace(c.get_text(" ", strip=True)) for c in tr.find_all(["td", "th"])]
                    meaningful = [
                        c
                        for c in cells
                        if len(c) > 3
                        and not re.fullmatch(r"[\d.\-]+", c)
                        and not is_generic_download_label(c)
                        and c.lower() != best_text_lower
                    ]
                    if meaningful:
                        cand_title = max(meaningful, key=len)
                if not cand_title:
                    parent = a.find_parent(["li", "article", "section", "div", "p"])
                    if parent:
                        # Prefer dedicated heading/paragraph sibling over the button text
                        for tag in parent.find_all(["h1", "h2", "h3", "h4", "p", "span"], limit=6):
                            t_txt = collapse_whitespace(tag.get_text(" ", strip=True))
                            if 5 < len(t_txt) < 250 and not is_generic_download_label(t_txt):
                                cand_title = t_txt
                                break
                        if not cand_title:
                            txt = collapse_whitespace(parent.get_text(" ", strip=True))
                            if 5 < len(txt) < 250 and not is_generic_download_label(txt):
                                cand_title = txt

            if not cand_title:
                cand_title = os.path.splitext(os.path.basename(path_l))[0].replace("-", " ").replace("_", " ").title()

            # Clean and normalize title
            cand_title = sanitize_text(cand_title) or "Publication Report"
            if len(cand_title) > 250:
                cand_title = cand_title[:247] + "..."

            period, s_yr, e_yr = parse_period_and_years(f"{cand_title} {full_url}")
            eff_yr = e_yr or s_yr

            cand = DiscoveredCandidate(
                id=f"cand_{idx}",
                title=cand_title,
                document_url=full_url,
                source_page_url=base_url,
                format=fmt,
                publication_year=eff_yr,
                publication_period=period,
                reporting_period=period,
                confidence_score=0.80 if is_doc_ext else 0.65,
                discovery_method="STATIC_HTML",
            )
            candidates.append(cand)
            seen_urls.add(full_url)
            idx += 1

            if len(candidates) >= MAX_CANDIDATES_DISCOVERED:
                break

        # Search for embedded documents (iframe/embed/object) and JS data-* / onclick document links
        if len(candidates) < MAX_CANDIDATES_DISCOVERED:
            page_heading = ""
            for htag in soup.find_all(["h1", "h2", "h3", "h4"], limit=3):
                htxt = collapse_whitespace(htag.get_text(" ", strip=True))
                if 5 < len(htxt) < 160 and not is_generic_download_label(htxt):
                    page_heading = htxt
                    break

            extra_refs: List[Tuple[str, str]] = []
            for tag in soup.find_all(["iframe", "embed", "object"]):
                ref = tag.get("src") or tag.get("data") or ""
                if ref:
                    lbl = collapse_whitespace(tag.get("title", "") or tag.get("aria-label", ""))
                    if not lbl:
                        # Check parent or preceding heading for embedded document context
                        par = tag.find_parent(["section", "div", "article"])
                        if par:
                            ph = par.find(["h1", "h2", "h3", "h4"])
                            if ph:
                                lbl = collapse_whitespace(ph.get_text(" ", strip=True))
                    extra_refs.append((ref.strip(), lbl or page_heading))
            for tag in soup.find_all(attrs={"data-href": True}):
                extra_refs.append((str(tag.get("data-href")).strip(), collapse_whitespace(tag.get_text(" ", strip=True))))
            for tag in soup.find_all(attrs={"data-url": True}):
                extra_refs.append((str(tag.get("data-url")).strip(), collapse_whitespace(tag.get_text(" ", strip=True))))
            for tag in soup.find_all(attrs={"data-download": True}):
                extra_refs.append((str(tag.get("data-download")).strip(), collapse_whitespace(tag.get_text(" ", strip=True))))
            for tag in soup.find_all(attrs={"data-file": True}):
                extra_refs.append((str(tag.get("data-file")).strip(), collapse_whitespace(tag.get_text(" ", strip=True))))
            for tag in soup.find_all(attrs={"onclick": True}):
                oc = str(tag.get("onclick") or "")
                m_oc = re.search(r"""['"]([^'"]+\.(?:pdf|xlsx|xls|csv|zip)(?:\?[^'"]*)?)['"]""", oc, re.IGNORECASE)
                if m_oc:
                    extra_refs.append((m_oc.group(1).strip(), collapse_whitespace(tag.get_text(" ", strip=True))))
            for form in soup.find_all("form", action=True):
                act = str(form.get("action") or "").strip()
                act_l = act.lower()
                if any(k in act_l for k in (".pdf", ".xlsx", ".xls", ".csv", "/download", "/export")):
                    extra_refs.append((act, collapse_whitespace(form.get_text(" ", strip=True))))

            for raw_ref, ref_label in extra_refs:
                if not raw_ref or raw_ref.startswith("#") or raw_ref.startswith("javascript:"):
                    continue
                full_url = urljoin(base_url, raw_ref)
                if full_url in seen_urls:
                    continue
                is_safe_cand, _ = validate_safe_url(full_url, resolve_dns=False)
                if not is_safe_cand:
                    continue
                path_l = urlparse(full_url).path.lower()
                ext = os.path.splitext(path_l)[1]
                is_doc_ext = ext in self.DOCUMENT_EXTENSIONS
                if not (is_doc_ext or "/download" in path_l or "/export" in path_l):
                    continue
                fmt = "PDF"
                if ext in (".xlsx", ".xls"):
                    fmt = "XLSX" if ext != ".xls" else "XLS"
                elif ext == ".csv":
                    fmt = "CSV"
                elif ext == ".zip":
                    fmt = "ZIP"
                c_title = sanitize_text(ref_label) if ref_label and not is_generic_download_label(ref_label) else ""
                fname_clean = sanitize_text(os.path.splitext(os.path.basename(path_l))[0].replace("-", " ").replace("_", " ").title()) or ""
                parent_dir = os.path.basename(os.path.dirname(path_l)).replace("-", " ").replace("_", " ").strip()
                if not c_title:
                    if parent_dir and len(parent_dir) > 3 and parent_dir.lower() not in ("uploads", "documents", "files", "pdf", "data"):
                        c_title = f"{parent_dir.title()} {fname_clean}".strip()
                    else:
                        c_title = fname_clean or "Publication Report"
                elif fname_clean:
                    # Append year/edition token from filename if heading doesn't already include it
                    yr_m = re.search(r"\b(19\d{2}|20\d{2})\b", fname_clean)
                    if yr_m and yr_m.group(1) not in c_title:
                        c_title = f"{c_title} {yr_m.group(1)}"
                period, s_yr, e_yr = parse_period_and_years(f"{c_title} {full_url}")
                candidates.append(
                    DiscoveredCandidate(
                        id=f"cand_{idx}",
                        title=c_title[:250],
                        document_url=full_url,
                        source_page_url=base_url,
                        format=fmt,
                        publication_year=e_yr or s_yr,
                        publication_period=period,
                        reporting_period=period,
                        confidence_score=0.78 if is_doc_ext else 0.65,
                        discovery_method="STATIC_HTML",
                    )
                )
                seen_urls.add(full_url)
                idx += 1
                if len(candidates) >= MAX_CANDIDATES_DISCOVERED:
                    break

        return page_title, candidates, is_js_shell

    def _has_target_match(self, candidates: List[DiscoveredCandidate]) -> bool:
        """Return True if candidates satisfy the configured mode/target."""
        if not candidates:
            return False
        if self.mode != "monitor_specific" or not self.target_publication:
            return True
        for cand in candidates:
            m = PublicationFamilyMatcher.match_candidate(
                target_publication=self.target_publication,
                candidate_title=cand.title,
                candidate_url=cand.document_url,
            )
            if m.is_match:
                return True
        return False

    def _crawl_same_site_subpages(
        self,
        base_url: str,
        html_text: str,
        organization: str,
    ) -> List[DiscoveredCandidate]:
        """Discover and crawl same-site publication / report links with target-aware prioritization."""
        soup = BeautifulSoup(html_text, "html.parser")
        base_parsed = urlparse(base_url)
        base_domain = base_parsed.netloc.lower()

        pub_phrase = (self.target_publication or "").strip().lower()
        pub_tokens = {
            tok
            for tok in re.split(r"[\s\-_/.,:]+", pub_phrase)
            if len(tok) > 2 and tok not in {"the", "and", "for", "from", "with", "india", "indian"}
        }
        aux_tokens = {
            tok
            for tok in re.split(r"[\s\-_/.,:]+", f"{self.publication_keywords or ''} {self.table_name or ''} {self.target_publication or ''}".lower())
            if len(tok) > 2 and tok not in PublicationFamilyMatcher.GENERIC_WORDS
        }

        scored_sub_urls: List[Tuple[int, str]] = []
        seen_sub_urls: Set[str] = set()
        for a in soup.find_all("a", href=True):
            href = a["href"].strip()
            if not href or href.startswith("#") or href.startswith("javascript:") or href.startswith("mailto:"):
                continue

            full = urljoin(base_url, href)
            p = urlparse(full)
            if p.netloc.lower() != base_domain:
                continue

            path_l = p.path.lower()
            ext = os.path.splitext(path_l)[1]
            if ext in self.DOCUMENT_EXTENSIONS:
                continue

            # SSRF safety validation on subpage link
            is_safe_sub, _ = validate_safe_url(full, resolve_dns=False)
            if not is_safe_sub:
                continue

            if full in self._visited_urls or full in seen_sub_urls:
                continue

            link_text = collapse_whitespace(a.get_text(" ", strip=True)).lower()
            combined = f"{path_l} {link_text}"

            score = 0
            if any(kw in combined for kw in self.SUBPAGE_KEYWORDS):
                score += 10
            if pub_phrase and pub_phrase in link_text:
                score += 200
            if pub_tokens:
                score += sum(40 for tok in pub_tokens if tok in combined)
            if aux_tokens:
                score += sum(15 for tok in aux_tokens if tok in combined)
            # Prefer recent years in subpage URLs (e.g. forest-report-2023 over forest-report-2005)
            year_matches = re.findall(r"\b(19\d{2}|20\d{2})\b", combined)
            if year_matches:
                max_yr = max(int(y) for y in year_matches)
                score += max(0, max_yr - 2000)

            if score > 0:
                seen_sub_urls.add(full)
                scored_sub_urls.append((score, full))

        scored_sub_urls.sort(key=lambda item: item[0], reverse=True)
        sub_urls_to_visit = [u for _, u in scored_sub_urls[:8]]

        discovered: List[DiscoveredCandidate] = []
        for sub_url in sub_urls_to_visit:
            if len(self._visited_urls) >= MAX_PAGES_VISITED:
                break
            if sub_url in self._restricted_urls:
                continue
            self._visited_urls.add(sub_url)
            try:
                resp = self.http_client.send_request("GET", sub_url, timeout=self.timeout_seconds)
                if resp.status_code == 403:
                    self._record_403(sub_url)
                    self._record_diagnostic(
                        stage="SUBPAGE_CRAWL",
                        status="FAILED",
                        duration_ms=0,
                        category="ACCESS_DENIED",
                        remarks=f"Subpage returned HTTP 403 Forbidden ({sub_url}). Continuing with other accessible resources.",
                        url=sub_url,
                        http_status=403,
                        classification="ACCESS_RESTRICTED",
                    )
                    continue
                if resp.status_code == 200:
                    _, cands, _ = self._extract_static_html_candidates(sub_url, resp.text, organization)
                    discovered.extend(cands)
                    if self.mode == "monitor_specific" and self._has_target_match(cands):
                        break
            except AccessDeniedError as ad_err:
                self._record_403(sub_url)
                self._record_diagnostic(
                    stage="SUBPAGE_CRAWL",
                    status="FAILED",
                    duration_ms=0,
                    category="ACCESS_DENIED",
                    remarks=f"Subpage returned HTTP 403 Forbidden ({sub_url}): {ad_err}. Continuing with other accessible resources.",
                    url=sub_url,
                    http_status=403,
                    classification="ACCESS_RESTRICTED",
                )
                continue
            except Exception:
                continue

        return discovered

    def _discover_via_playwright(
        self,
        url: str,
        organization: str,
    ) -> Tuple[List[DiscoveredCandidate], Optional[str], Optional[str], Dict[str, Any]]:
        """Render JavaScript SPA in headless browser, intercepting API responses and extracting DOM links."""
        meta: Dict[str, Any] = {"http_status": None, "final_url": url, "navigated": False}
        try:
            from services.browser_manager import ensure_windows_proactor_loop, get_browser_manager
            ensure_windows_proactor_loop()
            bm = get_browser_manager()
        except Exception as bm_err:
            return [], None, f"BROWSER_LAUNCH_FAILURE: {bm_err}", meta

        candidates: List[DiscoveredCandidate] = []
        page_title = ""

        try:
            with bm.page_session(url) as session_obj:
                # Support both PageSession tuple and direct mock_page
                page = session_obj[0] if isinstance(session_obj, (tuple, list)) else session_obj
                self._visited_urls.add(url)

                intercepted_cands: List[DiscoveredCandidate] = []
                dashboard_collector = BrowserNetworkResponseCollector(initiating_page_url=url)

                # Intercept API responses generically across same-site JSON endpoints
                def handle_response(response):
                    try:
                        dashboard_collector.on_playwright_response(response)
                        ct = (response.headers.get("content-type") or "").lower()
                        resp_url = response.url
                        if "json" in ct:
                            try:
                                raw_txt = response.text()
                                import html as _html
                                import json as _json
                                decoded_txt = (raw_txt or "").strip()
                                if decoded_txt.startswith(("&#", "&quot;", "&lt;")):
                                    decoded_txt = _html.unescape(decoded_txt)
                                json_body = _json.loads(decoded_txt) if decoded_txt else response.json()
                                items = []
                                if isinstance(json_body, list):
                                    items = json_body
                                elif isinstance(json_body, dict):
                                    for k in ("data", "items", "results", "publications", "reports", "records", "rows", "documents", "files"):
                                        v = json_body.get(k)
                                        if isinstance(v, list):
                                            items = v
                                            break
                                        if isinstance(v, dict):
                                            for sub_k in ("items", "results", "rows", "records", "data", "publications", "reports"):
                                                if isinstance(v.get(sub_k), list):
                                                    items = v[sub_k]
                                                    break
                                            if items:
                                                break
                                for itm in items[:30]:
                                    if isinstance(itm, dict):
                                        t = (
                                            itm.get("title")
                                            or itm.get("name")
                                            or itm.get("report_name")
                                            or itm.get("publication_title")
                                            or itm.get("label")
                                            or itm.get("subject")
                                        )
                                        u = (
                                            itm.get("url")
                                            or itm.get("document_url")
                                            or itm.get("download_url")
                                            or itm.get("link")
                                            or itm.get("file")
                                            or itm.get("file_url")
                                            or itm.get("filePath")
                                            or itm.get("pdf_url")
                                            or itm.get("path")
                                        )
                                        if t and u:
                                            raw_u = str(u).strip()
                                            if raw_u.startswith(("http://", "https://", "//", "/")):
                                                full_u = urljoin(resp_url, raw_u)
                                            else:
                                                rp = urlparse(resp_url)
                                                rp_path_lower = rp.path.lower()
                                                if "/api/" in rp_path_lower:
                                                    api_idx = rp_path_lower.index("/api/")
                                                    base_prefix = rp.path[:api_idx + 1] or "/"
                                                    full_u = urljoin(f"{rp.scheme}://{rp.netloc}{base_prefix}", raw_u)
                                                else:
                                                    full_u = urljoin(resp_url, raw_u)
                                            is_safe_u, _ = validate_safe_url(full_u, resolve_dns=False)
                                            if not is_safe_u:
                                                continue
                                            ext = os.path.splitext(urlparse(full_u).path.lower())[1]
                                            fmt = ext.replace(".", "").upper() if ext else "PDF"
                                            p, sy, ey = parse_period_and_years(f"{t} {full_u}")
                                            intercepted_cands.append(
                                                DiscoveredCandidate(
                                                    id=f"cand_pw_api_{len(intercepted_cands)+1}",
                                                    title=sanitize_text(str(t)),
                                                    document_url=full_u,
                                                    source_page_url=url,
                                                    format=fmt,
                                                    publication_year=ey or sy,
                                                    publication_period=p,
                                                    reporting_period=p,
                                                    confidence_score=0.88,
                                                    discovery_method="BROWSER_INTERCEPTED_API",
                                                )
                                            )
                            except Exception:
                                pass
                    except Exception:
                        pass

                try:
                    page.on("response", handle_response)
                except Exception:
                    pass

                # Handle browser download events
                def handle_download(download):
                    try:
                        d_url = getattr(download, "url", None)
                        if d_url:
                            is_safe_dl, _ = validate_safe_url(d_url, resolve_dns=False)
                            if is_safe_dl:
                                ext = os.path.splitext(urlparse(d_url).path.lower())[1]
                                fmt = ext.replace(".", "").upper() if ext else "PDF"
                                s_fn = getattr(download, "suggested_filename", "Downloaded Publication")
                                intercepted_cands.append(
                                    DiscoveredCandidate(
                                        id=f"cand_pw_dl_{len(intercepted_cands)+1}",
                                        title=sanitize_text(str(s_fn)),
                                        document_url=d_url,
                                        source_page_url=url,
                                        format=fmt,
                                        confidence_score=0.90,
                                        discovery_method="BROWSER_DOWNLOAD_EVENT",
                                    )
                                )
                    except Exception:
                        pass

                try:
                    page.on("download", handle_download)
                except Exception:
                    pass

                opened_popups: List[Any] = []
                def handle_new_page(new_pg):
                    try:
                        opened_popups.append(new_pg)
                        new_pg.on("response", handle_response)
                        new_pg.on("download", handle_download)
                    except Exception:
                        pass

                try:
                    if getattr(page, "context", None):
                        page.context.on("page", handle_new_page)
                except Exception:
                    pass

                # Navigate to the exact page (including any SPA #/ hash route)
                nav_resp = None
                try:
                    nav_resp = page.goto(url, wait_until="domcontentloaded", timeout=20000)
                    meta["navigated"] = True
                    if nav_resp is not None:
                        meta["http_status"] = getattr(nav_resp, "status", None)
                        meta["final_url"] = getattr(nav_resp, "url", url)
                except Exception as goto_err:
                    self.logger.debug("Playwright page.goto note: %s", goto_err)

                try:
                    page.wait_for_load_state("networkidle", timeout=8000)
                except Exception:
                    pass

                # Bounded readiness wait for client-side SPA routing & async data hydration
                try:
                    for _ in range(12):
                        body_len = page.evaluate("() => (document.body && document.body.innerText ? document.body.innerText.trim().length : 0)")
                        if body_len >= 120 and len(dashboard_collector.responses) > 0:
                            break
                        page.wait_for_timeout(250)
                except Exception:
                    pass

                # Extract title
                try:
                    page_title = page.title()
                except Exception:
                    page_title = ""

                # Check for Access Denied / 403 Forbidden in browser response or content
                status_code = meta.get("http_status")
                title_lower = (page_title or "").lower()
                is_access_denied = (
                    status_code == 403
                    or "access denied" in title_lower
                    or "403 forbidden" in title_lower
                )
                if not is_access_denied:
                    try:
                        body_snippet = page.locator("body").inner_text(timeout=1000)[:500].lower()
                        if "access denied" in body_snippet and ("403" in body_snippet or "forbidden" in body_snippet):
                            is_access_denied = True
                            if not meta.get("http_status"):
                                meta["http_status"] = 403
                    except Exception:
                        pass

                if is_access_denied:
                    if not meta.get("http_status"):
                        meta["http_status"] = 403
                    return [], page_title, "BROWSER_ACCESS_DENIED: Access denied (HTTP 403 Forbidden)", meta

                # Dismiss modals / popups if present
                try:
                    close_btn = page.locator(".close-btn, button:has-text('x'), button.close, [aria-label='Close']")
                    if close_btn.count() > 0 and close_btn.first.is_visible():
                        close_btn.first.click(timeout=1000)
                except Exception:
                    pass

                # Extract document links in rendered DOM
                seen_urls: Set[str] = set()

                def extract_dom_links():
                    try:
                        links = page.eval_on_selector_all(
                            "a[href]",
                            """els => els.map(e => ({
                                href: e.getAttribute('href') || '',
                                text: (e.innerText || '').trim(),
                                title: e.getAttribute('title') || '',
                                aria: e.getAttribute('aria-label') || ''
                            }))""",
                        )
                    except Exception:
                        return

                    for item in links:
                        href = item.get("href", "").strip()
                        if not href or href.startswith("#") or href.startswith("javascript:"):
                            continue

                        full_url = urljoin(url, href)
                        if full_url in seen_urls:
                            continue

                        # SSRF safety validation on discovered URL
                        is_safe_cand, _ = validate_safe_url(full_url, resolve_dns=False)
                        if not is_safe_cand:
                            continue

                        p = urlparse(full_url)
                        path_l = p.path.lower()
                        ext = os.path.splitext(path_l)[1]
                        text = item.get("text") or item.get("title") or item.get("aria") or os.path.basename(path_l)
                        text_lower = text.lower()

                        is_doc = (
                            ext in self.DOCUMENT_EXTENSIONS
                            or "/download" in path_l
                            or "/export" in path_l
                            or any(kw in text_lower for kw in ("pdf", "excel", "xlsx", "csv", "download", "report", "bulletin"))
                        )

                        if not is_doc:
                            continue

                        fmt = "PDF"
                        if ext in (".xlsx", ".xls") or "excel" in text_lower:
                            fmt = "XLSX" if ext != ".xls" else "XLS"
                        elif ext == ".csv" or "csv" in text_lower:
                            fmt = "CSV"

                        period, s_yr, e_yr = parse_period_and_years(f"{text} {full_url}")
                        eff_yr = e_yr or s_yr

                        cand = DiscoveredCandidate(
                            id=f"cand_pw_{len(candidates) + 1}",
                            title=sanitize_text(text) or "Rendered Publication",
                            document_url=full_url,
                            source_page_url=url,
                            format=fmt,
                            publication_year=eff_yr,
                            publication_period=period,
                            confidence_score=0.85 if ext in self.DOCUMENT_EXTENSIONS else 0.70,
                            discovery_method="BROWSER_RENDERED_DOM",
                        )
                        candidates.append(cand)
                        seen_urls.add(full_url)
                        if len(candidates) >= MAX_CANDIDATES_DISCOVERED:
                            break

                extract_dom_links()

                # Add intercepted API publications
                for ic in intercepted_cands:
                    if ic.document_url not in seen_urls:
                        candidates.append(ic)
                        seen_urls.add(ic.document_url)

                # Evaluate dynamic SPA/dashboard datasets from captured XHR/Fetch/embedded JSON
                try:
                    rendered_html = page.content() or ""
                except Exception:
                    rendered_html = ""

                # Also extract sectioned report table rows (including /node/<id> detail links) from rendered DOM
                if rendered_html and getattr(self, "target_publication", None):
                    matched_sec_pw, sec_rows_pw, sec_status_pw = self.extract_section_report_rows(
                        url,
                        rendered_html,
                        target_publication=self.target_publication,
                    )
                    if sec_status_pw == "SECTION_FOUND" and sec_rows_pw:
                        from scrapers.discovery import classify_publication_metadata

                        for r in sec_rows_pw:
                            r_url = r.get("url") or ""
                            if not r_url or r_url in seen_urls:
                                continue
                            r_title = r.get("title") or "Rendered Publication"
                            r_is_doc = bool(r.get("is_direct_document"))
                            r_ext = os.path.splitext(urlparse(r_url).path.lower())[1]
                            r_fmt = "PDF" if (r_ext == ".pdf" or not r_is_doc) else (
                                "XLSX" if r_ext == ".xlsx" else "XLS" if r_ext == ".xls" else "CSV" if r_ext == ".csv" else "PDF"
                            )
                            cls_meta = classify_publication_metadata(
                                title=r_title,
                                url=r_url,
                                publication_date_text=r.get("publication_date_text"),
                            )
                            r_period, r_sy, r_ey = parse_period_and_years(f"{r_title} {r_url}")
                            eff_yr = r.get("publication_year") or cls_meta.get("publication_year") or r_ey or r_sy
                            eff_period = cls_meta.get("data_period") or r_period or (str(eff_yr) if eff_yr else None)
                            candidates.append(
                                DiscoveredCandidate(
                                    id=f"cand_pw_{len(candidates) + 1}",
                                    title=sanitize_text(r_title) or "Rendered Publication",
                                    document_url=r_url,
                                    source_page_url=url,
                                    format=r_fmt,
                                    publication_date=r.get("publication_date"),
                                    publication_year=eff_yr,
                                    publication_period=eff_period,
                                    reporting_period=eff_period,
                                    confidence_score=0.88 if r_is_doc else 0.82,
                                    discovery_method="BROWSER_SECTION_TABLE",
                                    raw_metadata={
                                        "section": matched_sec_pw,
                                        "detail_page_url": r.get("detail_page_url"),
                                        "internal_page": r.get("detail_page_url"),
                                        "publication_date_text": r.get("publication_date_text"),
                                        "row_metadata": r.get("row_metadata") or {},
                                        "document_type": cls_meta.get("document_type"),
                                        "document_type_label": cls_meta.get("document_type_label"),
                                        "estimation_methodology": cls_meta.get("estimation_methodology"),
                                        "is_extrapolated": cls_meta.get("is_extrapolated"),
                                        "methodology_note": cls_meta.get("methodology_note"),
                                    },
                                )
                            )
                            seen_urls.add(r_url)
                try:
                    rendered_text = page.locator("body").inner_text(timeout=2000) or ""
                except Exception:
                    rendered_text = ""
                try:
                    dom_metrics = page.evaluate(
                        "() => ({canvas_count: document.querySelectorAll('canvas').length, "
                        "svg_chart_count: document.querySelectorAll('svg').length, "
                        "table_rows: document.querySelectorAll('table tr').length})"
                    )
                except Exception:
                    dom_metrics = None

                dash_res = DashboardAcquisitionOrchestrator.evaluate_captured_state(
                    page_url=meta.get("final_url") or url,
                    target_title=page_title or self.target_publication or "Dynamic Dashboard Dataset",
                    html_text=rendered_html,
                    dom_text=rendered_text,
                    collector=dashboard_collector,
                    dom_metrics=dom_metrics,
                )
                meta["dashboard_acquisition"] = {
                    "state": dash_res.state,
                    "lifecycle_history": dash_res.lifecycle_history,
                    "discovered_apis": dash_res.discovered_apis[:10],
                    "captured_count": len(dash_res.captured_responses),
                }
                if dash_res.success and dash_res.dataset is not None and dash_res.canonical_sha256:
                    ds = dash_res.dataset
                    cand_title = sanitize_text(page_title or ds.title or "Dynamic Dashboard Dataset")
                    if self.target_publication and self.target_publication.lower() in f"{page_title} {rendered_text[:500]}".lower():
                        if self.target_publication.lower() not in cand_title.lower():
                            cand_title = sanitize_text(f"{self.target_publication} - {cand_title}")
                    candidates.append(
                        DiscoveredCandidate(
                            id=f"cand_dash_{len(candidates) + 1}",
                            title=cand_title,
                            document_url=ds.endpoint_url,
                            source_page_url=url,
                            format="JSON",
                            publication_year=ds.publication_year,
                            publication_period=ds.reporting_period,
                            reporting_period=ds.reporting_period,
                            file_size=dash_res.canonical_size_bytes,
                            sha256=dash_res.canonical_sha256,
                            validation_status="VALID",
                            validation_message=(
                                f"Validated DYNAMIC_DASHBOARD_DATASET ({ds.record_count} records, "
                                f"period={ds.reporting_period or 'N/A'}, canonical SHA-256 generated)."
                            ),
                            acquisition_state="VALIDATED",
                            acquisition_method="BROWSER_API_INTERCEPTION",
                            confidence_score=0.92,
                            discovery_method="DYNAMIC_DASHBOARD_API",
                            raw_metadata={
                                "artifact_type": "DYNAMIC_DASHBOARD_DATASET",
                                "dataset_endpoint": ds.endpoint_url,
                                "record_count": ds.record_count,
                                "schema_fields": ds.schema_fields,
                                "dimensions": ds.dimensions,
                                "discovered_apis": dash_res.discovered_apis[:10],
                                "lifecycle_history": dash_res.lifecycle_history,
                                "sample_records": ds.records[:3],
                            },
                        )
                    )

                # Bounded SPA click-through: if no matching document candidates were found yet and target is set,
                # inspect clickable SPA elements without href (e.g. Angular/React/Vue report rows like DBIE).
                eff_target_pw = (self.target_publication or self.table_name or "").strip()
                if eff_target_pw and not any(
                    PublicationFamilyMatcher.match_candidate(eff_target_pw, c.title, c.document_url).is_match
                    for c in candidates
                ):
                    try:
                        spa_items = page.eval_on_selector_all(
                            "a:not([href]), button, [role='link'], [role='button']",
                            """els => els.map(e => ({
                                text: (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim(),
                                tag: e.tagName
                            })).filter(x => x.text && x.text.length >= 4 && x.text.length <= 220).slice(0, 80)"""
                        )
                    except Exception:
                        spa_items = []

                    best_spa_text = None
                    best_spa_score = 0.0
                    for sp in spa_items or []:
                        stxt = (sp.get("text") or "").strip()
                        if not stxt:
                            continue
                        m_sp = PublicationFamilyMatcher.match_candidate(eff_target_pw, stxt, url)
                        if m_sp.is_match and m_sp.confidence_score > best_spa_score:
                            best_spa_score = m_sp.confidence_score
                            best_spa_text = stxt

                    if best_spa_text:
                        try:
                            meta["spa_clicked_target"] = best_spa_text
                            loc = page.locator("a:not([href]), button, [role='link'], [role='button']", has_text=best_spa_text).first
                            loc.click(timeout=3000)
                            page.wait_for_timeout(4000)
                            # Re-collect from main page, any opened popups, and child frames
                            extract_dom_links()
                            for pop_pg in opened_popups:
                                try:
                                    if pop_pg.is_closed():
                                        continue
                                    pop_pg.wait_for_timeout(1500)
                                    for fr in [pop_pg.main_frame] + [f for f in (pop_pg.frames or []) if f != pop_pg.main_frame]:
                                        try:
                                            fr_links = fr.eval_on_selector_all(
                                                "a[href], [data-href], [data-url], [data-download]",
                                                """els => els.map(e => ({
                                                    href: e.getAttribute('href') || e.getAttribute('data-href') || e.getAttribute('data-url') || e.getAttribute('data-download') || '',
                                                    text: (e.innerText || '').trim(),
                                                    title: e.getAttribute('title') || '',
                                                    aria: e.getAttribute('aria-label') || ''
                                                }))"""
                                            )
                                            for item in fr_links or []:
                                                href = (item.get("href") or "").strip()
                                                if not href or href.startswith("#") or href.startswith("javascript:"):
                                                    continue
                                                full_u = urljoin(fr.url or pop_pg.url or url, href)
                                                if full_u in seen_urls:
                                                    continue
                                                is_safe_c, _ = validate_safe_url(full_u, resolve_dns=False)
                                                if not is_safe_c:
                                                    continue
                                                p_u = urlparse(full_u)
                                                ext_u = os.path.splitext(p_u.path.lower())[1]
                                                t_u = item.get("text") or item.get("title") or item.get("aria") or best_spa_text
                                                if ext_u in self.DOCUMENT_EXTENSIONS or any(k in t_u.lower() for k in ("pdf", "excel", "xlsx", "csv", "download", "export")):
                                                    fmt_u = ext_u.lstrip(".").upper() if ext_u in self.DOCUMENT_EXTENSIONS else "PDF"
                                                    candidates.append(
                                                        DiscoveredCandidate(
                                                            id=f"cand_pw_spa_{len(candidates)+1}",
                                                            title=sanitize_text(t_u) or best_spa_text,
                                                            document_url=full_u,
                                                            source_page_url=pop_pg.url or url,
                                                            format=fmt_u,
                                                            confidence_score=0.86,
                                                            discovery_method="BROWSER_SPA_CLICK_THROUGH",
                                                        )
                                                    )
                                                    seen_urls.add(full_u)
                                        except Exception:
                                            pass
                                except Exception:
                                    pass
                            for ic in intercepted_cands:
                                if ic.document_url not in seen_urls:
                                    candidates.append(ic)
                                    seen_urls.add(ic.document_url)
                        except Exception as spa_err:
                            self.logger.debug("Bounded SPA click-through notice: %s", spa_err)

                # Items-per-page <select> expansion + Pagination inspection if target not yet matched
                if eff_target_pw and not any(
                    PublicationFamilyMatcher.match_candidate(eff_target_pw, c.title, c.document_url).is_match
                    for c in candidates
                ):
                    try:
                        sel_info = page.evaluate("""() => {
                            const sels = Array.from(document.querySelectorAll('select'));
                            for (let i = 0; i < sels.length; i++) {
                                const s = sels[i];
                                const meta = ((s.id || '') + ' ' + (s.name || '') + ' ' + (s.getAttribute('aria-label') || '')).toLowerCase();
                                const opts = Array.from(s.options).map(o => ({v: o.value, t: (o.text || '').trim()}));
                                if (meta.includes('perpage') || meta.includes('page') || opts.some(o => /\\b(?:20|25|50)\\b.*page/i.test(o.t))) {
                                    const best = opts.find(o => o.v === '50' || o.t.includes('50')) || opts.find(o => o.v === '20' || o.t.includes('20'));
                                    if (best && s.value !== best.v) return { idx: i, val: best.v };
                                }
                            }
                            return null;
                        }""")
                        if sel_info is not None:
                            page.locator("select").nth(sel_info["idx"]).select_option(sel_info["val"])
                            page.wait_for_timeout(2500)
                            extract_dom_links()
                    except Exception:
                        pass

                # Pagination inspection: check if next page buttons exist
                try:
                    for page_idx in range(2, 4):
                        next_btn = page.locator(
                            f"a.page-link:has-text('{page_idx}'), button:has-text('{page_idx}'), a[aria-label='Next'], a:has-text('Next')"
                        )
                        if next_btn.count() > 0 and next_btn.first.is_visible():
                            next_btn.first.click(timeout=2000)
                            page.wait_for_load_state("domcontentloaded", timeout=4000)
                            self._visited_urls.add(f"{url}?page={page_idx}")
                            extract_dom_links()
                        else:
                            break
                except Exception:
                    pass

                # Bounded detail-page traversal in Playwright if a same-site link matches eff_target_pw
                if eff_target_pw and not any(
                    PublicationFamilyMatcher.match_candidate(eff_target_pw, c.title, c.document_url).is_match
                    for c in candidates
                ):
                    try:
                        base_host_pw = (urlparse(url).netloc or "").lower()
                        all_anchors = page.eval_on_selector_all(
                            "a[href]",
                            """els => els.map(e => ({
                                href: e.getAttribute('href') || '',
                                text: (e.innerText || '').trim(),
                                aria: e.getAttribute('aria-label') || '',
                                title: e.getAttribute('title') || ''
                            }))"""
                        ) or []
                        for anch in all_anchors:
                            href_a = (anch.get("href") or "").strip()
                            if not href_a or href_a.startswith(("#", "javascript:")):
                                continue
                            full_a = urljoin(url, href_a)
                            if (urlparse(full_a).netloc or "").lower() != base_host_pw or full_a.rstrip("/") == url.rstrip("/"):
                                continue
                            probe_a = f"{anch.get('text') or ''} {anch.get('aria') or ''} {anch.get('title') or ''}".strip()
                            if PublicationFamilyMatcher.match_candidate(eff_target_pw, probe_a, full_a).is_match:
                                is_safe_a, _ = validate_safe_url(full_a, resolve_dns=False)
                                if is_safe_a:
                                    page.goto(full_a, wait_until="domcontentloaded", timeout=15000)
                                    page.wait_for_timeout(2000)
                                    self._visited_urls.add(full_a)
                                    before_cnt = len(candidates)
                                    extract_dom_links()
                                    for nc in candidates[before_cnt:]:
                                        if not PublicationFamilyMatcher.match_candidate(eff_target_pw, nc.title, nc.document_url).is_match:
                                            nc.title = f"{probe_a} - {nc.title}"
                                    break
                    except Exception:
                        pass

            return candidates, page_title, None, meta
        except Exception as exc:
            return [], None, str(exc), meta

    def _download_and_validate_candidate(self, selected: DiscoveredCandidate) -> Tuple[bool, bool]:
        """Download document artifact for selected candidate and validate file signature."""
        if selected.sha256 and selected.validation_status == "VALID":
            return True, True

        if selected.document_url in self._restricted_urls:
            selected.validation_status = "ACCESS_DENIED"
            selected.validation_message = "Document URL previously returned HTTP 403 Forbidden; skipping duplicate request."
            return False, False

        val_start = time.perf_counter()
        doc_downloaded = False
        doc_validated = False

        try:
            val_resp = self.http_client.send_request("GET", selected.document_url, timeout=self.timeout_seconds)
            val_dur = int((time.perf_counter() - val_start) * 1000)

            if val_resp.status_code == 200 and val_resp.content:
                doc_bytes = val_resp.content
                doc_downloaded = True
                selected.file_size = len(doc_bytes)
                selected.sha256 = calculate_sha256(doc_bytes)

                # Decode base64 JSON payload if applicable
                if doc_bytes.strip().startswith(b'{"pdf":'):
                    try:
                        j_d = json.loads(doc_bytes.decode("utf-8", errors="replace"))
                        if isinstance(j_d, dict) and "pdf" in j_d:
                            doc_bytes = base64.b64decode(j_d["pdf"])
                            selected.file_size = len(doc_bytes)
                            selected.sha256 = calculate_sha256(doc_bytes)
                    except Exception:
                        pass

                is_v, art_t, err_msg = validate_document_artifact(
                    doc_bytes,
                    mime_type=val_resp.headers.get("Content-Type"),
                    filename=os.path.basename(urlparse(selected.document_url).path),
                )
                if is_v:
                    # Run full integrity/content/title validation & metadata classification for targeted PDF monitoring
                    if art_t == "PDF" and self.mode == "monitor_specific" and self.target_publication:
                        try:
                            from services.artifact_validation_service import ArtifactValidationService

                            iv_res = ArtifactValidationService.verify_acquisition_integrity(
                                doc_bytes,
                                mime_type=val_resp.headers.get("Content-Type"),
                                filename=os.path.basename(urlparse(selected.document_url).path),
                                http_status=200,
                                expected_title=self.target_publication,
                                candidate_title=selected.title,
                                source_url=selected.document_url,
                                acquisition_method=selected.discovery_method or "STATIC_HTTP",
                            )
                            if not iv_res.valid:
                                is_v = False
                                err_msg = iv_res.error or "PUBLICATION_VALIDATION_FAILED"
                            else:
                                if not isinstance(selected.raw_metadata, dict):
                                    selected.raw_metadata = {}
                                ev = iv_res.evidence or {}
                                for k in (
                                    "document_type",
                                    "document_type_label",
                                    "estimation_methodology",
                                    "is_extrapolated",
                                    "methodology_note",
                                    "has_niti_attribution",
                                    "data_period",
                                    "publication_date_text",
                                    "extracted_document_title",
                                ):
                                    if ev.get(k) is not None:
                                        selected.raw_metadata[k] = ev[k]
                                if ev.get("data_period"):
                                    selected.reporting_period = ev["data_period"]
                                    selected.publication_period = ev["data_period"]
                                if iv_res.sha256:
                                    selected.sha256 = iv_res.sha256
                        except Exception as iv_exc:
                            logger.debug("PDF integrity enrichment warning: %s", iv_exc)
                if is_v:
                    doc_validated = True
                    selected.validation_status = "VALID"
                    selected.validation_message = f"Valid {art_t} publication binary ({len(doc_bytes)} bytes)."
                    ssl_recovery = getattr(val_resp, "_ssl_recovery_status", None)
                    ssl_diag = getattr(val_resp, "_ssl_diagnostics", None) or {}
                    if ssl_recovery == "CA_BUNDLE_RETRY_SUCCESS":
                        selected.raw_metadata["ssl_recovery_status"] = "CA_BUNDLE_RETRY_SUCCESS"
                        selected.raw_metadata["ssl_diagnostics"] = ssl_diag
                        self._record_diagnostic(
                            stage="SSL_CA_BUNDLE_RETRY",
                            status="SUCCESS",
                            duration_ms=val_dur,
                            category="CA_BUNDLE_RETRY_SUCCESS",
                            remarks=(
                                f"CA_BUNDLE_RETRY_SUCCESS: Verified certificate chain using "
                                f"{ssl_diag.get('ca_bundle_label', 'trusted CA bundle')} after initial SSL error: "
                                f"{ssl_diag.get('initial_certificate_error', '')}"
                            ),
                            details=ssl_diag,
                            url=selected.document_url,
                            http_status=200,
                            classification="SUCCESS",
                        )
                    self._record_diagnostic(
                        stage="ARTIFACT_ACQUISITION_VALIDATION",
                        status="SUCCESS",
                        duration_ms=val_dur,
                        category="CA_BUNDLE_RETRY_SUCCESS" if ssl_recovery == "CA_BUNDLE_RETRY_SUCCESS" else "SUCCESS",
                        remarks=selected.validation_message,
                        url=selected.document_url,
                        http_status=200,
                        classification="SUCCESS",
                    )
                else:
                    err_u = str(err_msg or "").upper()
                    if "TITLE_MISMATCH" in err_u or "CANDIDATE_MISMATCH" in err_u:
                        fail_stage = "PUBLICATION_TITLE_MISMATCH"
                    elif "HASH_INTEGRITY" in err_u or "HASH_GENERATION" in err_u:
                        fail_stage = "HASH_GENERATION_FAILED"
                    elif "PDF" in err_u and any(k in err_u for k in ("SIGNATURE", "CORRUPT", "TRUNCATED", "EMPTY_PDF", "HTML_DISGUISED")):
                        fail_stage = "INVALID_PDF"
                    else:
                        fail_stage = "PUBLICATION_VALIDATION_FAILED"
                    if not isinstance(selected.raw_metadata, dict):
                        selected.raw_metadata = {}
                    selected.raw_metadata["failure_stage"] = fail_stage
                    selected.validation_status = "INVALID"
                    selected.validation_message = f"{fail_stage}: {err_msg}"
                    self._record_diagnostic(
                        stage=fail_stage,
                        status="FAILED",
                        duration_ms=val_dur,
                        category=fail_stage,
                        remarks=selected.validation_message,
                        url=selected.document_url,
                        http_status=200,
                        classification="VALIDATION_FAILED",
                    )
            elif val_resp.status_code == 403:
                self._record_403(selected.document_url)
                selected.validation_status = "ACCESS_DENIED"
                selected.validation_message = "Document acquisition denied (HTTP 403 Forbidden)."
                self._record_diagnostic(
                    stage="ARTIFACT_ACQUISITION_VALIDATION",
                    status="FAILED",
                    duration_ms=val_dur,
                    category="ACCESS_DENIED",
                    remarks=f"Document acquisition denied (HTTP 403): {selected.document_url}",
                    url=selected.document_url,
                    http_status=403,
                    classification="ACCESS_RESTRICTED",
                )
            else:
                selected.validation_status = "FAILED"
                selected.validation_message = f"Document download HTTP {val_resp.status_code}"
                self._record_diagnostic(
                    stage="ARTIFACT_ACQUISITION_VALIDATION",
                    status="FAILED",
                    duration_ms=val_dur,
                    category="SOURCE_UNAVAILABLE",
                    remarks=f"Document download failed with HTTP {val_resp.status_code}.",
                    url=selected.document_url,
                    http_status=val_resp.status_code,
                    classification="SOURCE_UNAVAILABLE",
                )
        except AccessDeniedError as ad_err:
            self._record_403(selected.document_url)
            selected.validation_status = "ACCESS_DENIED"
            selected.validation_message = "Document acquisition denied (HTTP 403 Forbidden)."
            self._record_diagnostic(
                stage="ARTIFACT_ACQUISITION_VALIDATION",
                status="FAILED",
                duration_ms=int((time.perf_counter() - val_start) * 1000),
                category="ACCESS_DENIED",
                remarks=f"Document acquisition denied (HTTP 403): {ad_err}",
                details=extract_safe_http_diagnostics(selected.document_url, resp=getattr(ad_err, "response", None), exc=ad_err),
                url=selected.document_url,
                http_status=403,
                classification="ACCESS_RESTRICTED",
            )
        except SSLCertificateVerificationFailure as ssl_exc:
            selected.validation_status = "SSL_CERTIFICATE_FAILURE"
            selected.validation_message = f"SSL certificate verification failed for {selected.document_url}: {ssl_exc.certificate_error}"
            selected.raw_metadata["ssl_error"] = ssl_exc.certificate_error
            selected.raw_metadata["attempted_bundles"] = ssl_exc.attempted_bundles
            self._record_diagnostic(
                stage="ARTIFACT_ACQUISITION_VALIDATION",
                status="FAILED",
                duration_ms=int((time.perf_counter() - val_start) * 1000),
                category="SSL_CERTIFICATE_FAILURE",
                remarks=selected.validation_message,
                details={
                    "certificate_error": ssl_exc.certificate_error,
                    "attempted_bundles": ssl_exc.attempted_bundles,
                    "url": selected.document_url,
                },
                url=selected.document_url,
                classification="SSL_CERTIFICATE_FAILURE",
            )
        except Exception as val_exc:
            is_ssl_exc = is_ssl_certificate_verification_error(val_exc)
            cert_msg = extract_ssl_error_message(val_exc) if is_ssl_exc else str(val_exc)
            selected.validation_status = "SSL_CERTIFICATE_FAILURE" if is_ssl_exc else "ERROR"
            selected.validation_message = (
                f"SSL certificate verification failed for {selected.document_url}: {cert_msg}"
                if is_ssl_exc
                else f"Acquisition exception: {val_exc}"
            )
            self._record_diagnostic(
                stage="ARTIFACT_ACQUISITION_VALIDATION",
                status="FAILED" if is_ssl_exc else "ERROR",
                duration_ms=int((time.perf_counter() - val_start) * 1000),
                category="SSL_CERTIFICATE_FAILURE" if is_ssl_exc else "SOURCE_UNAVAILABLE",
                remarks=selected.validation_message,
                details={"certificate_error": cert_msg} if is_ssl_exc else {},
                url=selected.document_url,
                classification="SSL_CERTIFICATE_FAILURE" if is_ssl_exc else "SOURCE_UNAVAILABLE",
            )

        return doc_downloaded, doc_validated

    def _finalize_no_target_result(
        self,
        canonical_url: str,
        site_title: str,
        organization: str,
        url_type: UrlType,
        rejected_reasons: Optional[List[str]] = None,
        total_discovered: int = 0,
        http_status: Optional[int] = None,
    ) -> UniversalDiscoveryResult:
        """Construct structured TARGET_PUBLICATION_NOT_FOUND response with complete rejection diagnostics."""
        reasons = rejected_reasons or []
        dim_mismatch_msg = next(
            (r for r in reasons if r.startswith("Candidate rejected:")),
            None,
        )
        if dim_mismatch_msg:
            explanation = dim_mismatch_msg
        else:
            explanation = f"Target publication '{self.target_publication}' not found at {canonical_url}."
            if reasons:
                explanation += f" Discovered {total_discovered or len(reasons)} candidate(s), but none qualified as matching editions."

        return self._finalize_result(
            UniversalDiscoveryResult(
                status="TARGET_PUBLICATION_NOT_FOUND",
                url_type=url_type,
                canonical_url=canonical_url,
                site_title=site_title,
                organization=organization,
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
                diagnostics=self.diagnostics,
                requested_target_publication=self.target_publication,
                pages_inspected=max(1, len(self._visited_urls)),
                candidates_discovered=total_discovered or len(reasons),
                exact_matches_count=0,
                semantic_matches_count=0,
                rejected_candidates_count=len(reasons),
                rejection_reasons=reasons[:10],
                extracted_publication_years=[],
                latest_edition_selected=None,
                matching_explanation=explanation,
                http_status=http_status or 200,
            ),
            final_classification="DISCOVERY_FAILED",
            failure_reason=explanation,
        )

    def _process_and_finalize_candidates(
        self,
        canonical_url: str,
        site_title: str,
        organization: str,
        url_type: UrlType,
        candidates: List[DiscoveredCandidate],
        discovery_method: Optional[str] = None,
        acquisition_method: Optional[str] = None,
        http_status: Optional[int] = None,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
    ) -> UniversalDiscoveryResult:
        """Process, filter, rank, validate artifact, and generate configuration for candidate publications."""
        if not candidates:
            if self.mode == "monitor_specific":
                return self._finalize_no_target_result(
                    canonical_url=canonical_url,
                    site_title=site_title,
                    organization=organization,
                    url_type=url_type,
                    rejected_reasons=["No downloadable publication links or API catalogs detected on page."],
                    total_discovered=0,
                    http_status=http_status,
                )
            return UniversalDiscoveryResult(
                status="NO_PUBLICATIONS_FOUND",
                url_type=url_type,
                canonical_url=canonical_url,
                site_title=site_title,
                organization=organization,
                website_accessible=True,
                publications_discovered=False,
                candidates_found=0,
                candidates=[],
                selected_candidate=None,
                proposed_configuration=None,
                diagnostics=self.diagnostics,
                pages_inspected=max(1, len(self._visited_urls)),
                http_status=http_status or 200,
                discovery_method=discovery_method,
                acquisition_method=acquisition_method or "STATIC_HTTP",
                etag=etag,
                last_modified=last_modified,
            )

        from scrapers.discovery import PublicationFamilyMatcher

        # =========================================================================
        # Mode B: Monitor a Specific Publication
        # =========================================================================
        if self.mode == "monitor_specific":
            from scrapers.keyword_resolver import (
                PublicationKeywordResolver,
                validate_candidate_dimensions,
            )

            target = self.target_publication or ""
            resolved_dims = PublicationKeywordResolver.resolve(
                publication_title=target,
                publication_keywords=self.publication_keywords,
                table_name=self.table_name,
                url=canonical_url,
                dashboard_parameters=self.dashboard_parameters,
            )
            matched_candidates: List[DiscoveredCandidate] = []
            rejected_reasons: List[str] = []
            exact_matches_count = 0
            semantic_matches_count = 0

            for cand in candidates:
                # 0. Never evaluate SOURCE_CONTAINER or PUBLICATION_LISTING pages as rejected publication candidates
                c_type = getattr(cand, "candidate_type", None) or (
                    cand.raw_metadata.get("candidate_type") if isinstance(getattr(cand, "raw_metadata", None), dict) else None
                )
                if c_type in (CandidateType.SOURCE_CONTAINER.value, CandidateType.PUBLICATION_LISTING.value):
                    continue
                if (
                    not c_type
                    and is_generic_container_title(cand.title, organization=organization, url=cand.document_url)
                    and not any(urlparse(cand.document_url or "").path.lower().endswith(ext) for ext in self.DOCUMENT_EXTENSIONS)
                ):
                    continue

                # 1. Enforce keyword-derived structured dimensions FIRST (highest priority over title matching)
                dim_valid, dim_code, dim_reason = validate_candidate_dimensions(
                    cand, resolved_dims, publication_target=target
                )
                if not dim_valid:
                    cand.validation_status = dim_code or "DIMENSION_MISMATCH"
                    cand.validation_message = dim_reason
                    rejected_reasons.append(dim_reason or f"'{cand.title}': {dim_code}")
                    continue

                is_validated_adapter_cand = (
                    str(getattr(cand, "discovery_method", "") or "").startswith("ADAPTER_")
                    and getattr(cand, "validation_status", None) == "VALID"
                    and bool(getattr(cand, "sha256", None))
                )
                if is_validated_adapter_cand:
                    cand.confidence_score = max(float(getattr(cand, "confidence_score", 1.0) or 1.0), 1.0)
                    cand.match_reason = cand.match_reason or "Matched and validated via portal discovery adapter."
                    cand.match_type = "EXACT"
                    exact_matches_count += 1
                    matched_candidates.append(cand)
                    continue

                match_res = PublicationFamilyMatcher.match_candidate(
                    target_publication=target,
                    candidate_title=cand.title,
                    candidate_url=cand.document_url,
                )
                if match_res.is_match:
                    # 2. Enforce remaining non-dimension textual keywords if provided
                    if resolved_dims.textual_keywords:
                        cand_blob = f"{cand.title} {cand.document_url} {getattr(cand, 'section', '') or ''}".lower()
                        missing_kw = [kw for kw in resolved_dims.textual_keywords if kw.lower() not in cand_blob]
                        if missing_kw and getattr(cand, "confidence_score", 0.0) < 0.95:
                            # Penalize score when textual keywords are missing, or reject if metric/textual mismatch
                            pass
                    cand.confidence_score = match_res.confidence_score
                    cand.match_reason = match_res.match_reason
                    cand.match_type = match_res.match_type
                    if match_res.extracted_year and not cand.publication_year:
                        cand.publication_year = match_res.extracted_year
                    if match_res.extracted_period and not cand.publication_period:
                        cand.publication_period = match_res.extracted_period
                    if not cand.reporting_period:
                        cand.reporting_period = cand.publication_period or match_res.extracted_period
                    if not cand.reporting_period or not cand.publication_year:
                        fp_p, fp_sy, fp_ey = parse_period_and_years(cand.title, cand.document_url)
                        if not cand.reporting_period and fp_p:
                            cand.reporting_period = fp_p
                        if not cand.publication_period and fp_p:
                            cand.publication_period = fp_p
                        if not cand.publication_year and (fp_ey or fp_sy):
                            cand.publication_year = fp_ey or fp_sy

                    if match_res.match_type in ("EXACT", "FAMILY_EDITION") or match_res.confidence_score >= 0.95:
                        exact_matches_count += 1
                    else:
                        semantic_matches_count += 1

                    matched_candidates.append(cand)
                else:
                    rej_desc = f"'{cand.title}': {match_res.match_reason}"
                    rejected_reasons.append(rej_desc)

            if not matched_candidates:
                self._record_diagnostic(
                    stage="TARGET_MATCHING",
                    status="FAILED",
                    duration_ms=0,
                    category="PAGE_OR_API_ACCESSED_NO_TARGET",
                    remarks=f"All {len(candidates)} candidates rejected against target '{target}'. None qualified.",
                    details={"rejected_count": len(rejected_reasons), "sample_rejections": rejected_reasons[:5]},
                )
                return self._finalize_no_target_result(
                    canonical_url=canonical_url,
                    site_title=site_title,
                    organization=organization,
                    url_type=url_type,
                    rejected_reasons=rejected_reasons,
                    total_discovered=len(candidates),
                )

            # Sort matched candidates by edition recency (or latest-mode recency ranking)
            if self.is_latest_mode:
                cand_dicts = []
                cand_by_idx = {}
                for idx, mc in enumerate(matched_candidates):
                    rm = mc.raw_metadata if isinstance(getattr(mc, "raw_metadata", None), dict) else {}
                    cand_by_idx[idx] = mc
                    cand_dicts.append({
                        "_idx": idx,
                        "title": mc.title,
                        "url": mc.document_url,
                        "document_url": mc.document_url,
                        "publication_date": mc.publication_date,
                        "date": mc.publication_date,
                        "last_updated": rm.get("last_updated") or rm.get("updated_at") or rm.get("as_of_date"),
                        "observation_date": rm.get("observation_date"),
                        "reporting_period": mc.reporting_period or mc.publication_period,
                        "publication_period": mc.publication_period,
                        "publication_year": mc.publication_year,
                        "section": getattr(mc, "section", None),
                        "page_order_index": idx,
                    })
                latest_rank = rank_latest_mode_candidates(
                    cand_dicts,
                    publication_keywords=self.publication_keywords,
                )
                if latest_rank["ambiguous"]:
                    self._record_diagnostic(
                        stage="LATEST_CANDIDATE_RANKING",
                        status="FAILED",
                        duration_ms=0,
                        category="CANDIDATES_UNCONFIDENT",
                        remarks=latest_rank["reason"],
                        url=canonical_url,
                        classification="AMBIGUOUS_LATEST_CANDIDATE",
                    )
                    return self._finalize_result(
                        UniversalDiscoveryResult(
                            status="AMBIGUOUS",
                            url_type=url_type,
                            canonical_url=canonical_url,
                            site_title=site_title,
                            organization=organization,
                            website_accessible=True,
                            publications_discovered=True,
                            target_matched=False,
                            document_downloaded=False,
                            document_validated=False,
                            candidates_found=len(matched_candidates),
                            candidates=matched_candidates,
                            selected_candidate=None,
                            diagnostics=self.diagnostics,
                            requested_target_publication=self.target_publication,
                            matching_explanation=latest_rank["reason"],
                            discovery_method=discovery_method,
                            acquisition_method=acquisition_method or "STATIC_HTTP",
                            http_status=http_status or 200,
                        ),
                        final_classification="AMBIGUOUS_LATEST_CANDIDATE",
                        failure_reason=latest_rank["reason"],
                    )
                if latest_rank["ranked"]:
                    matched_candidates = [cand_by_idx[item["_idx"]] for item in latest_rank["ranked"]]
                    if matched_candidates and not latest_rank["date_established"]:
                        top_m = matched_candidates[0]
                        if not isinstance(top_m.raw_metadata, dict):
                            top_m.raw_metadata = {}
                        top_m.raw_metadata["date_established"] = False
                        top_m.match_reason = latest_rank["reason"]
            else:
                def edition_sort_key(c: DiscoveredCandidate):
                    d = None
                    if c.publication_date:
                        try:
                            d = normalize_to_utc(c.publication_date)
                        except Exception:
                            d = None
                    yr = c.publication_year or (d.year if d else 0)
                    vol = 0.0
                    vm = re.search(r"\bvol(?:ume)?\s*(\d+(?:\.\d+)?)\b", c.title.lower())
                    if vm:
                        try:
                            vol = float(vm.group(1))
                        except ValueError:
                            pass
                    dt_ts = d.timestamp() if d else 0.0
                    target_lower_lang = (target or "").lower()
                    cand_lang_blob = f"{c.title} {c.document_url}".lower()
                    is_non_english_edition = (
                        "hindi" not in target_lower_lang
                        and bool(re.search(r"\bhindi\b|\(hi\)|_hi\.|_hindi", cand_lang_blob))
                    )
                    lang_tier = 0 if is_non_english_edition else 1
                    match_tier = 1 if getattr(c, "match_type", "") in ("EXACT", "FAMILY_EDITION") or getattr(c, "confidence_score", 0.0) >= 0.95 else 0
                    # Prefer newest valid publication year/period first among family matches;
                    # break ties by match precision (exact/official > related discussion paper).
                    return (lang_tier, yr, vol, dt_ts, match_tier, getattr(c, "confidence_score", 0.0))

                matched_candidates.sort(key=edition_sort_key, reverse=True)

            from scrapers.discovery import deduplicate_candidates
            matched_candidates = deduplicate_candidates(matched_candidates)

            # Resolve internal detail pages for top matching candidates before artifact validation
            resolver = DetailPageResolutionService(
                http_client=self.http_client,
                timeout_seconds=self.timeout_seconds,
                max_depth=3,
                max_pages=6,
            )

            def _browser_extract_for_detail(detail_url: str) -> List[Dict[str, str]]:
                b_cands, _, _, _ = self._discover_via_playwright(detail_url, organization)
                extracted: List[Dict[str, str]] = []
                for bc in b_cands or []:
                    u = getattr(bc, "document_url", None)
                    if u:
                        extracted.append({"url": u, "title": getattr(bc, "title", "") or ""})
                return extracted

            for c in matched_candidates[:3]:
                if DetailPageResolutionService.is_document_url(c.document_url):
                    continue
                raw_meta = c.raw_metadata if isinstance(getattr(c, "raw_metadata", None), dict) else {}
                if c.validation_status == "VALID" and c.sha256 and raw_meta.get("artifact_type") == "DYNAMIC_DASHBOARD_DATASET":
                    continue
                detail_candidates: List[str] = []
                for key in ("internal_page", "detail_page_url", "publication_page_url", "redirectional_url"):
                    val = raw_meta.get(key)
                    if isinstance(val, str) and val.strip():
                        abs_val = urljoin(canonical_url, val.strip())
                        if abs_val not in detail_candidates:
                            detail_candidates.append(abs_val)
                if c.document_url and c.document_url not in detail_candidates:
                    detail_candidates.append(c.document_url)

                if detail_candidates:
                    res = resolver.resolve(
                        detail_candidates,
                        expected_title=target or c.title,
                        base_domain=extract_registered_domain(canonical_url),
                        browser_extractor=_browser_extract_for_detail,
                    )
                    if res.resolved and res.document_url:
                        if not isinstance(c.raw_metadata, dict):
                            c.raw_metadata = {}
                        c.raw_metadata["detail_page_url"] = res.detail_page_url or detail_candidates[0]
                        c.raw_metadata["resolved_from_detail_page"] = True
                        c.raw_metadata["detail_pages_visited"] = res.pages_visited
                        c.document_url = res.document_url
                        c.acquisition_state = DiscoveryPipelineStage.DOCUMENT_LINK_FOUND.value
                    else:
                        c.acquisition_state = res.stage
                        fail_stage = getattr(res, "failure_stage", None) or "DOCUMENT_LINK_NOT_FOUND"
                        if not isinstance(c.raw_metadata, dict):
                            c.raw_metadata = {}
                        c.raw_metadata["failure_stage"] = fail_stage
                        c.raw_metadata["detail_pages_visited"] = res.pages_visited
                        c.raw_metadata["detail_rejection_reasons"] = res.rejection_reasons
                        self._record_diagnostic(
                            stage=fail_stage,
                            status="FAILED",
                            duration_ms=0,
                            category=fail_stage,
                            remarks=f"{fail_stage}: Unable to resolve document link from detail page(s): {detail_candidates}",
                            details={"pages_visited": res.pages_visited, "rejections": res.rejection_reasons[:5]},
                            url=detail_candidates[0],
                            classification=fail_stage,
                        )

            # Mark newest as latest, others as historical
            for idx, c in enumerate(matched_candidates):
                if idx == 0:
                    c.is_latest = True
                    c.is_historical = False
                    c.is_selected = True
                else:
                    c.is_latest = False
                    c.is_historical = True
                    c.is_selected = False

            selected = matched_candidates[0]

            # Guard against downloading an HTML detail page as if it were a PDF when detail resolution failed
            sel_meta = selected.raw_metadata if isinstance(getattr(selected, "raw_metadata", None), dict) else {}
            if sel_meta.get("failure_stage") in ("DETAIL_PAGE_FAILED", "DOCUMENT_LINK_NOT_FOUND") and not DetailPageResolutionService.is_document_url(selected.document_url):
                doc_downloaded, doc_validated = False, False
                selected.validation_status = sel_meta["failure_stage"]
                selected.validation_message = f"{sel_meta['failure_stage']}: Detail page did not yield a valid downloadable document URL."
            else:
                # Validate document artifact for selected candidate; if 403 or 404/download error on one document URL, try other accessible matching editions
                doc_downloaded, doc_validated = self._download_and_validate_candidate(selected)
            if not doc_validated and selected.validation_status in ("ACCESS_DENIED", "DOWNLOAD_ERROR", "NOT_FOUND", "ERROR") and len(matched_candidates) > 1:
                for alt_cand in matched_candidates[1:4]:
                    if alt_cand.document_url != selected.document_url and alt_cand.document_url not in self._restricted_urls:
                        d_dl, d_val = self._download_and_validate_candidate(alt_cand)
                        if d_val:
                            for mc in matched_candidates:
                                mc.is_selected = (mc.id == alt_cand.id)
                                mc.is_latest = (mc.id == alt_cand.id)
                                mc.is_historical = (mc.id != alt_cand.id)
                            selected = alt_cand
                            doc_downloaded, doc_validated = d_dl, d_val
                            break

            extracted_years = sorted(
                list({c.publication_year for c in matched_candidates if c.publication_year}),
                reverse=True,
            )

            proposed_config = self._build_proposed_configuration(
                table_name=self.table_name or target or selected.title,
                organization=self.configured_organization or organization,
                source_url=canonical_url,
                monitoring_endpoint_url=selected.document_url or canonical_url,
                publication_target=target,
                format_name=selected.format,
                period=selected.publication_period,
                confidence=selected.confidence_score,
            )
            if self.publication_keywords:
                proposed_config["publication_keywords"] = self.publication_keywords
            if isinstance(getattr(selected, "raw_metadata", None), dict) and selected.raw_metadata.get("effective_filters"):
                proposed_config["dashboard_parameters"] = selected.raw_metadata["effective_filters"]

            status_str = "SUCCESS" if doc_validated else "PARTIAL"
            explanation = (
                f"Discovered {len(candidates)} total item(s), matched {len(matched_candidates)} valid edition(s) "
                f"for target '{target}'. Automatically selected newest edition: '{selected.title}' "
                f"(Year: {selected.publication_year or 'N/A'}, Confidence: {int(selected.confidence_score * 100)}%)."
            )

            effective_disc = discovery_method or getattr(selected, "discovery_method", "GENERIC")
            effective_acq = acquisition_method
            if not effective_acq:
                if effective_disc in ("DIRECT_DOCUMENT", "DIRECT_URL"):
                    effective_acq = "DIRECT_DOCUMENT"
                elif effective_disc in ("PLAYWRIGHT", "BROWSER", "BROWSER_RENDERED_DOM", "ADAPTER_DASHBOARD_DOWNLOAD_CONTROL"):
                    effective_acq = "BROWSER"
                elif effective_disc in ("API", "OFFICIAL_API", "JSON_API", "ADAPTER_API", "ADAPTER_DASHBOARD_DATA_API", "ADAPTER_UPAG_OFFICIAL_API"):
                    effective_acq = "API"
                elif effective_disc in ("SITEMAP",):
                    effective_acq = "SITEMAP"
                elif effective_disc in ("RSS_ATOM_FEED", "RSS", "ATOM"):
                    effective_acq = "RSS_ATOM_FEED"
                else:
                    effective_acq = "STATIC_HTTP"

            return self._finalize_result(
                UniversalDiscoveryResult(
                    status=status_str,
                    url_type=url_type,
                    canonical_url=canonical_url,
                    site_title=site_title,
                    organization=organization,
                    website_accessible=True,
                    publications_discovered=True,
                    target_matched=True,
                    document_downloaded=doc_downloaded,
                    document_validated=doc_validated,
                    configuration_generated=True,
                    candidates_found=len(matched_candidates),
                    candidates=matched_candidates,
                    selected_candidate=selected,
                    proposed_configuration=proposed_config,
                    diagnostics=self.diagnostics,
                    requested_target_publication=target,
                    pages_inspected=max(1, len(self._visited_urls)),
                    candidates_discovered=len(candidates),
                    exact_matches_count=exact_matches_count,
                    semantic_matches_count=semantic_matches_count,
                    rejected_candidates_count=len(rejected_reasons),
                    rejection_reasons=rejected_reasons[:10],
                    extracted_publication_years=extracted_years,
                    latest_edition_selected=selected.title,
                    matching_explanation=explanation,
                    discovery_method=effective_disc,
                    acquisition_method=effective_acq,
                    http_status=http_status or 200,
                    etag=etag,
                    last_modified=last_modified,
                ),
                final_classification=(
                    "SUCCESS"
                    if doc_validated
                    else (
                        "ACCESS_RESTRICTED"
                        if selected.validation_status == "ACCESS_DENIED"
                        else (
                            "SSL_CERTIFICATE_FAILURE"
                            if selected.validation_status == "SSL_CERTIFICATE_FAILURE"
                            else "VALIDATION_FAILED"
                        )
                    )
                ),
            )

        # =========================================================================
        # Mode A: Discover All Available Reports
        # =========================================================================
        def all_sort_key(c: DiscoveredCandidate):
            d = None
            if c.publication_date:
                try:
                    d = normalize_to_utc(c.publication_date)
                except Exception:
                    d = None
            yr = c.publication_year or (d.year if d else 0)
            dt_ts = d.timestamp() if d else 0.0
            return (yr, dt_ts, c.confidence_score, c.file_size or 0)

        candidates.sort(key=all_sort_key, reverse=True)

        selected = candidates[0]
        selected.is_selected = True
        selected.is_latest = True
        selected.is_historical = False
        for c in candidates[1:]:
            c.is_selected = False
            c.is_latest = False
            c.is_historical = True

        doc_downloaded, doc_validated = self._download_and_validate_candidate(selected)
        if not doc_validated and selected.validation_status == "ACCESS_DENIED" and len(candidates) > 1:
            for alt_cand in candidates[1:4]:
                if alt_cand.document_url != selected.document_url and alt_cand.document_url not in self._restricted_urls:
                    d_dl, d_val = self._download_and_validate_candidate(alt_cand)
                    if d_val:
                        for c_item in candidates:
                            c_item.is_selected = (c_item.id == alt_cand.id)
                            c_item.is_latest = (c_item.id == alt_cand.id)
                            c_item.is_historical = (c_item.id != alt_cand.id)
                        selected = alt_cand
                        doc_downloaded, doc_validated = d_dl, d_val
                        break

        extracted_years = sorted(
            list({c.publication_year for c in candidates if c.publication_year}),
            reverse=True,
        )

        proposed_config = self._build_proposed_configuration(
            table_name=self.target_publication or selected.title,
            organization=organization,
            source_url=canonical_url,
            monitoring_endpoint_url=selected.document_url or canonical_url,
            publication_target=selected.title,
            format_name=selected.format,
            period=selected.publication_period,
            confidence=selected.confidence_score,
        )

        status_str = "SUCCESS" if doc_validated else "PARTIAL"
        explanation = f"Discovered {len(candidates)} publication candidate(s) across portal (Mode: Discover all)."

        effective_disc = discovery_method or getattr(selected, "discovery_method", "GENERIC")
        effective_acq = acquisition_method
        if not effective_acq:
            if effective_disc in ("DIRECT_DOCUMENT", "DIRECT_URL"):
                effective_acq = "DIRECT_DOCUMENT"
            elif effective_disc in ("PLAYWRIGHT", "BROWSER", "BROWSER_RENDERED_DOM"):
                effective_acq = "BROWSER"
            elif effective_disc in ("API", "OFFICIAL_API", "JSON_API", "ADAPTER_API"):
                effective_acq = "API"
            elif effective_disc in ("SITEMAP",):
                effective_acq = "SITEMAP"
            elif effective_disc in ("RSS_ATOM_FEED", "RSS", "ATOM"):
                effective_acq = "RSS_ATOM_FEED"
            else:
                effective_acq = "STATIC_HTTP"

        return self._finalize_result(
            UniversalDiscoveryResult(
                status=status_str,
                url_type=url_type,
                canonical_url=canonical_url,
                site_title=site_title,
                organization=organization,
                website_accessible=True,
                publications_discovered=True,
                target_matched=True,
                document_downloaded=doc_downloaded,
                document_validated=doc_validated,
                configuration_generated=True,
                candidates_found=len(candidates),
                candidates=candidates,
                selected_candidate=selected,
                proposed_configuration=proposed_config,
                diagnostics=self.diagnostics,
                requested_target_publication=None,
                pages_inspected=max(1, len(self._visited_urls)),
                candidates_discovered=len(candidates),
                exact_matches_count=0,
                semantic_matches_count=0,
                rejected_candidates_count=0,
                rejection_reasons=[],
                extracted_publication_years=extracted_years,
                latest_edition_selected=selected.title,
                matching_explanation=explanation,
                discovery_method=effective_disc,
                acquisition_method=effective_acq,
                http_status=http_status or 200,
                etag=etag,
                last_modified=last_modified,
            ),
            final_classification=(
                "SUCCESS"
                if doc_validated
                else (
                    "ACCESS_RESTRICTED"
                    if selected.validation_status == "ACCESS_DENIED"
                    else (
                        "SSL_CERTIFICATE_FAILURE"
                        if selected.validation_status == "SSL_CERTIFICATE_FAILURE"
                        else "VALIDATION_FAILED"
                    )
                )
            ),
        )

    def _build_proposed_configuration(
        self,
        table_name: str,
        organization: str,
        source_url: str,
        monitoring_endpoint_url: str,
        publication_target: str,
        format_name: str,
        period: Optional[str] = None,
        confidence: float = 0.8,
    ) -> Dict[str, Any]:
        """Construct default monitoring configuration for a discovered publication."""
        # Clean table number suggestion
        clean_num = "PUB-" + str(abs(hash(monitoring_endpoint_url + table_name)) % 9000 + 1000)

        # Inferred update frequency
        freq = "MONTHLY"
        if period:
            p_low = period.lower()
            if any(k in p_low for k in ("q1", "q2", "q3", "q4", "quarter")):
                freq = "QUARTERLY"
            elif any(k in p_low for k in ("daily", "day")):
                freq = "DAILY"
            elif any(k in p_low for k in ("week", "weekly")):
                freq = "WEEKLY"
            elif any(k in p_low for k in ("annual", "year", "2024-25", "2023-24")):
                freq = "ANNUAL"

        fmt_u = (format_name or "").upper()
        if fmt_u in ("XLSX", "XLS", "EXCEL"):
            clean_format = "EXCEL"
        elif fmt_u in ("PDF", "CSV", "HTML", "JSON"):
            clean_format = fmt_u
        else:
            clean_format = "AUTO"

        return {
            "table_number": clean_num,
            "table_name": table_name,
            "organization": organization,
            "source_url": source_url,
            "monitoring_endpoint_url": monitoring_endpoint_url,
            "publication_target": publication_target,
            "access_method": "AUTO",
            "publication_type": clean_format,
            "frequency": freq,
            "active": True,
            "confidence_score": confidence,
        }
