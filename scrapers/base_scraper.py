"""Base scraper interface and shared scraping utilities."""

from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar

import requests
from requests.adapters import HTTPAdapter
from requests.models import Response
from urllib3.util import Retry

from config.settings import settings
from database.models import Source
from utils.constants import DEFAULT_BACKOFF_FACTOR, DEFAULT_USER_AGENT
from utils.exceptions import AccessDeniedError, ScraperError
from utils.helpers import calculate_sha256, collapse_whitespace
from utils.ssl_helper import get_ca_bundle_path
from scrapers.http_client import ProductionHTTPClient

T = TypeVar("T")


@dataclass
class PublicationMetadata:
    """Represents normalized metadata for a publication discovered by a scraper."""

    source_name: str
    publication_title: Optional[str] = None
    publication_url: Optional[str] = None
    document_url: Optional[str] = None
    publication_year: Optional[int] = None
    reporting_year: Optional[int] = None
    publication_period: Optional[str] = None
    publication_date: Optional[datetime] = None
    version: Optional[float] = None
    edition: Optional[str] = None
    volume: Optional[str] = None
    file_name: Optional[str] = None
    content_type: Optional[str] = None
    file_size: Optional[int] = None
    file_hash: Optional[str] = None
    http_status: Optional[int] = None
    etag: Optional[str] = None
    last_modified: Optional[str] = None
    response_time_ms: Optional[int] = None
    status: Optional[str] = None
    remarks: Optional[str] = None
    candidates_found: Optional[int] = None
    accepted_candidates: Optional[List[Dict[str, Any]]] = None
    rejected_candidates: Optional[List[Dict[str, Any]]] = None
    publication_target: Optional[str] = None
    publication_section: Optional[str] = None
    publication_variant: Optional[str] = None
    section_found: Optional[bool] = None
    required_variant: Optional[str] = None
    selected_variant: Optional[str] = None
    candidate_display_text: Optional[str] = None
    candidate_href: Optional[str] = None
    resolved_url: Optional[str] = None
    parent_section: Optional[str] = None
    source_page_url: Optional[str] = None
    anchor_attributes: Optional[Dict[str, Any]] = None
    resource_id: Optional[str] = None
    discovery_method: Optional[str] = None
    content_disposition: Optional[str] = None
    acquisition_mode: Optional[str] = None
    dashboard_detected: Optional[bool] = None
    download_control_found: Optional[bool] = None
    download_method: Optional[str] = None
    artifact_type: Optional[str] = None
    dashboard_parameters: Optional[Dict[str, Any]] = None
    effective_dashboard_state: Optional[Dict[str, str]] = None
    resolved_parameters: Optional[Dict[str, Any]] = None
    is_dry_run: Optional[bool] = None
    discovered_request_reproducible: Optional[bool] = None
    publication_identity: Optional[str] = None
    publication_label: Optional[str] = None
    uploaded_date: Optional[str] = None
    target_type: Optional[str] = None
    document_type: Optional[str] = None
    raw_metadata: Optional[Dict[str, Any]] = None
    diagnostics: Optional[Dict[str, Any]] = None
    requests_attempted: Optional[List[Dict[str, Any]]] = None
    pages_examined: Optional[int] = None
    selected_candidate: Optional[Dict[str, Any]] = None
    resolved_document_url: Optional[str] = None
    failure_reason: Optional[str] = None
    source_published_at: Optional[datetime] = None
    source_last_updated_at: Optional[datetime] = None
    source_date_type: Optional[str] = None
    source_date_confidence: Optional[float] = None
    source_date_evidence: Optional[str] = None
    change_type: Optional[str] = None
    change_details: Optional[str] = None
    stage_status: Optional[str] = None
    automated_discovery_status: Optional[str] = None
    interactive_browser_status: Optional[str] = None




class BaseScraper(ABC):
    """Abstract base class for all source scrapers."""

    def __init__(
        self,
        source: Source,
        target_url: Optional[str] = None,
        hbs_table: Optional[Any] = None,
        timeout_seconds: Optional[int] = None,
        max_retries: Optional[int] = None,
        backoff_factor: float = DEFAULT_BACKOFF_FACTOR,
        user_agent: str = DEFAULT_USER_AGENT,
        verify_ssl: bool = True,
        landing_content: Optional[bytes] = None,
        http_client: Optional[ProductionHTTPClient] = None,
        **kwargs: Any,
    ) -> None:
        """Initialize the scraper with a source configuration."""
        self.source = source
        self.hbs_table = hbs_table
        self.target_url = (
            target_url
            or getattr(hbs_table, "monitoring_endpoint_url", None)
            or getattr(source, "source_url", "")
        )
        self.timeout_seconds = (
            timeout_seconds if timeout_seconds is not None else settings.request_timeout
        )
        self.max_retries = max_retries if max_retries is not None else settings.max_retries
        self.backoff_factor = backoff_factor
        self.user_agent = user_agent if user_agent != DEFAULT_USER_AGENT else (settings.monitor_user_agent or settings.user_agent or DEFAULT_USER_AGENT)
        self.verify_ssl = verify_ssl
        self.landing_content = landing_content
        self.previous_metadata: Optional[PublicationMetadata] = None
        self.logger = logging.getLogger(self.__class__.__name__)
        self.http_client = http_client or ProductionHTTPClient(
            user_agent=self.user_agent,
            connect_timeout=getattr(settings, "http_connect_timeout", 10.0),
            read_timeout=float(self.timeout_seconds),
            total_timeout=getattr(settings, "http_total_timeout", 40.0),
            max_retries=self.max_retries,
            backoff_factor=self.backoff_factor,
            max_backoff_seconds=getattr(settings, "http_max_backoff_seconds", 30.0),
            verify_ssl=self.verify_ssl,
        )
        self.logger.debug(
            "Initialized %s for source %s (target_url: %s)",
            self.__class__.__name__,
            source.source_name,
            self.target_url,
        )

    @abstractmethod
    def fetch(self) -> bytes:
        """Fetch raw content for the configured source.

        Returns:
            Raw bytes from the monitored source.
        """
        raise NotImplementedError

    @abstractmethod
    def extract_metadata(self, raw_content: bytes) -> PublicationMetadata:
        """Extract publication metadata from raw scraper content.

        Args:
            raw_content: The raw bytes returned by :py:meth:`fetch`.

        Returns:
            A populated :class:`PublicationMetadata` instance.
        """
        raise NotImplementedError

    @abstractmethod
    def validate(self, metadata: PublicationMetadata) -> bool:
        """Validate extracted metadata according to source rules.

        Args:
            metadata: The extracted publication metadata.

        Returns:
            True when the metadata is considered valid; otherwise False.
        """
        raise NotImplementedError

    def calculate_hash(self, content: bytes) -> str:
        """Calculate a SHA-256 hash for the provided content."""
        hash_value = calculate_sha256(content)
        self.logger.debug("Calculated SHA-256 hash: %s", hash_value)
        return hash_value

    def measure_response_time(
        self,
        func: Callable[..., T],
        *args: Any,
        **kwargs: Any,
    ) -> Tuple[T, int]:
        """Measure execution time for a callable and return the result plus duration."""
        start = time.perf_counter()
        result = func(*args, **kwargs)
        elapsed_ms = int((time.perf_counter() - start) * 1000)
        self.logger.debug("Measured response time: %d ms", elapsed_ms)
        return result, elapsed_ms

    def normalize_text(self, text: str) -> str:
        """Normalize text by stripping whitespace and collapsing internal whitespace."""
        normalized = collapse_whitespace(text)
        self.logger.debug("Normalized text from %r to %r", text, normalized)
        return normalized

    def safe_request(
        self,
        url: str,
        method: str = "GET",
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[Any] = None,
        timeout: Optional[Union[int, float, Tuple[float, float]]] = None,
        max_retries: Optional[int] = None,
        backoff_factor: Optional[float] = None,
        verify_ssl: Optional[bool] = None,
        allow_redirects: bool = True,
        etag: Optional[str] = None,
        last_modified: Optional[str] = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> Response:
        """Perform a resilient HTTP request using hardened production client."""
        effective_timeout = timeout if timeout is not None else self.timeout_seconds
        effective_retries = max_retries if max_retries is not None else self.max_retries
        effective_backoff = backoff_factor if backoff_factor is not None else self.backoff_factor
        effective_verify = verify_ssl if verify_ssl is not None else self.verify_ssl

        prev = getattr(self, "previous_metadata", None)
        effective_etag = etag or (getattr(prev, "etag", None) if prev else None)
        effective_last_modified = last_modified or (getattr(prev, "last_modified", None) if prev else None)

        self.logger.debug(
            "Executing safe request: method=%s url=%s timeout=%s retries=%s backoff=%s verify_ssl=%s etag=%s last_modified=%s",
            method,
            url,
            effective_timeout,
            effective_retries,
            effective_backoff,
            effective_verify,
            effective_etag,
            effective_last_modified,
        )
        try:
            response, response_time_ms = self.measure_response_time(
                self.http_client.send_request,
                method=method,
                url=url,
                params=params,
                headers=headers,
                data=data,
                timeout=effective_timeout,
                max_retries=effective_retries,
                backoff_factor=effective_backoff,
                verify=effective_verify,
                allow_redirects=allow_redirects,
                etag=effective_etag,
                last_modified=effective_last_modified,
                stream=stream,
                **kwargs,
            )
            response_time = int(response_time_ms)
            self.logger.info(
                "Request succeeded: status=%s url=%s response_time_ms=%s",
                response.status_code,
                url,
                response_time,
            )
            return response
        except (ScraperError, AccessDeniedError):
            raise
        except requests.RequestException as exc:
            self.logger.exception(
                "HTTP request failed for %s with error: %s", url, exc
            )
            raise ScraperError(
                f"Failed to fetch content from {url}: {exc}"
            ) from exc

    @property
    def _session(self) -> requests.Session:
        """Expose underlying requests.Session from hardened production HTTP client."""
        return self.http_client.session

    @_session.setter
    def _session(self, val: requests.Session) -> None:
        """Set underlying requests.Session in hardened production HTTP client."""
        self.http_client._session = val

    def _create_session(self) -> requests.Session:
        """Create a configured requests.Session with retry behavior."""
        session = requests.Session()
        retry = Retry(
            total=self.max_retries,
            connect=self.max_retries,
            read=self.max_retries,
            status=self.max_retries,
            backoff_factor=self.backoff_factor,
            status_forcelist=(429, 500, 502, 503, 504),
            allowed_methods=frozenset(["HEAD", "GET", "OPTIONS", "POST"]),
            raise_on_status=False,
            respect_retry_after_header=True,
        )
        adapter = HTTPAdapter(max_retries=retry)
        session.mount("https://", adapter)
        session.mount("http://", adapter)
        session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept": "application/json, text/html, application/xml, */*",
                "Accept-Language": "en-IN,en;q=0.9",
            }
        )
        session.verify = get_ca_bundle_path() if self.verify_ssl else False
        self.logger.debug("Created HTTP session with retries=%s", self.max_retries)
        return session


__all__ = ["PublicationMetadata", "BaseScraper"]
